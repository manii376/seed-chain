"""MP18: attempt accounting by unique attempt id (F-1), ledger persistence failure stops the
run (F-2), git replace refs / fsmonitor / untracked cache cannot fool the preregistration gate
(F-3), exclusive ledger creation and run-id validation (F-6), response metadata in the durable
`response_received` event (F-7).

Mocks, failure injection and throwaway git repositories only: no live API, no experiment. These
tests count what this application recorded; they cannot show what a provider received or billed."""

import asyncio
import json
import os
import subprocess

import httpx
import pytest
from test_mp13_hardening import build_repo, git, verify
from test_mp16_hardening import SENT, Counting, _gen, _run

from seed_chain import attempt_ledger as al
from seed_chain.config import ModelConfig
from seed_chain.evaluation import harness, prereg
from seed_chain.provider import OpenAICompatibleProvider, Runner


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in [k for k in os.environ if k.startswith("SEED_")]:
        monkeypatch.delenv(k)
    monkeypatch.setattr(harness, "make_provider", harness.make_provider)  # restored after
    SENT.update(generation=0, judge=0)
    saved = dict(os.environ)
    yield tmp_path
    for k in set(os.environ) - set(saved):
        del os.environ[k]


def providers():
    return [_gen(), _gen(), _gen(), Counting("judge")]


# ---------------------------------------------------------------- F-1: union of attempt ids


def rec(aid, state="response_received", settled=True, kind="generation", **kw):
    return aid, {"attempt_id": aid, "state": state, "settled": settled, "kind": kind, **kw}


def union(records, call_ids, unidentified=None, live=False):
    return harness.attempt_union(dict(records), live, call_ids,
                                 unidentified or {"generation": 0, "judge": 0})["generation"]  # fmt: skip


def ids(*gen):
    return {"generation": list(gen), "judge": []}


def test_1_2_one_attempt_in_ledger_and_call_record_counts_once():
    u = union([rec("a")], ids("a"))
    assert (
        u["attempts_sent"],
        u["confirmed_response_received"],
        u["ledger_without_call_record"],
    ) == (1, 1, 0)


def test_3_ledger_attempt_without_call_record_counts_by_its_state():
    u = union([rec("a", state="dispatch_started", settled=False)], ids())
    assert u["attempts_sent"] == 1 and u["uncertain_in_flight"] == 1  # possibly sent, not received
    assert u["confirmed_response_received"] == 0 and u["ledger_only_usage_unknown"] == 1


def test_4_call_record_without_ledger_is_kept_once_and_flagged():
    u = union([], ids("x"))
    assert u["attempts_sent"] == 1 and u["call_record_without_ledger"] == 1


def test_5_duplicate_ledger_events_fold_into_one_attempt(tmp_path):
    led = al.AttemptLedger(tmp_path / "l.jsonl", "r")
    aid = led.reserve(item="i", arm="a", agent="x", logical_call_id="c", retry_index=0, model="m")
    for _ in range(3):  # the same events repeated (e.g. a merged/duplicated file)
        led.emit(al.DISPATCHED, aid)
        led.emit(al.RECEIVED, aid, http_status=200)
    led.close()
    recs, _ = al.AttemptLedger.load(led.path)
    assert union(recs.items(), ids(aid))["attempts_sent"] == 1


def test_6_duplicate_call_records_never_inflate_the_total():
    u = union([rec("a")], ids("a", "a"))
    assert u["attempts_sent"] == 1 and u["duplicate_call_record_ids"] == 1


def test_reservation_never_dispatched_is_not_sent():
    u = union([rec("r", state="reserved", settled=False)], ids())
    assert u["attempts_sent"] == 0 and u["reserved_not_dispatched"] == 1


def test_attempts_without_ids_are_added_once_and_flagged():
    u = union([rec("a")], ids("a"), {"generation": 2, "judge": 0})
    assert (
        u["attempts_sent"] == 3 and u["unique_attempt_ids"] == 1 and u["attempts_without_ids"] == 2
    )


def test_8_missing_settled_lines_no_longer_overcount(env):
    """MP17 reproduced 258 reported for 194 sent: settled lines lost before a resume."""
    f0, r0 = _run(env, providers())  # two complete items
    s0 = SENT["generation"]
    led = f0.parent / r0["metadata"]["attempt_ledger"]["file"]
    led.write_text("".join(x + "\n" for x in led.read_text(encoding="utf-8").splitlines()
                           if '"event": "settled"' not in x), encoding="utf-8")  # fmt: skip
    cp = json.loads(f0.read_text(encoding="utf-8"))
    cp["rows"] = cp["rows"][:1]
    cp["metadata"]["progress"]["current_item"] = None
    f0.write_text(json.dumps(cp), encoding="utf-8")
    _, r1 = _run(env, providers(), f0)
    ra = r1["disclosure"]["request_attempts"]
    assert ra["generation"] == SENT["generation"]  # exact: s0 + the re-run item, each once
    assert SENT["generation"] > s0 and ra["ledger"]["generation"]["duplicate_call_record_ids"] == 0


def test_9_10_interrupted_resume_chain_is_exact_and_categorised(env):
    f0, _ = _run(env, [_gen(), _gen(at=45, mode="no_response"), _gen(), Counting("judge")])
    f1, _ = _run(env, [_gen(), _gen(), _gen(at=5, mode="unrecorded"), Counting("judge")], f0)
    _, r2 = _run(env, providers(), f1)
    ra = r2["disclosure"]["request_attempts"]
    g = ra["ledger"]["generation"]
    assert ra["generation"] == SENT["generation"] and ra["judge"] == SENT["judge"]
    assert g["uncertain_in_flight"] == 1 and g["ledger_without_call_record"] == 2
    assert g["usage_recovered_from_ledger"] == 1  # the recorded response kept its usage (F-7)
    assert (
        g["confirmed_response_received"]
        + g["uncertain_in_flight"]
        + g["confirmed_transport_failed"]
        == g["unique_attempt_ids"]
    )
    assert ra["ledger"]["authoritative"] is True


# ---------------------------------------------------------------- F-2: ledger failure stops the run


def fail_on(monkeypatch, event, nth=1):
    real, seen, at = al.AttemptLedger._write, {"n": 0}, {}

    def write(self, ev, durable):
        if ev.get("event") == event:
            seen["n"] += 1
            if seen["n"] == nth:
                at["sent"] = dict(SENT)
                raise_from = OSError(28, "No space left on device")
                self.failed = f"OSError: {raise_from}"
                self.problems.append(f"write failed ({event}): injected")
                raise al.LedgerWriteError(
                    f"attempt ledger write failed: {raise_from}"
                ) from raise_from
        return real(self, ev, durable)

    monkeypatch.setattr(al.AttemptLedger, "_write", write)
    return at


def run_failing(env):
    it = iter(providers())
    harness.make_provider = lambda cfg, r=2: next(it)
    out = env / "fail"
    code = harness.main(["--provider", "mock", "--limit", "2", "--out", str(out)])
    (f,) = out.glob("*.json")
    return code, json.loads(f.read_text(encoding="utf-8")), f


@pytest.mark.parametrize(("event", "nth"), [
    ("reserved", 5), ("dispatch_started", 5), ("response_received", 5), ("settled", 5),
    ("reserved", 60),  # deep inside the team arm, under concurrent specialists
])  # fmt: skip
def test_ledger_write_failure_stops_the_run_and_dispatches_nothing_more(
    env, monkeypatch, event, nth
):
    at = fail_on(monkeypatch, event, nth)
    code, rep, f = run_failing(env)
    md = rep["metadata"]
    assert code == 4 and md["status"] == "failed"
    assert (
        md["infrastructure_error"]["kind"] == "attempt_ledger"
        and md["infrastructure_error"]["stage"] == "run"
    )
    assert SENT == at["sent"] or (event in ("response_received", "settled")
                                  and SENT["generation"] == at["sent"]["generation"])  # fmt: skip
    # not an ordinary arm failure, and no later arm ran on a broken ledger
    arms = (md["progress"]["current_item"] or {}).get("arms") or {}
    assert not any("LedgerWriteError" in str(a.get("error")) for a in arms.values())
    assert rep["rows"] == [] and all(not a.get("error") for a in arms.values())  # finished before
    d = rep["disclosure"]
    assert (
        d["generation_tokens"]["complete"] is False
        and d["reported_cost"]["arms"]["complete"] is False
    )
    assert d["request_attempts"]["ledger"]["authoritative"] is False
    lines = (f.parent / md["attempt_ledger"]["file"]).read_text(encoding="utf-8").splitlines()
    assert json.loads(lines[0])["event"] == "ledger_header"  # earlier durable records survive
    assert all(json.loads(x) for x in lines)


def test_no_request_is_sent_when_the_pre_dispatch_record_cannot_be_written(tmp_path, monkeypatch):
    hits = []
    led = al.AttemptLedger(tmp_path / "l.jsonl", "r")
    cfg = ModelConfig(base_url="http://x/v1", model="m")
    p = OpenAICompatibleProvider(cfg, max_retries=0)
    p._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: hits.append(1) or httpx.Response(200))
    )
    r = Runner(p, cfg, max_retries=0, ledger=al.LedgerScope(led, "i", "a"))
    monkeypatch.setattr(al.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError(5, "I/O error")))
    with pytest.raises(al.LedgerWriteError):
        asyncio.run(r.text("generalist_answer", {"prompt": "q"}))
    assert hits == [] and led.failed  # fsync of dispatch_started failed: nothing was sent
    with pytest.raises(al.LedgerWriteError):  # latched: every later attempt is refused too
        asyncio.run(r.text("generalist_answer", {"prompt": "q"}))
    assert hits == []


def test_ledger_creation_failure_fails_closed(env, monkeypatch):
    def broken(self, path, run_uid):
        raise al.LedgerWriteError("cannot create ledger: permission denied")

    monkeypatch.setattr(al.AttemptLedger, "__init__", broken)
    code, rep, _ = run_failing(env)
    assert code == 4 and rep["metadata"]["status"] == "failed"
    assert rep["metadata"]["infrastructure_error"]["stage"] == "create" and SENT == {
        "generation": 0,
        "judge": 0,
    }


def test_resume_import_failure_stops_before_any_request(env, monkeypatch):
    f0, _ = _run(env, [_gen(), _gen(at=45), _gen(), Counting("judge")])
    before = dict(SENT)
    fail_on(monkeypatch, "imported", 3)
    it = iter(providers())
    harness.make_provider = lambda cfg, r=2: next(it)
    code = harness.main(
        ["--provider", "mock", "--limit", "2", "--out", str(env / "x"), "--resume", str(f0)]
    )
    (f,) = (env / "x").glob("*.json")
    md = json.loads(f.read_text(encoding="utf-8"))["metadata"]
    assert code == 4 and md["infrastructure_error"]["stage"] == "resume_import" and SENT == before


def test_carryover_export_failure_refuses_resume_before_any_request(env, monkeypatch):
    f0, _ = _run(env, [_gen(), _gen(at=45), _gen(), Counting("judge")])
    before, prior = dict(SENT), f0.read_bytes()

    def boom(*a):
        raise OSError("cannot build carryover")

    monkeypatch.setattr(harness, "carryover", boom)
    it = iter(providers())
    harness.make_provider = lambda cfg, r=2: next(it)
    with pytest.raises(OSError):
        harness.main(
            ["--provider", "mock", "--limit", "2", "--out", str(env / "y"), "--resume", str(f0)]
        )
    assert SENT == before and f0.read_bytes() == prior  # nothing sent, prior checkpoint intact


# ---------------------------------------------------------------- F-3: replace refs, fsmonitor


def snapshot(repo):
    """Config, refs, index flags and the raw index bytes (any rewrite of .git/index shows)."""

    def out(*a):
        return subprocess.run(["git", "--no-replace-objects", "--no-optional-locks", "-c",
                               "core.fsmonitor=false", *a], cwd=repo, capture_output=True,
                              text=True).stdout  # fmt: skip

    return ((repo / ".git" / "config").read_bytes(), (repo / ".git" / "index").read_bytes(),
            out("for-each-ref"), out("ls-files", "-v"))  # fmt: skip


def refused(repo, pattern):
    before = snapshot(repo)
    with pytest.raises(SystemExit, match=pattern):
        verify(repo)
    assert snapshot(repo) == before  # read-only: config, refs, flags and status unchanged


@pytest.fixture
def repo(tmp_path):
    return build_repo(tmp_path)


def test_clean_repository_without_replace_refs_passes(repo):
    assert (
        prereg.object_substitutions(repo) == [] and verify(repo)["gate_version"] == "prereg-gate-v4"
    )


def test_replace_ref_hiding_an_edited_protocol_is_refused(repo):
    proto = "docs/EVALUATION_PROTOCOL.md"
    orig = git_out(repo, "rev-parse", f"HEAD:{proto}")
    (repo / proto).write_text("EDITED after preregistration\n")
    git(repo, "commit", "-qam", "edit protocol")
    git(repo, "replace", git_out(repo, "rev-parse", f"HEAD:{proto}"), orig)
    refused(repo, r"object substitution present.*replace-ref refs/replace/")


def git_out(repo, *a):
    return subprocess.run(
        ["git", *a], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


def test_any_replace_ref_is_refused_even_on_an_unrelated_object(repo):
    (repo / "notes.txt").write_text("a\n")
    git(repo, "add", "notes.txt")
    git(repo, "commit", "-qm", "n1")
    a = git_out(repo, "rev-parse", "HEAD:notes.txt")
    (repo / "notes.txt").write_text("b\n")
    git(repo, "commit", "-qam", "n2")
    git(repo, "replace", git_out(repo, "rev-parse", "HEAD:notes.txt"), a)
    refused(repo, r"replace-ref")


def test_packed_replace_refs_are_detected(repo):
    (repo / "notes.txt").write_text("a\n")
    git(repo, "add", "notes.txt")
    git(repo, "commit", "-qm", "n1")
    a = git_out(repo, "rev-parse", "HEAD:notes.txt")
    (repo / "notes.txt").write_text("c\n")
    git(repo, "commit", "-qam", "n2")
    git(repo, "replace", git_out(repo, "rev-parse", "HEAD:notes.txt"), a)
    git(repo, "pack-refs", "--all")
    assert not list((repo / ".git" / "refs" / "replace").glob("*"))  # only in packed-refs now
    refused(repo, r"replace-ref")


def test_grafts_file_is_refused(repo):
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "grafts").write_text(git_out(repo, "rev-parse", "HEAD") + "\n")
    refused(repo, r"grafts")


def fsmonitor_hook(repo, sentinel):
    hook = repo / ".git" / "fsm-hook.sh"
    hook.write_text(f"#!/bin/sh\necho ran >> '{sentinel.as_posix()}'\nprintf 'token\\0'\n")
    hook.chmod(0o755)
    return hook.as_posix()


@pytest.mark.parametrize("where", ["repo", "global"])
def test_a_lying_fsmonitor_hook_never_runs_and_cannot_hide_a_change(
    repo, tmp_path, monkeypatch, where
):
    sentinel = tmp_path / "hook-ran.txt"
    hook = fsmonitor_hook(repo, sentinel)
    if where == "repo":
        git(repo, "config", "core.fsmonitor", hook)
        git(repo, "config", "core.fsmonitorHookVersion", "2")
    else:
        home = tmp_path / "home"
        home.mkdir()
        (home / ".gitconfig").write_text(
            f"[core]\n\tfsmonitor = {hook}\n\tfsmonitorHookVersion = 2\n"
        )
        for k in ("HOME", "USERPROFILE"):
            monkeypatch.setenv(k, str(home))
    subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True)  # prime it
    (repo / "seed_chain" / "x.py").write_text("x = 666  # hidden by a lying fsmonitor\n")
    sentinel.unlink(missing_ok=True)
    refused(repo, r"M seed_chain/x\.py")
    assert not sentinel.exists()  # the configured hook was never executed by the gate


def test_untracked_cache_cannot_hide_a_new_protected_file(repo):
    git(repo, "config", "core.untrackedCache", "true")
    git(repo, "update-index", "--untracked-cache")
    subprocess.run(["git", "status", "--porcelain"], cwd=repo, capture_output=True)
    (repo / "seed_chain" / "new_module.py").write_text("x = 1\n")
    refused(repo, r"\?\? seed_chain/new_module\.py")


def test_assume_unchanged_and_fsmonitor_together_are_refused(repo, tmp_path):
    sentinel = tmp_path / "ran.txt"
    git(repo, "config", "core.fsmonitor", fsmonitor_hook(repo, sentinel))
    git(repo, "update-index", "--assume-unchanged", "seed_chain/x.py")
    (repo / "seed_chain" / "x.py").write_text("x = 7\n")
    sentinel.unlink(missing_ok=True)
    refused(repo, r"assume-unchanged seed_chain/x\.py")
    assert not sentinel.exists()


def test_every_gate_git_call_carries_the_safety_options(monkeypatch, repo):
    seen = []
    real = subprocess.run

    def spy(argv, *a, **k):
        if argv[0] == "git":
            seen.append(argv)
        return real(argv, *a, **k)

    monkeypatch.setattr(prereg.subprocess, "run", spy)
    verify(repo)
    safe = ["--no-replace-objects", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c",
            "core.untrackedCache=false"]  # fmt: skip
    assert seen and all(argv[1 : 1 + len(safe)] == safe for argv in seen)


# ---------------------------------------------------------------- F-6: exclusive ledger creation


def test_new_ledger_has_a_header_naming_its_run(tmp_path):
    led = al.AttemptLedger(tmp_path / "l.jsonl", "run-xyz")
    led.close()
    _, _, header = al.AttemptLedger.read(led.path)
    assert header["run_uid"] == "run-xyz" and header["version"] == al.VERSION


def test_an_existing_ledger_is_never_appended_to(tmp_path):
    p = tmp_path / "l.jsonl"
    p.write_text('{"event": "reserved", "attempt_id": "foreign"}\n')
    with pytest.raises(al.LedgerWriteError, match="already exists"):
        al.AttemptLedger(p, "r")
    assert p.read_text() == '{"event": "reserved", "attempt_id": "foreign"}\n'


def test_resume_with_the_right_ledger_is_accepted(env):
    f0, _ = _run(env, [_gen(), _gen(at=45), _gen(), Counting("judge")])
    _, r = _run(env, providers(), f0)
    assert r["metadata"]["status"] == "completed" and r["attempt_ledger"]["imported_attempts"] > 0


@pytest.mark.parametrize("how", ["foreign_header", "other_run_file", "headerless_foreign"])
def test_resume_with_a_ledger_from_another_run_is_refused(env, how):
    f0, r0 = _run(env, [_gen(), _gen(at=45), _gen(), Counting("judge")])
    led = f0.parent / r0["metadata"]["attempt_ledger"]["file"]
    lines = led.read_text(encoding="utf-8").splitlines()
    if how == "foreign_header":
        h = json.loads(lines[0])
        h["run_uid"] = "someone-else"
        led.write_text("\n".join([json.dumps(h), *lines[1:]]) + "\n", encoding="utf-8")
    elif how == "other_run_file":
        f1, r1 = _run(env, providers())  # another, unrelated run's ledger put in its place
        led.write_bytes((f1.parent / r1["metadata"]["attempt_ledger"]["file"]).read_bytes())
    else:  # an MP16-style ledger without a header, whose own records name another run
        body = [json.dumps({**json.loads(x), "run_uid": "other"}) if '"reserved"' in x else x
                for x in lines[1:]]  # fmt: skip
        led.write_text("\n".join(body) + "\n", encoding="utf-8")
    before = dict(SENT)
    it = iter(providers())
    harness.make_provider = lambda cfg, r=2: next(it)
    with pytest.raises(SystemExit, match="belongs to run"):
        harness.main(
            ["--provider", "mock", "--limit", "2", "--out", str(env / "w"), "--resume", str(f0)]
        )
    assert SENT == before and not list((env / "w").glob("*"))  # nothing sent, nothing left behind


def test_resume_with_a_corrupt_ledger_proceeds_but_is_not_authoritative(env):
    f0, r0 = _run(env, [_gen(), _gen(at=45), _gen(), Counting("judge")])
    led = f0.parent / r0["metadata"]["attempt_ledger"]["file"]
    with open(led, "a", encoding="utf-8") as fh:
        fh.write('{"event": "dispatch_st')  # a torn last line
    _, r = _run(env, providers(), f0)
    assert (
        r["attempt_ledger"]["problems"]
        and r["disclosure"]["request_attempts"]["ledger"]["authoritative"] is False
    )


# ---------------------------------------------------------------- F-7: response metadata


def parse_interrupted(tmp_path, body):
    led = al.AttemptLedger(tmp_path / "p.jsonl", "r")
    cfg = ModelConfig(base_url="http://x/v1", model="m")
    p = OpenAICompatibleProvider(cfg, max_retries=0)
    p._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=body))
    )

    def stop(*a, **k):
        raise KeyboardInterrupt("stopped while parsing the reply")

    p._parse = stop
    r = Runner(p, cfg, max_retries=0, ledger=al.LedgerScope(led, "i", "team"))
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(r.text("generalist_answer", {"prompt": "q"}))
    led.close()
    (a,) = al.AttemptLedger.load(led.path)[0].values()
    return a


BODY = {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
        "model": "m-04-28", "provider": "DeepInfra",
        "usage": {"prompt_tokens": 1234, "completion_tokens": 56, "cost": 0.0021}}  # fmt: skip


def test_response_metadata_survives_an_interrupted_parse(tmp_path):
    a = parse_interrupted(tmp_path, BODY)
    assert a["state"] == "response_received" and not a.get("settled")
    assert (a["usage_prompt_tokens"], a["usage_completion_tokens"], a["reported_cost"]) == (
        1234,
        56,
        0.0021,
    )
    assert (a["returned_model"], a["returned_provider"], a["finish_reason"], a["http_status"]) == (
        "m-04-28",
        "DeepInfra",
        "stop",
        200,
    )
    assert a["response_received_at"]


@pytest.mark.parametrize(("usage", "present"), [
    ({}, set()),
    ({"prompt_tokens": 5, "completion_tokens": 2}, {"usage_prompt_tokens", "usage_completion_tokens"}),
    ({"prompt_tokens": 5, "completion_tokens": 2, "cost": 0.1},
     {"usage_prompt_tokens", "usage_completion_tokens", "reported_cost"}),
    ({"prompt_tokens": "five", "cost": -1}, set()),  # malformed: unknown, never coerced
])  # fmt: skip
def test_only_reported_metadata_is_stored(tmp_path, usage, present):
    a = parse_interrupted(tmp_path, {**BODY, "usage": usage})
    keys = {"usage_prompt_tokens", "usage_completion_tokens", "reported_cost"}
    assert keys & set(a) == present


def test_recovered_usage_is_used_once_and_unknown_usage_keeps_totals_incomplete():
    led_rec = {"attempt_id": "a", "state": "response_received", "kind": "generation",
               "usage_prompt_tokens": 10, "usage_completion_tokens": 5, "reported_cost": 0.5}  # fmt: skip
    d = harness.disclosure([], ["baseline"], None, None,
                           {"records": {"a": led_rec}, "live": False, "problems": [], "prior_missing": False,
                            "write_failed": False})  # fmt: skip
    assert d["request_attempts"]["generation"] == 1
    assert (
        d["generation_tokens"]["known_total"] == 15 and d["generation_tokens"]["complete"] is True
    )
    assert d["reported_cost"]["arms"]["known_usd"] == 0.5
    led_rec2 = {"attempt_id": "b", "state": "dispatch_started", "kind": "generation"}
    d2 = harness.disclosure([], ["baseline"], None, None,
                            {"records": {"a": led_rec, "b": led_rec2}, "live": False, "problems": [],
                             "prior_missing": False, "write_failed": False})  # fmt: skip
    assert (
        d2["request_attempts"]["generation"] == 2 and d2["generation_tokens"]["complete"] is False
    )
    assert d2["reported_cost"]["arms"]["usd"] is None


def test_repeated_resume_with_recovered_usage_never_double_counts(env):
    f0, _ = _run(env, [_gen(), _gen(at=45, mode="unrecorded"), _gen(), Counting("judge")])
    _, a = _run(env, providers(), f0)
    sent_a = dict(SENT)
    SENT.update(generation=0, judge=0)
    _, b = _run(env, providers(), f0)  # the same checkpoint resumed again
    for rep in (a, b):
        g = rep["disclosure"]["request_attempts"]["ledger"]["generation"]
        assert g["usage_recovered_from_ledger"] == 1 and g["duplicate_call_record_ids"] == 0
    assert a["disclosure"]["request_attempts"]["generation"] == sent_a["generation"]
