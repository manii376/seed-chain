"""MP16: durable per-attempt ledger (H-1), unique discarded-segment identity (H-2), Git index-flag
and ignored-file detection in the preregistration gate (H-3), and Markdown code/rule/lettered
list preservation with a prose-only claim-judge input (H-4).

Deterministic mocks with explicit asyncio barriers and throwaway git repositories only: no live
API, no benchmark data, no experiment. Nothing here shows whether a provider received or billed
a request: an interrupted dispatch is recorded as uncertain, which is the point."""

import asyncio
import hashlib
import json
import os
import subprocess
from pathlib import Path

import httpx
import pytest
from test_mp13_hardening import build_repo, git, verify

from seed_chain import answer_format
from seed_chain import attempt_ledger as al
from seed_chain import provider as prov
from seed_chain.config import ModelConfig
from seed_chain.contracts import FinalAnswer
from seed_chain.evaluation import harness, prereg
from seed_chain.mock import MockProvider
from seed_chain.pipeline import render_text
from seed_chain.provider import BudgetExceeded, OpenAICompatibleProvider, Runner

ROOT = Path(__file__).resolve().parent.parent
REAL_SLEEP = asyncio.sleep


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in [k for k in os.environ if k.startswith("SEED_")]:
        monkeypatch.delenv(k)
    saved = dict(os.environ)
    yield tmp_path
    for k in set(os.environ) - set(saved):
        del os.environ[k]


@pytest.fixture
def fast(monkeypatch):
    async def tick(s):  # retries back off instantly, but still yield to the loop
        await REAL_SLEEP(0)

    monkeypatch.setattr(prov.asyncio, "sleep", tick)


OK = {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
      "model": "m", "usage": {"prompt_tokens": 3, "completion_tokens": 2}}  # fmt: skip


def http_runner(tmp, handler, *, max_calls=120, retries=2, ledger_cls=al.AttemptLedger,
                concurrency=8):  # fmt: skip
    led = ledger_cls(tmp / "run.attempts.jsonl", "run-1")
    cfg = ModelConfig(base_url="http://x/v1", model="m")
    p = OpenAICompatibleProvider(cfg, max_retries=retries)
    p._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    r = Runner(p, cfg, max_calls=max_calls, max_retries=retries, concurrency=concurrency,
               ledger=al.LedgerScope(led, "item-1", "team"))  # fmt: skip
    return led, r


def reload(led):
    led.close()
    return al.AttemptLedger.load(led.path)


def call(r):
    return r.text("generalist_answer", {"prompt": "q"})


class Gate:
    """An async transport handler that holds each request until released."""

    def __init__(self, n=1, first=None):
        self.entered, self.release, self.n, self.hits, self.first = (
            asyncio.Event(),
            asyncio.Event(),
            n,
            0,
            first,
        )

    async def __call__(self, request):
        self.hits += 1
        if self.first and self.hits == 1:
            return httpx.Response(self.first, json={})
        if self.hits - (1 if self.first else 0) >= self.n:
            self.entered.set()
        await self.release.wait()
        return httpx.Response(200, json=OK)


async def interrupt_in_flight(r, gate, calls=1):
    tasks = [asyncio.ensure_future(call(r)) for _ in range(calls)]
    await gate.entered.wait()  # every request is in the transport, awaiting a response
    for t in tasks:
        t.cancel()
    for t in tasks:
        with pytest.raises(asyncio.CancelledError):
            await t


# ---------------------------------------------------------------- H-1: lifecycle and interruptions


def test_completed_attempt_has_full_lifecycle_and_is_settled(tmp_path):
    led, r = http_runner(tmp_path, lambda req: httpx.Response(200, json=OK))
    assert asyncio.run(call(r)) == "ok"
    rec = r.usage.call_log[0]
    (aid,) = rec["attempt_ids"]
    recs, problems = reload(led)
    a = recs[aid]
    assert problems == [] and a["state"] == "response_received" and a["http_status"] == 200
    assert a["settled"] and a["logical_call_id"] == rec["logical_call_id"] and a["retry_index"] == 0
    assert (a["item"], a["arm"], a["agent"], a["model"], a["run_uid"]) == ("item-1", "team",
                                                                         "generalist_answer", "m", "run-1")  # fmt: skip
    events = [json.loads(x)["event"] for x in led.path.read_text().splitlines()]
    assert events == [
        "ledger_header",
        "reserved",
        "dispatch_started",
        "response_received",
        "settled",
    ]


def test_1_interrupted_before_reservation_leaves_no_attempt(tmp_path):
    hits = []
    led, r = http_runner(tmp_path, lambda req: hits.append(1) or httpx.Response(200, json=OK),
                         max_calls=0)  # fmt: skip
    with pytest.raises(BudgetExceeded):
        asyncio.run(call(r))
    assert hits == [] and reload(led)[0] == {} and r.usage.provider_request_attempts == 0


def test_2_failure_after_reservation_before_dispatch_is_not_dispatched(tmp_path):
    class DiskFull(al.AttemptLedger):
        def emit(self, event, attempt_id, durable=None, **data):
            if event == al.DISPATCHED:
                raise OSError("disk full while persisting dispatch_started")
            super().emit(event, attempt_id, durable, **data)

    hits = []
    led, r = http_runner(tmp_path, lambda req: hits.append(1) or httpx.Response(200, json=OK),
                         ledger_cls=DiskFull)  # fmt: skip
    with pytest.raises(OSError):
        asyncio.run(call(r))
    recs, _ = reload(led)
    assert hits == []  # nothing was sent: the transport is only called after a durable record
    assert [x["state"] for x in recs.values()] == ["reserved_not_dispatched"]
    assert r.usage.provider_request_attempts == 1  # the cap slot stays spent (conservative)
    s = al.summarise(recs, live=False)["generation"]
    assert s["attempts_possibly_sent"] == 0 and s["reserved_not_dispatched"] == 1


@pytest.mark.parametrize("calls", [1, 4])
def test_3_4_7_interrupted_while_in_flight_is_uncertain_never_lost(tmp_path, calls):
    async def go():
        gate = Gate(n=calls)
        led, r = http_runner(tmp_path, gate)
        await interrupt_in_flight(r, gate, calls)
        return led, r, gate

    led, r, gate = asyncio.run(go())
    recs, _ = reload(led)
    assert gate.hits == calls == len(recs) == r.usage.provider_request_attempts
    assert len({x["attempt_id"] for x in recs.values()}) == calls  # never a shared id
    assert all(x["state"] == "interrupted_unknown" and not x.get("settled") for x in recs.values())
    assert r.usage.call_log == []  # the call records never saw these attempts (the MP14 gap)
    s = al.summarise(recs, live=False)["generation"]
    assert s["attempts_possibly_sent"] == calls and s["uncertain_in_flight"] == calls
    assert s["confirmed_response_received"] == 0  # never presented as a provider receipt
    assert s["unsettled_attempts"] == calls and s["usage_complete"] is False  # never free


def test_5_interrupted_after_response_before_call_record(tmp_path):
    class StopAfterResponse(al.AttemptLedger):
        def emit(self, event, attempt_id, durable=None, **data):
            super().emit(event, attempt_id, durable, **data)
            if event == al.RECEIVED:
                raise KeyboardInterrupt("stopped after the response, before the call record")

    led, r = http_runner(tmp_path, lambda req: httpx.Response(200, json=OK),
                         ledger_cls=StopAfterResponse)  # fmt: skip
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(call(r))
    recs, _ = reload(led)
    (a,) = recs.values()
    assert a["state"] == "response_received" and not a.get("settled") and r.usage.call_log == []
    s = al.summarise(recs, live=False)["generation"]
    assert s["confirmed_response_received"] == 1 and s["unsettled_attempts"] == 1
    assert s["usage_complete"] is False  # its usage was never recorded: unknown, not zero


def test_6_interrupted_during_a_retry(tmp_path, fast):
    async def go():
        gate = Gate(n=1, first=503)
        led, r = http_runner(tmp_path, gate)
        await interrupt_in_flight(r, gate)
        return led, r

    led, r = asyncio.run(go())
    recs, _ = reload(led)
    first, second = sorted(recs.values(), key=lambda x: x["retry_index"])
    assert first["state"] == "response_received" and first["http_status"] == 503
    assert second["state"] == "interrupted_unknown"
    assert first["logical_call_id"] == second["logical_call_id"]  # one logical call, two attempts
    assert first["attempt_id"] != second["attempt_id"] and r.usage.provider_request_attempts == 2


def test_transport_failure_is_confirmed_and_retries_get_new_ids(tmp_path, fast):
    def handler(request):
        raise httpx.ConnectError("refused")

    led, r = http_runner(tmp_path, handler, retries=2)
    with pytest.raises(prov.ProviderError):
        asyncio.run(call(r))
    recs, _ = reload(led)
    assert len(recs) == 3 == r.usage.provider_request_attempts
    assert {x["state"] for x in recs.values()} == {"transport_failed"}
    assert sorted(x["retry_index"] for x in recs.values()) == [0, 1, 2]
    assert all(x["settled"] for x in recs.values())  # the failed call has a record (usage unknown)


def test_cap_and_ledger_never_diverge_under_concurrency(tmp_path):
    async def go():
        led, r = http_runner(tmp_path, lambda req: httpx.Response(200, json=OK), max_calls=5,
                             concurrency=50)  # fmt: skip
        res = await asyncio.gather(*[call(r) for _ in range(40)], return_exceptions=True)
        return led, r, res

    led, r, res = asyncio.run(go())
    recs, _ = reload(led)
    assert r.usage.provider_request_attempts == 5 == len(recs)
    assert sum(isinstance(x, BudgetExceeded) for x in res) == 35
    assert len({x["attempt_id"] for x in recs.values()}) == 5


def test_a_terminal_state_is_never_downgraded(tmp_path):
    led = al.AttemptLedger(tmp_path / "l.jsonl", "r")
    aid = led.reserve(item="i", arm="a", agent="x", logical_call_id="c", retry_index=0, model="m")
    led.emit(al.DISPATCHED, aid)
    led.emit(al.RECEIVED, aid, http_status=200)
    led.emit(al.DISPATCHED, aid)  # a stray later event
    led.import_records({aid: {"attempt_id": aid, "state": "interrupted_unknown"}}, "older")
    assert led.records[aid]["state"] == "response_received"
    recs, _ = reload(led)
    assert recs[aid]["state"] == "response_received"


def test_a_truncated_last_line_is_reported_and_earlier_attempts_survive(tmp_path):
    led = al.AttemptLedger(tmp_path / "l.jsonl", "r")
    aid = led.reserve(item="i", arm="a", agent="x", logical_call_id="c", retry_index=0, model="m")
    led.emit(al.DISPATCHED, aid)
    led.close()
    with open(led.path, "a", encoding="utf-8") as f:
        f.write('{"event": "response_rec')  # a crash mid-write
    recs, problems = al.AttemptLedger.load(led.path)
    assert recs[aid]["state"] == "interrupted_unknown" and problems and "truncated" in problems[0]


# ---------------------------------------------------------------- H-1: harness chains vs ground truth


SENT = {"generation": 0, "judge": 0}


class Counting(MockProvider):
    """Counts every attempt the job cap let through; may stop the run at its n-th call:
    mode "before_send" (nothing sent), "no_response" (sent, the response never arrives: truly
    uncertain) or "unrecorded" (the response arrived, the call record was never written)."""

    def __init__(self, kind, at=None, mode="no_response"):
        super().__init__()
        self.kind, self.n, self.at, self.mode = kind, 0, at, mode

    async def complete(self, req):
        self.n += 1
        stop = self.at == self.n
        if stop and self.mode == "before_send":
            raise KeyboardInterrupt("before sending")
        inner = req.before_send

        def counted():
            inner()
            SENT[self.kind] += 1

        req.before_send = counted
        if stop and self.mode == "no_response":

            def lost(outcome, info):  # the process stops while waiting for the response
                raise KeyboardInterrupt("in flight: no response recorded")

            req.after_attempt = lost
        out = await super().complete(req)
        if stop:
            raise KeyboardInterrupt("after the response, before the call record")
        return out


def _run(env, providers, resume=None, out=None):
    it = iter(providers)
    harness.make_provider = lambda cfg, r=2: next(it)
    out = env / (out or f"run{len(list(env.glob('run*')))}")
    args = ["--provider", "mock", "--limit", "2", "--out", str(out)]
    try:
        harness.main(args + (["--resume", str(resume)] if resume else []))
    except KeyboardInterrupt:
        pass
    (f,) = out.glob("*.json")
    return f, json.loads(f.read_text(encoding="utf-8"))


def _gen(**k):
    return Counting("generation", **k)


@pytest.mark.parametrize(("mode", "uncertain", "unrecorded"), [
    ("before_send", 0, 0), ("no_response", 3, 0), ("unrecorded", 0, 3)])  # fmt: skip
def test_10_resume_chain_counts_every_attempt_exactly_once(env, monkeypatch, mode, uncertain,
                                                           unrecorded):  # fmt: skip
    monkeypatch.setattr(harness, "make_provider", harness.make_provider)
    SENT.update(generation=0, judge=0)
    f0, _ = _run(env, [_gen(), _gen(at=45, mode=mode), _gen(), Counting("judge")])
    f1, _ = _run(env, [_gen(), _gen(), _gen(at=5, mode=mode), Counting("judge")], f0)
    f2, _ = _run(env, [_gen(), _gen(), _gen(), Counting("judge", at=4, mode=mode)], f1)
    _, r3 = _run(env, [_gen(), _gen(), _gen(), Counting("judge")], f2)
    ra, led = r3["disclosure"]["request_attempts"], r3["attempt_ledger"]
    assert r3["metadata"]["status"] == "completed"
    assert ra["generation"] == SENT["generation"] and ra["judge"] == SENT["judge"]  # exact
    both = lambda k: led["generation"][k] + led["judge"][k]  # noqa: E731
    assert both("uncertain_in_flight") == uncertain  # never shown as a provider receipt
    assert both("unsettled_attempts") == uncertain + unrecorded
    # the call records alone miss exactly the unsettled attempts; the ledger does not
    missing = SENT["generation"] + SENT["judge"] - ra["generation_from_call_records"] - ra[
        "judge_from_call_records"]  # fmt: skip
    assert missing == uncertain + unrecorded and ra["ledger"]["authoritative"] is True
    unknown = uncertain + unrecorded > 0  # their usage is unknown, never free
    # usage is unknown only where no response was recorded; a recorded response carries its
    # usage in the ledger (MP18 F-7), so an unrecorded call record no longer loses it
    gen_uncertain = led["generation"]["uncertain_in_flight"]
    assert r3["disclosure"]["generation_tokens"]["complete"] is (gen_uncertain == 0)
    if unknown and led["generation"]["unsettled_attempts"]:  # the mock reports no cost
        assert r3["disclosure"]["reported_cost"]["arms"]["usd"] is None


def test_9_interrupted_resume_recovery_then_resumed_again(env, monkeypatch):
    monkeypatch.setattr(harness, "make_provider", harness.make_provider)
    SENT.update(generation=0, judge=0)
    f0, _ = _run(env, [_gen(), _gen(at=45), _gen(), Counting("judge")])
    real = al.AttemptLedger.import_records

    def crash(self, records, source):
        real(self, dict(list(records.items())[:10]), source)  # part of the import, then stop
        raise KeyboardInterrupt("interrupted while importing")

    monkeypatch.setattr(al.AttemptLedger, "import_records", crash)
    it = iter([_gen(), _gen(), _gen(), Counting("judge")])
    harness.make_provider = lambda cfg, r=2: next(it)
    with pytest.raises(KeyboardInterrupt):  # stopped before its first checkpoint was written
        harness.main(["--provider", "mock", "--limit", "2", "--out", str(env / "broken"),
                      "--resume", str(f0)])  # fmt: skip
    monkeypatch.setattr(al.AttemptLedger, "import_records", real)
    _, r = _run(env, [_gen(), _gen(), _gen(), Counting("judge")], f0)  # the same checkpoint again
    ra = r["disclosure"]["request_attempts"]
    assert ra["generation"] == SENT["generation"] and ra["judge"] == SENT["judge"]


def test_8_interrupted_during_checkpoint_persistence(env, monkeypatch):
    monkeypatch.setattr(harness, "make_provider", harness.make_provider)
    SENT.update(generation=0, judge=0)
    real, n = harness.write_atomic, {"i": 0}

    def flaky(path, data):
        n["i"] += 1
        if n["i"] == 6:  # mid-run, while writing the checkpoint
            raise KeyboardInterrupt("killed while persisting")
        real(path, data)

    monkeypatch.setattr(harness, "write_atomic", flaky)
    f0, _ = _run(env, [_gen(), _gen(), _gen(), Counting("judge")])
    monkeypatch.setattr(harness, "write_atomic", real)
    _, r = _run(env, [_gen(), _gen(), _gen(), Counting("judge")], f0)
    ra = r["disclosure"]["request_attempts"]
    assert r["metadata"]["status"] == "completed"
    assert ra["generation"] == SENT["generation"] and ra["judge"] == SENT["judge"]


def test_repeated_resume_of_one_checkpoint_never_duplicates_attempts(env, monkeypatch):
    monkeypatch.setattr(harness, "make_provider", harness.make_provider)
    SENT.update(generation=0, judge=0)
    f0, _ = _run(env, [_gen(), _gen(at=45), _gen(), Counting("judge")])
    before = dict(SENT)
    _, a = _run(env, [_gen(), _gen(), _gen(), Counting("judge")], f0)
    after_a = dict(SENT)
    _, b = _run(env, [_gen(), _gen(), _gen(), Counting("judge")], f0)
    # each resumed result counts run 0 once plus its own new attempts
    for rep, new in ((a, after_a["generation"] - before["generation"]),
                     (b, SENT["generation"] - after_a["generation"])):  # fmt: skip
        assert rep["disclosure"]["request_attempts"]["generation"] == before["generation"] + new
        assert rep["attempt_ledger"]["imported_attempts"] > 0


def test_ledger_is_in_metadata_and_a_missing_prior_ledger_is_never_authoritative(env, monkeypatch):
    monkeypatch.setattr(harness, "make_provider", harness.make_provider)
    f0, r0 = _run(env, [_gen(), _gen(at=45), _gen(), Counting("judge")])
    assert r0["metadata"]["attempt_ledger"]["file"].endswith(".attempts.jsonl")
    (f0.parent / r0["metadata"]["attempt_ledger"]["file"]).unlink()
    _, r = _run(env, [_gen(), _gen(), _gen(), Counting("judge")], f0)
    assert r["metadata"]["attempt_ledger"]["prior_missing"] is True
    assert r["disclosure"]["request_attempts"]["ledger"]["authoritative"] is False


# ---------------------------------------------------------------- H-2: segment identity


def seg(source="A", item="i", arm="team", kind="generation", ids=("a1",), n=None, state="running"):
    e = {"source": source, "item": item, "arm": arm, "kind": kind, "state": state,
         "logical_calls": 1, "provider_request_attempts": len(ids) if n is None else n,
         "total_tokens_known": 5, "calls_without_usage": 0, "reported_cost_known_usd": None,
         "reported_cost_complete": False}  # fmt: skip
    return harness._with_id(e, sorted(ids)) if ids else e


def co(discarded, pm_extra=None):
    pm = {"run_uid": "Z", "evaluation_id": "T", "progress": {}, **(pm_extra or {}),
          "resume_carryover": {"discarded": discarded}}  # fmt: skip
    return harness.carryover(Path("p"), pm, None)


def test_same_segment_twice_counts_once():
    s = seg(ids=("a1", "a2"))
    c = co([s, dict(s)])
    assert len(c["discarded"]) == 1 and c["totals"]["generation"]["provider_request_attempts"] == 2
    assert c["exact"] is True


def test_distinct_segments_sharing_run_item_arm_kind_stay_separate():
    c = co([seg(ids=("a1",)), seg(ids=("a2", "a3"))])
    assert len(c["discarded"]) == 2 and c["totals"]["generation"]["provider_request_attempts"] == 3
    assert len(set(c["totals"]["generation"]["segment_ids"])) == 2


def test_same_second_runs_and_multiple_kinds():
    c = co([seg(source="run-A", ids=("a1",)), seg(source="run-B", ids=("b1",)),
            seg(source="run-A", kind="judge", ids=("j1",))])  # fmt: skip
    assert c["totals"]["generation"]["provider_request_attempts"] == 2
    assert c["totals"]["judge"]["provider_request_attempts"] == 1


def test_legacy_segment_gets_a_stable_id_across_repeated_loading():
    legacy = seg(ids=(), n=4)
    assert "segment_id" not in legacy
    first = co([legacy])
    again = co(first["discarded"])  # the migrated checkpoint loaded again
    assert first["discarded"][0]["segment_id"] == again["discarded"][0]["segment_id"]
    assert first["discarded"][0]["segment_id"].startswith("legacy-")
    assert again["totals"]["generation"]["provider_request_attempts"] == 4


def test_indistinguishable_legacy_records_are_marked_not_exact():
    legacy = seg(ids=(), n=4)
    c = co([legacy, dict(legacy)])
    assert c["ambiguous_legacy_duplicates"] == 1 and c["exact"] is False
    other = seg(ids=(), n=5)  # differs in content: a different segment
    c2 = co([legacy, other])
    assert c2["totals"]["generation"]["provider_request_attempts"] == 9 and c2["exact"] is True


def test_duplicate_attempt_ids_across_merged_checkpoints_count_once():
    c = co([seg(ids=("a1", "a2")), seg(ids=("a2", "a3"), state="finished_arm")])
    t = c["totals"]["generation"]
    assert t["provider_request_attempts"] == 3 and t["duplicate_attempt_ids"] == 1
    assert c["exact"] is False


def test_segment_ids_survive_serialization_and_resume(env, monkeypatch):
    monkeypatch.setattr(harness, "make_provider", harness.make_provider)
    f0, _ = _run(env, [_gen(), _gen(at=45), _gen(), Counting("judge")])
    f1, r1 = _run(env, [_gen(), _gen(), _gen(at=5), Counting("judge")], f0)
    _, r2 = _run(env, [_gen(), _gen(), _gen(), Counting("judge")], f1)
    ids1 = {e["segment_id"] for e in r1["metadata"]["resume_carryover"]["discarded"]}
    ids2 = {e["segment_id"] for e in r2["metadata"]["resume_carryover"]["discarded"]}
    assert ids1 and ids1 < ids2  # inherited unchanged, new ones added
    assert all(e["attempt_ids"] for e in r2["metadata"]["resume_carryover"]["discarded"])


# ---------------------------------------------------------------- H-3: git bypasses


def snapshot(repo):
    st = subprocess.run(["git", "status", "--porcelain", "--ignored", "--untracked-files=all"],
                        cwd=repo, capture_output=True, text=True).stdout  # fmt: skip
    flags = subprocess.run(
        ["git", "ls-files", "-v"], cwd=repo, capture_output=True, text=True
    ).stdout
    files = {str(p.relative_to(repo)): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in repo.rglob("*") if p.is_file() and ".git" not in p.parts}  # fmt: skip
    return st, flags, files


def refused(repo, pattern):
    before = snapshot(repo)
    with pytest.raises(SystemExit, match=pattern):
        verify(repo)
    assert snapshot(repo) == before  # read-only: flags, status and files unchanged


@pytest.fixture
def repo(tmp_path):
    return build_repo(tmp_path)


def test_clean_tree_passes_read_only(repo):
    before = snapshot(repo)
    assert verify(repo)["gate_version"] == "prereg-gate-v4"
    assert snapshot(repo) == before


def test_assume_unchanged_source_is_refused_even_unmodified(repo):
    git(repo, "update-index", "--assume-unchanged", "seed_chain/x.py")
    refused(repo, r"assume-unchanged seed_chain/x\.py")
    (repo / "seed_chain/x.py").write_text("x = 99\n")
    refused(repo, r"assume-unchanged seed_chain/x\.py")


def test_skip_worktree_source_is_refused(repo):
    git(repo, "update-index", "--skip-worktree", "seed_chain/x.py")
    (repo / "seed_chain/x.py").write_text("x = 98\n")
    refused(repo, r"skip-worktree seed_chain/x\.py")


def test_module_hidden_by_info_exclude_is_refused(repo):
    (repo / ".git/info/exclude").write_text("seed_chain/evil.py\n")
    (repo / "seed_chain/evil.py").write_text("import os\n")
    refused(repo, r"ignored seed_chain/evil\.py")


def test_prompt_hidden_by_committed_nested_gitignore_is_refused(repo):
    (repo / "prompts/.gitignore").write_text("*.toml\n")
    git(repo, "add", "prompts/.gitignore")
    git(repo, "commit", "-qm", "ignore toml prompts")
    (repo / "prompts/runtime/secret.toml").write_text("name = 'x'\n")
    refused(repo, r"ignored prompts/runtime/secret\.toml")


def test_file_hidden_by_global_excludes_is_refused(repo, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "ignore").write_text("*.py\n")
    (home / ".gitconfig").write_text(f"[core]\n\texcludesFile = {(home / 'ignore').as_posix()}\n")
    for k in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(k, str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg"))
    (repo / "seed_chain/hidden.py").write_text("x = 1\n")
    refused(repo, r"ignored seed_chain/hidden\.py")


def test_generated_caches_and_unrelated_local_files_are_allowed(repo):
    for rel in ("seed_chain/__pycache__/x.cpython-312.pyc", "seed_chain/.ruff_cache/a",
                ".claude/settings.json", ".codex/config.toml"):  # fmt: skip
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text("x")
    (repo / ".gitignore").write_text("__pycache__/\n.ruff_cache/\n")
    git(repo, "commit", "-qam", "ignore caches")
    before = snapshot(repo)
    assert verify(repo)["protocol"]["status"] == "verified"
    assert snapshot(repo) == before


def test_a_cache_name_cannot_hide_a_module_outside_a_cache_dir(repo):
    (repo / ".gitignore").write_text("__pycache__/\n*.py\n")
    git(repo, "commit", "-qam", "over-broad ignore")
    (repo / "seed_chain/__pycache__").mkdir()
    (repo / "seed_chain/__pycache__/ok.pyc").write_text("b")
    (repo / "seed_chain/real_module.py").write_text("x = 1\n")
    refused(repo, r"ignored seed_chain/real_module\.py")


@pytest.mark.parametrize(("mutate", "pattern"), [
    (lambda r: (r / "seed_chain/new.py").write_text("x"), r"\?\? seed_chain/new\.py"),
    (lambda r: (r / "docs/EVALUATION_PROTOCOL.md").write_text("edited\n"), "EVALUATION_PROTOCOL.md has uncommitted"),
    (lambda r: ((r / "seed_chain/x.py").write_text("x = 5\n"), git(r, "add", "seed_chain/x.py")), r"M seed_chain/x\.py"),
])  # fmt: skip
def test_existing_refusals_still_hold(repo, mutate, pattern):
    mutate(repo)
    refused(repo, pattern)


def test_git_environment_overrides_cannot_point_the_gate_elsewhere(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "empty-index"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path))
    (repo / "seed_chain/evil.py").write_text("x")
    refused(repo, r"\?\? seed_chain/evil\.py")


def test_unsafe_conditions_lists_every_problem(repo):
    git(repo, "update-index", "--assume-unchanged", "seed_chain/x.py")
    (repo / ".git/info/exclude").write_text("seed_chain/h.py\n")
    (repo / "seed_chain/h.py").write_text("x")
    (repo / "prompts/u.md").write_text("x")
    assert sorted(prereg.unsafe_conditions(repo)) == [
        "?? prompts/u.md",
        "assume-unchanged seed_chain/x.py",
        "ignored seed_chain/h.py",
    ]


# ---------------------------------------------------------------- H-4: Markdown blocks


def fa(*sentences, caveats=()):
    return {"answer": [{"sentence": s, "claims": ["C1"]} for s in sentences],
            "assumptions_section": [{"sentence": s, "claims": ["C2"]} for s in caveats]}  # fmt: skip


def body(*sentences):
    out = answer_format.from_final_answer(fa(*sentences))
    return out.split("Answer:\n", 1)[1].split("\n\nAssumptions and caveats:", 1)[0]


PY = "```python\ndef f(x):\n    return x * 2\n```"


@pytest.mark.parametrize(("parts", "expected"), [
    (["Use this:", PY], "Use this:\n\n" + PY),
    (["```bash\nls -la | grep '.py'\n```"], "```bash\nls -la | grep '.py'\n```"),
    (['```json\n{"a": [1, 2]}\n```'], '```json\n{"a": [1, 2]}\n```'),
    (["Run:", "```python", "def f(x):", "    return x * 2", "```", "Then call it."],
     "Run:\n\n" + PY + "\n\nThen call it."),  # split across entries: reassembled verbatim
    (["Start:", "```text", "no closing fence", "More code"],
     "Start:\n\n```text\nno closing fence\nMore code"),  # unclosed: kept, nothing invented
    (["A:", "```python\na = 1\n```", "B:", "```bash\necho b\n```"],
     "A:\n\n```python\na = 1\n```\n\nB:\n\n```bash\necho b\n```"),
    (["```", "    indented line", "\ttabbed", "```"], "```\n    indented line\n\ttabbed\n```"),
    (["Part one.", "---", "Part two."], "Part one.\n\n---\n\nPart two."),
    (["Intro.", "***", "\nNew section."], "Intro.\n\n***\n\nNew section."),
    (["a) first", "b) second", "c) third"], "a) first\nb) second\nc) third"),
    (["a) first", "   - nested detail", "b) second"], "a) first\n   - nested detail\nb) second"),
    (["Prose before.", "```python\nx = 1\n```", "- list after", "| t | u |"],
     "Prose before.\n\n```python\nx = 1\n```\n\n- list after\n| t | u |"),
])  # fmt: skip
def test_code_rules_and_lettered_lists_are_preserved(parts, expected):
    assert body(*parts) == expected


def test_claim_tags_never_enter_code():
    final = FinalAnswer.model_validate({"answer": [
        {"sentence": "Run:", "claims": ["C1"]}, {"sentence": "```bash", "claims": ["C2"]},
        {"sentence": "rm -i x", "claims": ["C2"]}, {"sentence": "```", "claims": ["C3"]},
        {"sentence": "Done.", "claims": ["C4"]}], "assumptions_section": []})  # fmt: skip
    assert render_text(final) == "Run: [C1]\n\n```bash\nrm -i x\n```\n[C2] [C3]\n\nDone. [C4]"


def test_claim_judge_gets_prose_not_code():
    text = answer_format.from_final_answer(fa(
        "Call f with a number.", PY, "It returns **twice** the input; `f(2)` is 4.", "---",
        "a) Works for ints.", caveats=["Untested for floats."]))  # fmt: skip
    assert answer_format.sentences(text) == [
        "Call f with a number.", "It returns **twice** the input; `f(2)` is 4.",
        "a) Works for ints.", "Untested for floats."]  # fmt: skip
    assert answer_format.code_blocks(text) == 1
    assert "return x * 2" in text  # code stays in the answer users see


def test_baseline_code_is_not_read_as_layout_headings():
    raw = ("Answer:\nHere:\n```text\nAnswer: this line is code\nAssumptions: also code\n```\n\n"
           "Assumptions and caveats:\n- None stated.")  # fmt: skip
    out, conformed = answer_format.normalise(raw)
    assert conformed and "Answer: this line is code\nAssumptions: also code" in out
    assert out.endswith("Assumptions and caveats:\n- None stated.")


def test_three_arms_share_the_code_contract():
    team = answer_format.from_final_answer(fa("Run:", "```bash", "ls", "```"))
    base, _ = answer_format.normalise(
        "Answer:\nRun:\n\n```bash\nls\n```\n\nAssumptions and caveats:\n- None stated."
    )
    assert team == base


def test_harness_records_claim_judge_input_apart_from_answer(env):
    from test_evaluation_fairness import run_eval

    _, rep = run_eval(env / "r")
    for a in rep["rows"][0]["arms"].values():
        cj = a["claim_judge_input"]
        assert cj["version"] == answer_format.JUDGE_INPUT_VERSION and cj["sentences"] >= 1
        assert cj["code_blocks_excluded"] == 0 and a["answer"] and a["judge_text"] != a["answer"]


def test_shared_instruction_asks_for_whole_code_blocks():
    i = answer_format.INSTRUCTION
    assert "one whole code block from its opening fence to its closing fence" in i
    assert '"---"' in i and '"a)"' in i
