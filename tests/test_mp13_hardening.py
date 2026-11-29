"""MP13: canonical protocol binding, untracked result-affecting files, explicit quantization
identity, all-items-first pairwise reporting, Markdown preservation, unknown-usage reporting and
exact-once accounting of discarded work. Mock providers and throwaway local git repositories
only: no live API, no benchmark data, no experiment."""

import json
import os
import subprocess
from pathlib import Path

import pytest
from pydantic import SecretStr
from test_evaluation_fairness import per_arm_providers, run_eval

from seed_chain import answer_format, identity
from seed_chain.config import ModelConfig
from seed_chain.evaluation import harness, prereg
from seed_chain.mock import MockProvider
from seed_chain.provider import BudgetExceeded

ROOT = Path(__file__).resolve().parent.parent
PINNED = ModelConfig(base_url="https://openrouter.ai/api/v1", model="qwen/qwen3-14b",
                     provider_order=["deepinfra/fp8"], quantizations=["fp8"],
                     api_key=SecretStr("k"))  # fmt: skip


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in [k for k in os.environ if k.startswith("SEED_")]:
        monkeypatch.delenv(k)
    saved = dict(os.environ)
    yield tmp_path
    for k in set(os.environ) - set(saved):
        del os.environ[k]


# ---------------------------------------------------------------- throwaway preregistration repo


def git(repo, *args):
    subprocess.run(["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
                   cwd=repo, check=True, capture_output=True)  # fmt: skip


def head(repo):
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True,
                          check=True).stdout.strip()  # fmt: skip


SETTINGS = {"equal_budget": {"tolerance": 0.05}, "seed": 0}
PROTOCOL = "docs/EVALUATION_PROTOCOL.md"


def build_repo(root, protocol_path=PROTOCOL, files=None):
    """Placeholder materials (not benchmark items) committed, then a manifest committed."""
    r = root / "repo"
    for rel, text in {"bench/items.jsonl": "placeholder-not-a-benchmark\n",
                      "bench/rubric.md": "placeholder rubric\n", PROTOCOL: "placeholder protocol\n",
                      "bench/notes.md": "some other committed file\n",
                      "seed_chain/x.py": "x = 1\n", "prompts/runtime/p.toml": "name = 'p'\n",
                      ".gitignore": "__pycache__/\n", **(files or {})}.items():  # fmt: skip
        (r / rel).parent.mkdir(parents=True, exist_ok=True)
        (r / rel).write_text(text)
    git(r, "init", "-q")
    git(r, "config", "core.autocrlf", "false")
    git(r, "add", ".")
    git(r, "commit", "-qm", "materials")
    sha = lambda p: prereg._blob_sha(r, "HEAD", p)  # noqa: E731
    m = {
        "schema_version": "preregistration-v1", "benchmark_version": "v1",
        "preregistered_at_utc": "2026-11-28T00:00:00Z", "materials_commit": head(r),
        "files": {"benchmark": {"path": "bench/items.jsonl", "sha256": sha("bench/items.jsonl")},
                  "scoring_rubric": {"path": "bench/rubric.md", "sha256": sha("bench/rubric.md")},
                  "evaluation_protocol": {"path": protocol_path,
                                          "sha256": sha(protocol_path) or "0" * 64}},
        "arm_definitions": {"baseline": "A"}, "primary_metrics": ["x"],
        "pairwise_judging_protocol": "double order", "exclusion_and_failure_rules": ["x"],
        "model_provider_config": {"model": "m"}, "token_budget_tolerance": 0.05,
        "statistical_analysis": "descriptive", "run_settings": SETTINGS,
    }  # fmt: skip
    (r / "bench" / "manifest.json").write_text(json.dumps(m))
    git(r, "add", "bench/manifest.json")
    git(r, "commit", "-qm", "manifest")
    return r


def verify(r):
    return prereg.verify(
        r / "bench" / "manifest.json", Path("bench/items.jsonl"), "v1", SETTINGS, r
    )


@pytest.fixture
def repo(tmp_path):
    return build_repo(tmp_path)


# ---------------------------------------------------------------- I-1: canonical protocol


def test_canonical_protocol_passes_and_is_recorded(repo):
    rec = verify(repo)
    p = rec["protocol"]
    assert p["path"] == "docs/EVALUATION_PROTOCOL.md" == prereg.CANONICAL_PROTOCOL
    assert p["preregistered_sha256"] == p["current_sha256"] and p["status"] == "verified"
    assert rec["gate_version"] == prereg.GATE_VERSION


@pytest.mark.parametrize("alt", ["bench/notes.md", "docs/evaluation_protocol.md",
                                 "./docs/EVALUATION_PROTOCOL.md", "docs/../docs/EVALUATION_PROTOCOL.md",
                                 "docs\\EVALUATION_PROTOCOL.md", "/docs/EVALUATION_PROTOCOL.md"])  # fmt: skip
def test_any_other_protocol_path_is_refused(tmp_path, alt):
    r = build_repo(tmp_path, protocol_path=alt)
    with pytest.raises(SystemExit, match="evaluation_protocol must be exactly"):
        verify(r)


def test_protocol_edited_after_preregistration_is_refused(repo):
    (repo / PROTOCOL).write_text("edited protocol\n")
    git(repo, "commit", "-qam", "edit protocol")
    with pytest.raises(SystemExit, match="evaluation_protocol.*changed after preregistration"):
        verify(repo)


def test_uncommitted_protocol_edit_is_refused(repo):
    (repo / PROTOCOL).write_text("edited protocol\n")
    with pytest.raises(SystemExit, match="uncommitted changes"):
        verify(repo)


def test_missing_protocol_is_refused(repo):
    git(repo, "rm", "-q", PROTOCOL)
    git(repo, "commit", "-qm", "remove protocol")
    with pytest.raises(SystemExit, match="EVALUATION_PROTOCOL.md does not exist"):
        verify(repo)


def test_a_symlinked_protocol_cannot_stand_in_for_the_file(tmp_path):
    probe = tmp_path / "probe"
    try:
        os.symlink("x", probe)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are not available on this platform/account")
    r = tmp_path / "s"
    build_repo(r)  # creates r/repo
    repo = r / "repo"
    (repo / PROTOCOL).unlink()
    os.symlink("../bench/notes.md", repo / PROTOCOL)
    git(repo, "config", "core.symlinks", "true")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "protocol becomes a link")
    with pytest.raises(SystemExit, match="symbolic link|changed after preregistration"):
        verify(repo)


# ---------------------------------------------------------------- I-2: result-affecting files


def test_modified_tracked_source_is_refused(repo):
    (repo / "seed_chain" / "x.py").write_text("x = 2\n")
    with pytest.raises(SystemExit, match=r"result-affecting files.*M seed_chain/x\.py"):
        verify(repo)


@pytest.mark.parametrize("rel", ["seed_chain/evil.py", "seed_chain/evaluation/overrides.toml",
                                 "prompts/runtime/extra.toml", "prompts/shared/new.md",
                                 "pyproject.toml", "requirements.lock"])  # fmt: skip
def test_untracked_result_affecting_files_are_refused(repo, rel):
    (repo / rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / rel).write_text("anything\n")
    with pytest.raises(
        SystemExit, match=r"untracked result-affecting files.*\?\? " + rel.replace(".", r"\.")
    ):
        verify(repo)
    assert (repo / rel).read_text() == "anything\n"  # read-only check: nothing removed


def test_staged_but_uncommitted_change_is_refused(repo):
    (repo / "seed_chain" / "x.py").write_text("x = 3\n")
    git(repo, "add", "seed_chain/x.py")
    with pytest.raises(SystemExit, match=r"result-affecting files.*M seed_chain/x\.py"):
        verify(repo)


def test_dirty_or_staged_materials_are_refused(repo):
    (repo / "bench" / "rubric.md").write_text("changed\n")
    git(repo, "add", "bench/rubric.md")
    with pytest.raises(SystemExit, match="rubric.md has uncommitted changes"):
        verify(repo)


def test_unrelated_local_files_and_ignored_caches_are_left_alone(repo):
    local = {".claude/settings.json": '{"k": 1}\n', ".codex/config.toml": "a = 1\n",
             "seed_chain/__pycache__/x.cpython-312.pyc": "bytecode"}  # fmt: skip
    for rel, text in local.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    before = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=repo,
                            capture_output=True, text=True).stdout  # fmt: skip
    assert verify(repo)["protocol"]["status"] == "verified"
    for rel, text in local.items():
        assert (repo / rel).read_text() == text  # untouched, not deleted
    after = subprocess.run(["git", "status", "--porcelain", "--untracked-files=all"], cwd=repo,
                           capture_output=True, text=True).stdout  # fmt: skip
    assert before == after and ".claude/" in after  # nothing staged or cleaned


def test_dirty_paths_lists_every_file_individually(repo):
    for rel in ("seed_chain/a.py", "seed_chain/b.py", "prompts/c.md"):
        (repo / rel).write_text("x\n")
    assert sorted(prereg.dirty_paths(repo)) == ["? prompts/c.md".replace("?", "??"),
                                                 "?? seed_chain/a.py", "?? seed_chain/b.py"]  # fmt: skip


# ---------------------------------------------------------------- I-3: quantization identity


def test_requested_and_returned_quantization_are_never_confused():
    r = {
        "response_model": "qwen/qwen3-14b-04-28",
        "response_provider": "DeepInfra",
        "total_tokens": 9,
    }
    i = identity.call_identity(PINNED, r)
    assert i["requested_quantization"] == ["fp8"]
    assert i["returned_quantization"] is None  # DeepInfra serving it is not evidence of fp8
    assert i["quantization_verification_status"] == "unknown"
    assert i["provider_verification_status"] == "verified"
    for k in ("requested_provider", "returned_provider", "requested_model", "returned_model",
              "model_verification_status"):  # fmt: skip
        assert k in i
    arm = identity.arm_identity([{**r, "outcome": "ok", "identity": i}])
    assert arm["status"] == "verified"  # quantization is never required, never claimed
    assert arm["quantization"] == {"unknown": 1} and arm["returned_quantization"] is None
    assert arm["requested_quantization"] == ["fp8"]


def test_experiment_quantization_is_reported_unverified():
    i = identity.call_identity(PINNED, {"response_model": "qwen/qwen3-14b", "response_provider":
                                        "DeepInfra", "total_tokens": 9})  # fmt: skip
    a = {"identity": identity.arm_identity([{"outcome": "ok", "identity": i}])}
    rows = [{"id": "i1", "arms": {"baseline": a}, "comparisons": []}]
    rep = harness.identity_report(rows, ["baseline"], ["i1"], None, "primary", {}, {})
    q = rep["quantization"]
    assert rep["provider_pinning_verified"] is True
    assert q["verified"] is False and q["returned"] is None and q["requested"] == ["fp8"]
    assert q["status_counts"] == {"unknown": 1} and "does not show" in q["note"]
    assert "quantization" in rep["note"] and "unverified" not in rep["note"]


# ---------------------------------------------------------------- I-4: pairwise views


def _prompts(n=3):
    lines = (ROOT / "benchmarks" / "prompts.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(x)["prompt"][:24] for x in lines[:n]]


def _when(idx, exc=None):
    key = _prompts()[idx]

    def h(v):
        if key in json.dumps(v, ensure_ascii=False) or key in str(v):
            raise exc or BudgetExceeded("request-attempt budget of 120 exhausted")
        return h.inner(v)

    return h


def failure_pattern(monkeypatch):
    """A fails item 1, C fails item 2, B falls back on item 3 (a budget stop raised after the
    request was sent, so B's usage is unknown and C is correctly not run on item 3)."""
    from seed_chain.provider import ProviderError

    base, c, team = (_when(0, ProviderError("HTTP 503")), _when(1, ProviderError("HTTP 503")),
                     _when(2))  # fmt: skip
    base.inner = c.inner = MockProvider().handlers["generalist_answer"]
    team.inner = MockProvider().handlers["specialist_worker"]
    return per_arm_providers(monkeypatch, baseline={"generalist_answer": base},
                             equal_budget={"generalist_answer": c},
                             team={"specialist_worker": team})  # fmt: skip


def test_different_failures_never_produce_ambiguous_denominators(env, monkeypatch, capsys):
    failure_pattern(monkeypatch)
    _, rep = run_eval(env / "r", limit="3")
    outcomes = [p["arms"] for p in rep["accounting"]["items"]]
    assert [o["baseline"] for o in outcomes] == ["failed", "completed", "completed"]
    assert [o["equal_budget"] for o in outcomes] == ["completed", "failed", "failed"]
    assert (
        rep["unknown_usage"]["token_budget_matched_baseline"]["not_run_because_team_usage_unknown"]
        == 1
    )
    # Phase A: item 3's budget stop leaves no verified answer: a failed arm, not a fallback
    assert [o["team"] for o in outcomes] == ["completed", "completed", "failed"]
    allp = rep["pairwise_all_items"]
    assert allp["scope"] == "all_items" and allp["preregistered_items"] == 3
    for p in allp["pairs"].values():  # one denominator for every pair: all items
        assert p["denominator_items"] == 3 and p["scope"] == "all_items"
        assert p["judged"] + p["not_judged"] == 3 and p["coverage"] == "3 of 3 preregistered items"
    co = rep["pairwise_completed_only"]
    assert co["scope"] == "completed_only" and "CONDITIONAL" in co["note"]
    assert {k: p["denominator_items"] for k, p in co["pairs"].items()} == {
        "baseline_vs_team": 1,
        "baseline_vs_equal_budget": 0,
        "team_vs_equal_budget": 1,
    }
    for p in co["pairs"].values():  # pair-specific denominators, always shown
        assert p["coverage"] == f"{p['denominator_items']} of 3 preregistered items"
        assert p["not_judged"] == 0
    assert rep["pairwise_common_items"]["items"] == 0 and rep["pairwise_common_items"]["ids"] == []
    legacy = rep["summary"]["team"]["pairwise"]["baseline"]
    assert legacy["scope"] == "finished_items_legacy" and "LEGACY" in legacy["scope_note"]
    assert legacy["denominator_items"] == 3 and legacy["preregistered_items"] == 3
    out = capsys.readouterr().out
    assert out.index("PAIRWISE, ALL 3 PREREGISTERED ITEMS") < out.index(
        "completed-only (conditional)"
    )
    assert "vsA all-items" in out and "of 3" in out
    assert "over 1 of 3 preregistered items" in out


def test_items_not_reached_shrink_completed_only_but_not_all_items():
    arm = {"outcome": "completed", "judge_text": "Answer: x"}
    done = {"id": "i1", "arms": {"baseline": arm, "team": arm},
            "comparisons": [{"pair": ["baseline", "team"], "outcome": "stable_tie", "winner_arm": "tie",
                             "judgments": [{"status": "completed"}] * 2}]}  # fmt: skip
    pw = harness.pairwise_report([done], ["baseline", "team"], ["i1", "i2", "i3", "i4"])
    assert pw["all_items"]["pairs"]["baseline_vs_team"]["denominator_items"] == 4
    assert pw["completed_only"]["pairs"]["baseline_vs_team"]["denominator_items"] == 1


# ---------------------------------------------------------------- I-5: Markdown


def fa(*sentences, caveats=()):
    return {"answer": [{"sentence": s, "claims": ["C1"]} for s in sentences],
            "assumptions_section": [{"sentence": s, "claims": ["C2"]} for s in caveats]}  # fmt: skip


def body(*sentences):
    out = answer_format.from_final_answer(fa(*sentences))
    return out.split("Answer:\n", 1)[1].split("\n\nAssumptions and caveats:", 1)[0]


@pytest.mark.parametrize(("parts", "expected"), [
    (["**Steps**", "First do X."], "**Steps**\n\nFirst do X."),  # bold-only label
    (["**Steps:**", "- a", "- b"], "**Steps:**\n\n- a\n- b"),
    (["**Note:** the rate is fixed.", "It resets yearly."],
     "**Note:** the rate is fixed. It resets yearly."),  # bold intro stays in its paragraph
    (["**Always** check the label.", "Then dose."], "**Always** check the label. Then dose."),
    (["- Item", "  - nested one", "  - nested two", "- Next"],
     "- Item\n  - nested one\n  - nested two\n- Next"),
    (["| a | b |\n|---|---|\n| 1 | 2 |", "- after the table", "Closing line."],
     "| a | b |\n|---|---|\n| 1 | 2 |\n- after the table\n\nClosing line."),
    (["Para one.", "\nPara two.", "\nPara three."], "Para one.\n\nPara two.\n\nPara three."),
    (["## A", "Text.", "## B", "### B1", "More."], "## A\n\nText.\n\n## B\n\n### B1\n\nMore."),
])  # fmt: skip
def test_markdown_structure_is_preserved(parts, expected):
    assert body(*parts) == expected


def test_bold_caveats_keep_their_markers_in_every_arm():
    team = answer_format.from_final_answer(fa("X.", caveats=["**Dosage:** varies by weight."]))
    base, _ = answer_format.normalise("Answer:\nX.\n\nAssumptions and caveats:\n"
                                      "- **Dosage:** varies by weight.")  # fmt: skip
    assert team == base and team.endswith("- **Dosage:** varies by weight.")
    nested, _ = answer_format.normalise("Answer:\nX.\n\nAssumptions and caveats:\n- Main caveat\n"
                                        "  - its detail\n* starred item")  # fmt: skip
    assert nested.endswith("- Main caveat\n  - its detail\n- starred item")


def test_unsupported_claim_input_keeps_bold_and_inline_formatting():
    text = ("Answer:\n**Bold** start of a sentence. Then `code` and *emphasis*.\n- **Item** one\n"
            "1. **First** step.\n\nAssumptions and caveats:\n- **Caveat:** none known.")  # fmt: skip
    assert answer_format.sentences(text) == [
        "**Bold** start of a sentence.", "Then `code` and *emphasis*.", "**Item** one",
        "**First** step.", "**Caveat:** none known."]  # fmt: skip


def test_original_and_judge_visible_text_stay_separate(env):
    _, rep = run_eval(env / "r")
    for a in rep["rows"][0]["arms"].values():
        assert (
            a["answer"] and a["judge_text"].startswith("Answer:") and a["answer"] != a["judge_text"]
        )


# ---------------------------------------------------------------- I-6: unknown usage


def test_unknown_usage_report_counts_items_retries_and_arm_c_reasons():
    calls = [
        {"total_tokens": None, "request_attempts": 3},
        {"total_tokens": 10, "request_attempts": 1},
    ]
    rows = [{"id": "i1", "arms": {
        "team": {"call_log": calls},
        "equal_budget": {"call_log": [], "budget": {"budget_matched": False, "stop_reason": "usage_unknown",
                                                    "unmatched_reason": "usage unknown for at least one call"}},
    }, "comparisons": []}, {"id": "i2", "arms": {
        "team": {"call_log": [{"total_tokens": None, "request_attempts": 1}]},
        "equal_budget": {"error": "ProviderError: token-budget-matched arm not run: the team's token usage is unknown",
                         "budget": {"budget_matched": False, "unmatched_reason": "arm failed"}},
    }, "comparisons": []}, {"id": "i3", "arms": {
        "team": {"call_log": []},
        "equal_budget": {"budget": {"budget_matched": False, "unmatched_reason": "over budget"}},
    }, "comparisons": []}]  # fmt: skip
    rep = harness.unknown_usage_report(rows, ["team", "equal_budget"], ["i1", "i2", "i3"], None)
    t = rep["arms"]["team"]
    assert (t["items_with_unknown_usage"], t["calls_with_unknown_usage"]) == (2, 2)
    assert t["retries_in_those_calls"] == 2 and t["request_attempts_in_those_calls"] == 4
    c = rep["token_budget_matched_baseline"]
    assert c["stopped_because_usage_unknown"] == 1 and c["unmatched_because_usage_unknown"] == 1
    assert c["not_run_because_team_usage_unknown"] == 1
    assert c["unmatched_for_other_reasons"] == {"over budget": 1}  # kept distinct
    assert "live validation" in rep["note"]


def test_team_with_unknown_usage_shows_up_in_the_report(env, monkeypatch):
    class NoUsage(MockProvider):
        async def complete(self, req):
            c = await super().complete(req)
            c.usage_reported = req.name != "lead_planner"
            return c

    providers = iter([MockProvider(), NoUsage(), MockProvider(), MockProvider()])
    monkeypatch.setattr(harness, "make_provider", lambda cfg, r=2: next(providers))
    _, rep = run_eval(env / "r")
    uu = rep["unknown_usage"]
    assert uu["arms"]["team"]["items_with_unknown_usage"] == 1
    assert uu["token_budget_matched_baseline"]["not_run_because_team_usage_unknown"] == 1
    assert rep["disclosure"]["generation_tokens"]["complete"] is False  # never treated as zero


# ---------------------------------------------------------------- I-7: discarded work, exactly once


def test_normal_run_totals_match_the_rows(env):
    _, rep = run_eval(env / "r", limit="2")
    ra = rep["disclosure"]["request_attempts"]
    rows_total = sum(
        a["provider_request_attempts"] for r in rep["rows"] for a in r["arms"].values()
    )
    assert ra["generation"] == ra["generation_finished_items"] == rows_total
    assert ra["generation_discarded"] == ra["generation_in_progress"] == 0
    assert ra["judge_discarded"] == ra["judge_in_progress"] == 0
    assert "resume_carryover" not in rep["metadata"]


def _interrupt(rep, item_id, arm_name, src, attempts, running_calls=(), cost=0.001):
    """Make a finished result look like a checkpoint stopped on `item_id`: rows after the first
    removed, one failed arm, and calls of an arm that was running."""
    rep["rows"] = rep["rows"][:1]
    # a failed arm is never judged, and its calls are not the copied arm's calls
    src = {k: v for k, v in src.items() if k not in ("judge_usage", "unsupported", "call_log")}
    failed = {**src, "arm": arm_name, "error": "ProviderError: HTTP 503",
              "provider_request_attempts": attempts, "logical_calls": attempts,
              "total_tokens": 100 * attempts, "calls_without_usage": 0,
              "reported_cost_known_usd": cost, "reported_cost_complete": True}  # fmt: skip
    rep["metadata"]["progress"]["current_item"] = {"id": item_id, "arms": {arm_name: failed}}
    rep["metadata"]["progress"]["running_arm"] = (
        {"item": item_id, "arm": "team", "calls": list(running_calls)} if running_calls else None
    )
    rep["metadata"]["status"] = "interrupted"
    return rep


def _dispatched_ids(*reports_and_dirs):
    """Attempt ids that reached dispatch_started, read straight from the raw ledger files (each
    file's own events, not its imports): an independent count of what was actually sent."""
    ids = set()
    for rep, d in reports_and_dirs:
        f = d / rep["metadata"]["attempt_ledger"]["file"]
        for line in f.read_text(encoding="utf-8").splitlines():
            ev = json.loads(line)
            if ev.get("event") == "dispatch_started":
                ids.add(ev["attempt_id"])
    return ids


def _judge_ids(*reports_and_dirs):
    ids = set()
    for rep, d in reports_and_dirs:
        f = d / rep["metadata"]["attempt_ledger"]["file"]
        for line in f.read_text(encoding="utf-8").splitlines():
            ev = json.loads(line)
            if ev.get("event") == "reserved" and ev.get("kind") == "judge":
                ids.add(ev["attempt_id"])
    return ids


def _resume(env, src, out):
    assert harness.main(["--provider", "mock", "--limit", "2", "--out", str(env / out),
                         "--resume", str(src)]) == 0  # fmt: skip
    (f,) = (env / out).glob("*.json")
    return f, json.loads(f.read_text(encoding="utf-8"))


KNOWN = {"agent": "lead_planner", "request_attempts": 2, "total_tokens": 50, "cost_reported": 0.002}
UNKNOWN = {
    "agent": "lead_planner",
    "request_attempts": 3,
    "total_tokens": None,
    "cost_reported": None,
}
JUDGE = {"agent": "unsupported_claim_judge", "request_attempts": 1, "total_tokens": 5,
         "cost_reported": 0.0001}  # fmt: skip


def test_discarded_work_with_known_usage_is_counted(env):
    f, rep = run_eval(env / "a", limit="2")
    second = rep["metadata"]["items"][1]
    rows_before = rep["rows"][0]
    f.write_text(json.dumps(_interrupt(rep, second, "baseline", rows_before["arms"]["baseline"], 7,
                                       [KNOWN, JUDGE])), encoding="utf-8")  # fmt: skip
    _, new = _resume(env, f, "b")
    co = new["metadata"]["resume_carryover"]
    assert co["totals"]["generation"]["provider_request_attempts"] == 7 + 2
    assert co["totals"]["judge"]["provider_request_attempts"] == 1  # judge kept apart
    assert co["discarded_provider_request_attempts"] == 9 and co["discarded_arms"] == [
        "baseline",
        "team",
    ]
    ra = new["disclosure"]["request_attempts"]
    finished = sum(a["provider_request_attempts"] for r in new["rows"] for a in r["arms"].values())
    assert ra["generation_discarded"] == 9 and ra["generation_from_call_records"] == finished + 9
    # exact: every attempt actually sent (both ledgers, by id: the deleted row's attempts are
    # still there) plus the 9 attempts this test fabricated without ids, each counted once
    sent = {a for a in _dispatched_ids((rep, f.parent), (new, env / "b"))
            if a not in _judge_ids((rep, f.parent), (new, env / "b"))}  # fmt: skip
    assert ra["generation"] == len(sent) + 9
    assert ra["judge_discarded"] == 1
    assert new["disclosure"]["generation_tokens"]["complete"] is True


def test_discarded_work_with_unknown_usage_keeps_totals_unknown(env):
    f, rep = run_eval(env / "a", limit="2")
    f.write_text(json.dumps(_interrupt(rep, rep["metadata"]["items"][1], "baseline",
                                       rep["rows"][0]["arms"]["baseline"], 4, [UNKNOWN])),
                 encoding="utf-8")  # fmt: skip
    _, new = _resume(env, f, "b")
    d = new["disclosure"]
    assert d["request_attempts"]["generation_discarded"] == 4 + 3  # attempts counted, not free
    assert (
        d["generation_tokens"]["complete"] is False
        and d["generation_tokens"]["calls_without_usage"] >= 1
    )
    assert (
        d["reported_cost"]["arms"]["complete"] is False
        and d["reported_cost"]["arms"]["usd"] is None
    )


def test_multiple_resumes_count_each_discarded_attempt_exactly_once(env):
    f0, rep = run_eval(env / "a", limit="2")
    second = rep["metadata"]["items"][1]
    f0.write_text(json.dumps(_interrupt(rep, second, "baseline", rep["rows"][0]["arms"]["baseline"],
                                        7, [KNOWN])), encoding="utf-8")  # fmt: skip
    f1, r1 = _resume(env, f0, "b")  # discards 7 + 2
    f1.write_text(json.dumps(_interrupt(r1, second, "team", r1["rows"][0]["arms"]["team"], 5)),
                  encoding="utf-8")  # fmt: skip
    _, r2 = _resume(env, f1, "c")  # discards 5, inherits 9
    _, r2b = _resume(env, f1, "d")  # the same checkpoint restored again
    for r in (r2, r2b):
        co = r["metadata"]["resume_carryover"]
        keys = [(e["source"], e["item"], e["arm"], e["kind"]) for e in co["discarded"]]
        assert len(keys) == len(set(keys)) == 3  # baseline + running team (run 0), team (run 1)
        assert co["totals"]["generation"]["provider_request_attempts"] == 7 + 2 + 5
        assert r["disclosure"]["request_attempts"]["generation_discarded"] == 14
    assert r2["disclosure"]["request_attempts"] == r2b["disclosure"]["request_attempts"]


def test_reused_arms_are_counted_in_rows_not_as_discarded(env):
    f, rep = run_eval(env / "a", limit="2")
    second = rep["metadata"]["items"][1]
    full = json.loads(json.dumps(rep))
    rep["rows"] = rep["rows"][:1]
    ok_arm = full["rows"][1]["arms"]["baseline"]  # finished, no error: reused on resume
    rep["metadata"]["progress"]["current_item"] = {"id": second, "arms": {"baseline": ok_arm}}
    rep["metadata"]["progress"]["running_arm"] = None
    f.write_text(json.dumps(rep), encoding="utf-8")
    _, new = _resume(env, f, "b")
    co = new["metadata"]["resume_carryover"]
    assert co["discarded"] == [] and co["totals"]["generation"]["provider_request_attempts"] == 0
    assert (
        new["rows"][1]["arms"]["baseline"]["provider_request_attempts"]
        == ok_arm["provider_request_attempts"]
    )
    ra = new["disclosure"]["request_attempts"]
    rows_total = sum(
        a["provider_request_attempts"] for r in new["rows"] for a in r["arms"].values()
    )
    assert ra["generation_from_call_records"] == rows_total
    # the ledger also remembers the attempts of the rows this test deleted from the checkpoint
    sent = {a for a in _dispatched_ids((rep, f.parent), (new, env / "b"))
            if a not in _judge_ids((rep, f.parent), (new, env / "b"))}  # fmt: skip
    assert ra["generation"] == len(sent)  # exact, by attempt id; nothing fabricated here


def test_carryover_deduplicates_an_inherited_entry():
    entry = {"source": "run0", "item": "i2", "arm": "baseline", "kind": "generation", "state": "finished_arm",
             "logical_calls": 1, "provider_request_attempts": 4, "total_tokens_known": 10,
             "calls_without_usage": 0, "reported_cost_known_usd": None, "reported_cost_complete": False}  # fmt: skip
    pm = {"evaluation_id": "20261128T000000Z", "run_uid": "run0",
          "resume_carryover": {"discarded": [entry]},
          "progress": {"current_item": {"id": "i2", "arms": {"baseline": {
              "arm": "baseline", "error": "x", "provider_request_attempts": 4, "logical_calls": 1,
              "total_tokens": 10}}}, "running_arm": None}}  # fmt: skip
    co = harness.carryover(Path("p"), pm, pm["progress"]["current_item"])
    assert (
        len(co["discarded"]) == 1 and co["totals"]["generation"]["provider_request_attempts"] == 4
    )
    # same timestamp-named file, different run: a separate attempt, never merged away
    co2 = harness.carryover(Path("p"), {**pm, "run_uid": "run1"}, pm["progress"]["current_item"])
    assert co2["totals"]["generation"]["provider_request_attempts"] == 8


def test_in_progress_work_of_an_interrupted_run_is_in_its_own_totals():
    prog = {"current_item": {"id": "i2", "arms": {"baseline": {
        "arm": "baseline", "error": None, "provider_request_attempts": 1, "logical_calls": 1,
        "total_tokens": 9, "calls_without_usage": 0}}, "comparisons": []},
        "running_arm": {"item": "i2", "arm": "team", "calls": [KNOWN, UNKNOWN, JUDGE]}}  # fmt: skip
    d = harness.disclosure([], ["baseline", "team"], None, prog)
    ra = d["request_attempts"]
    assert ra["generation_in_progress"] == 1 + 2 + 3 and ra["judge_in_progress"] == 1
    assert ra["generation"] == 6 and d["generation_tokens"]["complete"] is False
