"""Incremental checkpointing of evaluation results (mock provider only, no real calls)."""

import asyncio
import copy
import json
import os

import pytest

from seed_chain.evaluation import harness
from seed_chain.mock import MockProvider

REAL_RUN_ARM = harness.run_arm


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # isolate from any project .env
    for k in list(os.environ):
        if k.startswith("SEED_"):
            monkeypatch.delenv(k)
    return tmp_path / "results"


def _main(out, *extra):
    return harness.main(["--provider", "mock", "--limit", "2", "--out", str(out), *extra])


def _load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _only(out):
    files = sorted(out.glob("*.json"))
    assert len(files) == 1
    return files[0]


def _spy_arms(monkeypatch, stop=None, exc=asyncio.CancelledError):
    """Record (item_index, arm) for every arm actually run; raise `exc` at `stop`."""
    real, calls, seen = REAL_RUN_ARM, [], []

    async def spy(arm, judge, item, search, **kw):
        if item["id"] not in seen:
            seen.append(item["id"])
        key = (seen.index(item["id"]), arm.name)
        if key == stop:
            raise exc("stopped by test")
        calls.append(key)
        return await real(arm, judge, item, search, **kw)

    monkeypatch.setattr(harness, "run_arm", spy)
    return calls


def test_saves_at_start_after_each_arm_and_each_case(env, monkeypatch):
    snaps, real = [], harness.write_atomic

    def record(path, data):
        m = data["metadata"]
        snap = (m["progress"]["last_stage"], m["status"], len(data["rows"]))
        if not snaps or snaps[-1] != snap:  # per-call progress saves keep the last stage
            snaps.append(snap)
        real(path, data)

    monkeypatch.setattr(harness, "write_atomic", record)
    assert _main(env) == 0
    rep = _load(_only(env))
    a, b = rep["metadata"]["items"]
    assert snaps == [
        ("started", "running", 0),
        (f"{a}:baseline", "running", 0),
        (f"{a}:team", "running", 0),
        (f"{a}:equal_budget", "running", 0),  # MP9: arm C runs after the team (its budget)
        (f"{a}:done", "running", 1),
        (f"{b}:baseline", "running", 1),
        (f"{b}:team", "running", 1),
        (f"{b}:equal_budget", "running", 1),
        (f"{b}:done", "running", 2),
        ("finished", "completed", 2),
    ]
    assert not list(env.glob("*.tmp"))


def test_final_result_is_compatible(env, capsys):
    assert _main(env) == 0
    rep = _load(_only(env))
    assert set(rep) == {
        "metadata",
        "rows",
        "summary",
        "disclosure",
        "accounting",
        "pairwise_all_items",
        "pairwise_common_items",
        "pairwise_completed_only",
        "unknown_usage",
        "attempt_ledger",
        "identity",
    }
    md = rep["metadata"]
    assert md["status"] == "completed" and md["finished_at"] and md["evaluation_id"]
    assert md["progress"]["current_item"] is None and md["progress"]["completed_items"] == 2
    for row in rep["rows"]:
        assert row["completed_at"]
        for arm in row["arms"].values():
            assert arm["error"] is None and arm["completed_at"]
            assert {"answer", "latency_s", "total_tokens", "estimated_cost_usd"} <= set(arm)
    assert rep["summary"]["team"]["items_ok"] == 2
    assert "results:" in capsys.readouterr().out


def test_interrupt_between_baseline_and_team_keeps_baseline(env, monkeypatch):
    _spy_arms(monkeypatch, stop=(0, "team"))
    with pytest.raises(asyncio.CancelledError):
        _main(env)
    rep = _load(_only(env))
    md = rep["metadata"]
    assert md["status"] == "interrupted" and "stopped by test" in md["progress"]["error"]
    assert md["finished_at"] and rep["rows"] == []
    cur = md["progress"]["current_item"]
    assert list(cur["arms"]) == ["baseline"] and cur["arms"]["baseline"]["answer"]


def test_failure_between_cases_keeps_completed_case(env, monkeypatch):
    _spy_arms(monkeypatch, stop=(1, "baseline"), exc=RuntimeError)
    with pytest.raises(RuntimeError):
        _main(env)
    rep = _load(_only(env))
    assert rep["metadata"]["status"] == "failed"
    assert len(rep["rows"]) == 1 and rep["summary"]["baseline"]["items_ok"] == 1
    assert rep["metadata"]["progress"]["current_item"]["arms"] == {}


def test_malformed_model_responses_are_recorded_not_fatal(env, monkeypatch):
    bad = {"pairwise_judge": lambda v: "not json {", "claim_extractor": lambda v: "garbage"}
    monkeypatch.setattr(harness, "make_provider", lambda cfg, r=2: MockProvider(bad))
    assert _main(env) == 0
    rep = _load(_only(env))
    assert rep["metadata"]["status"] == "completed" and len(rep["rows"]) == 2
    judgments = [j for row in rep["rows"] for c in row["comparisons"] for j in c["judgments"]]
    assert judgments and all(j.get("error") for j in judgments)  # recorded, never a verdict


def test_intermediate_write_failure_warns_and_continues(env, monkeypatch, capsys):
    real, n = os.replace, {"calls": 0}

    def flaky(src, dst):
        n["calls"] += 1
        if n["calls"] == 2:
            raise OSError("disk full")
        real(src, dst)

    monkeypatch.setattr(harness.os, "replace", flaky)
    assert _main(env) == 0
    assert "checkpoint write failed" in capsys.readouterr().err
    assert _load(_only(env))["metadata"]["status"] == "completed"
    assert not list(env.glob("*.tmp"))


def test_final_write_failure_raises_and_keeps_last_checkpoint(env, monkeypatch):
    real = harness.write_atomic

    def fail_final(path, data):
        if data["metadata"]["status"] == "completed":
            raise OSError("disk full")
        real(path, data)

    monkeypatch.setattr(harness, "write_atomic", fail_final)
    with pytest.raises(OSError):
        _main(env)
    rep = _load(_only(env))  # previous checkpoint still valid JSON, never marked completed
    assert rep["metadata"]["status"] == "running" and len(rep["rows"]) == 2


def test_reserve_path_never_overwrites(tmp_path):
    first = harness.reserve_path(tmp_path, "T")
    first.write_text("keep", encoding="utf-8")
    second = harness.reserve_path(tmp_path, "T")
    assert second != first and first.read_text(encoding="utf-8") == "keep"


def test_resume_reuses_finished_work_without_new_calls(env, monkeypatch):
    fresh_out = env.parent / "fresh"
    assert _main(fresh_out, "--seed", "3") == 0
    fresh = _load(_only(fresh_out))

    _spy_arms(monkeypatch, stop=(1, "team"))
    with pytest.raises(asyncio.CancelledError):
        _main(env, "--seed", "3")
    old_path = _only(env)
    old_text = old_path.read_text(encoding="utf-8")

    calls = _spy_arms(monkeypatch)
    assert _main(env, "--seed", "3", "--resume", str(old_path)) == 0
    assert calls == [(0, "team"), (0, "equal_budget")]  # only item 2's unfinished arms
    assert old_path.read_text(encoding="utf-8") == old_text  # earlier checkpoint untouched
    new_path = next(p for p in env.glob("*.json") if p != old_path)
    new, old = _load(new_path), json.loads(old_text)
    assert new["metadata"]["status"] == "completed"
    assert new["metadata"]["resumed_from"] == str(old_path)
    assert new["rows"][0] == old["rows"][0]
    assert (
        new["rows"][1]["arms"]["baseline"]
        == old["metadata"]["progress"]["current_item"]["arms"]["baseline"]
    )
    pos = [[c["first_positions"] for c in r["comparisons"]] for r in new["rows"]]
    assert pos == [[c["first_positions"] for c in r["comparisons"]] for r in fresh["rows"]]


def test_resume_refuses_mismatched_or_malformed_checkpoint(env, monkeypatch):
    assert _main(env, "--seed", "1") == 0
    good = _only(env)
    with pytest.raises(SystemExit, match="seed differs"):
        _main(env, "--seed", "2", "--resume", str(good))
    bad = env / "broken.json"
    bad.write_text('{"metadata": ', encoding="utf-8")
    with pytest.raises(SystemExit, match="cannot read checkpoint"):
        _main(env, "--resume", str(bad))
    snap = copy.deepcopy(_load(good))
    snap["rows"] = list(reversed(snap["rows"]))
    swapped = env / "swapped.json"
    swapped.write_text(json.dumps(snap), encoding="utf-8")
    with pytest.raises(SystemExit, match="not a prefix"):
        _main(env, "--seed", "1", "--resume", str(swapped))


def _no_latency(summary):
    """The summary without wall-clock fields, at any depth (MP9 adds operational latency)."""
    if isinstance(summary, dict):
        return {k: _no_latency(v) for k, v in summary.items() if "latency" not in k}
    return summary


def test_hard_kill_after_baseline_resumes_without_repeating_calls(env, monkeypatch):
    # A hard kill runs no handler: what survives is the last checkpoint, still "running".
    snaps, real = {}, harness.write_atomic

    def record(path, data):
        snaps[data["metadata"]["progress"]["last_stage"]] = json.loads(json.dumps(data))
        real(path, data)

    monkeypatch.setattr(harness, "write_atomic", record)
    assert _main(env, "--seed", "5") == 0
    full = _load(_only(env))
    on_disk = snaps[f"{full['metadata']['items'][0]}:baseline"]
    assert on_disk["metadata"]["status"] == "running" and on_disk["rows"] == []
    killed = env.parent / "killed.json"
    killed.write_text(json.dumps(on_disk), encoding="utf-8")

    monkeypatch.setattr(harness, "write_atomic", real)
    calls = _spy_arms(monkeypatch)
    out = env.parent / "resumed"
    assert _main(out, "--seed", "5", "--resume", str(killed)) == 0
    assert calls == [(0, "team"), (0, "equal_budget"), (1, "baseline"), (1, "team"),
                     (1, "equal_budget")]  # baseline of item 1 not rerun  # fmt: skip
    new = _load(_only(out))
    assert new["metadata"]["status"] == "completed"
    assert (
        new["rows"][0]["arms"]["baseline"]
        == on_disk["metadata"]["progress"]["current_item"]["arms"]["baseline"]
    )
    # Metrics after resuming equal an uninterrupted run (mock is deterministic; latency is not).
    assert _no_latency(new["summary"]) == _no_latency(full["summary"])
    no_wall_clock = lambda d: {  # noqa: E731
        k: {x: y for x, y in v.items() if "latency" not in x} if isinstance(v, dict) else v
        for k, v in d.items()
    }
    # the copied checkpoint has no ledger file next to it (a simulated kill): the resumed run
    # says so and does not call its ledger authoritative; every other figure is equal
    led = new["disclosure"]["request_attempts"].pop("ledger")
    full["disclosure"]["request_attempts"].pop("ledger")
    assert new["metadata"]["attempt_ledger"]["prior_missing"] is True and not led["authoritative"]
    assert no_wall_clock(new["disclosure"]) == no_wall_clock(full["disclosure"])
    pos = [[c["first_positions"] for c in r["comparisons"]] for r in new["rows"]]
    assert pos == [[c["first_positions"] for c in r["comparisons"]] for r in full["rows"]]


def test_kill_during_pairwise_reruns_only_the_judge(env, monkeypatch):
    real_pw = harness.pairwise

    async def boom(*a, **k):
        raise asyncio.CancelledError("stopped in judge")

    monkeypatch.setattr(harness, "pairwise", boom)
    with pytest.raises(asyncio.CancelledError):
        _main(env, "--limit", "1")
    old = _only(env)
    arms = list(_load(old)["metadata"]["progress"]["current_item"]["arms"])
    assert arms == ["baseline", "team", "equal_budget"]
    monkeypatch.setattr(harness, "pairwise", real_pw)
    calls = _spy_arms(monkeypatch)
    assert _main(env, "--limit", "1", "--resume", str(old)) == 0
    assert calls == []
    new = _load(next(p for p in env.glob("*.json") if p != old))
    assert new["metadata"]["status"] == "completed" and len(new["rows"][0]["comparisons"]) == 3


def test_resume_refuses_other_code_version_and_malformed_rows(env, monkeypatch):
    assert _main(env) == 0
    good = _only(env)
    monkeypatch.setattr(harness, "git_commit", lambda: "different")
    with pytest.raises(SystemExit, match="git_commit differs"):
        _main(env, "--resume", str(good))
    monkeypatch.undo()
    monkeypatch.chdir(env.parent)
    for k in list(os.environ):
        if k.startswith("SEED_"):
            monkeypatch.delenv(k)
    snap = _load(good)
    del snap["rows"][0]["arms"]["team"]
    broken = env / "missing-arm.json"
    broken.write_text(json.dumps(snap), encoding="utf-8")
    with pytest.raises(SystemExit, match="malformed"):
        _main(env, "--resume", str(broken))


def test_replace_retries_when_windows_holds_the_file(env, monkeypatch, capsys):
    real, n = os.replace, {"calls": 0}

    def locked_twice(src, dst):
        n["calls"] += 1
        if n["calls"] in (1, 2):
            raise PermissionError("in use by another process")
        real(src, dst)

    monkeypatch.setattr(harness.os, "replace", locked_twice)
    monkeypatch.setattr(harness.time, "sleep", lambda s: None)
    assert _main(env) == 0
    assert "checkpoint write failed" not in capsys.readouterr().err
    assert _load(_only(env))["metadata"]["status"] == "completed"
