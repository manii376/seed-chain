"""Evaluation observability and metric integrity (mock provider only, no real calls)."""

import asyncio
import json
import os

import httpx
import pytest
from conftest import make_settings

from seed_chain import mock
from seed_chain.config import ModelConfig
from seed_chain.contracts import Comparison
from seed_chain.evaluation import harness
from seed_chain.mock import MockProvider
from seed_chain.pipeline import STAGES, Pipeline
from seed_chain.provider import (
    BudgetExceeded,
    Completion,
    IncompleteOutput,
    LLMRequest,
    OpenAICompatibleProvider,
    ProviderError,
    Runner,
)

MOCK = ModelConfig(provider="mock", model="mock")
REQ = LLMRequest("comparer", "s", "u", 0, 5)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # isolate from any project .env
    for k in list(os.environ):
        if k.startswith("SEED_"):
            monkeypatch.delenv(k)
    return tmp_path / "results"


def _run(out, *extra, limit="2"):
    assert harness.main(["--provider", "mock", "--limit", limit, "--out", str(out), *extra]) == 0
    (f,) = out.glob("*.json")
    return json.loads(f.read_text(encoding="utf-8"))


def _providers(monkeypatch, **handlers_by_arm):
    """Mock handlers per arm. Arms are built in the order baseline, team, equal_budget, judge."""
    order = iter(["baseline", "team", "equal_budget", "judge"])
    monkeypatch.setattr(
        harness,
        "make_provider",
        lambda cfg, r=2: MockProvider(handlers_by_arm.get(next(order))),
    )


# ---------------------------------------------------------------- full trace


def test_team_trace_and_per_call_usage_are_saved(env):
    rep = _run(env, limit="1")
    row = rep["rows"][0]
    team, base = row["arms"]["team"], row["arms"]["baseline"]
    tr = team["trace"]
    for key in (
        "plan", "planner_output", "baseline_answer", "extractor_output", "specialist_runs",
        "claim_trail", "gaps", "open_gaps", "messages", "decisions", "conflicts",
        "consistency_runs", "writer_output", "final_answer", "final_text", "leak_check",
        "removed_sentences", "warnings", "stages",
    ):  # fmt: skip
        assert key in tr, key
    assert list(tr["stages"]) == list(STAGES)
    assert {s["status"] for s in tr["stages"].values()} <= {"completed", "skipped"}
    assert team["team"]["degraded_stages"] == []
    verify = [e for c in tr["claim_trail"] for e in c["events"] if "blind_answer" in e]
    assert verify and {"question", "blind_answer", "comparison", "numeric"} <= set(verify[0])
    assert any(e["stage"] == "decision" for c in tr["claim_trail"] for e in c["events"])
    assert {r["run"] for r in tr["specialist_runs"]} == {"initial", "rerun"}
    assert all("output" in r for r in tr["specialist_runs"])
    assert tr["leak_check"]["results"] and tr["writer_output"]["answer"]
    assert sum(team["team"]["claims"].values()) == len(tr["claim_trail"])

    assert len(team["call_log"]) == team["model_calls"]
    assert sum(a["calls"] for a in team["per_agent"].values()) == team["model_calls"]
    agent_tokens = sum(
        a["prompt_tokens"] + a["completion_tokens"] for a in team["per_agent"].values()
    )
    assert agent_tokens == team["total_tokens"]
    assert {
        "seq", "agent", "attempt", "model", "outcome", "error", "latency_s", "prompt_tokens",
        "completion_tokens", "total_tokens", "cached_tokens", "reasoning_tokens",
        "reasoning_chars", "output_chars", "finish_reason", "transport_attempts",
    } <= set(team["call_log"][0])  # fmt: skip
    assert team["tokens_complete"] is True and team["failed_model_calls"] == 0

    assert base["trace"]["stages"] == {"generalist_answer": {"status": "completed"}}
    assert [c["agent"] for c in base["call_log"]] == ["generalist_answer"]
    assert base["judge_usage"]["call_log"][0]["agent"] == "unsupported_claim_judge"
    c = row["comparisons"][0]
    assert c["pair"] == ["baseline", "team"] and c["outcome"] == "stable_tie"
    for j in c["judgments"]:  # both orders, each one judge call with its own usage
        assert j["status"] == "completed" and j["judge_usage"]["calls"] == j["attempts"] == 1
    assert "thinking" in rep["metadata"]["token_notes"]


# ---------------------------------------------------------------- stage status


def test_stage_status_distinguishes_skipped_failed_and_not_executed(solve):
    res, _ = solve(ablations=("no_specialists", "no_leak_check"))
    st = res["stages"]
    assert st["specialists"] == {"status": "skipped", "reason": "ablated: no_specialists"}
    assert st["communication"]["status"] == "skipped"
    assert st["leak_check"] == {"status": "skipped", "reason": "ablated: no_leak_check"}
    assert st["verification"]["status"] == "completed"

    # Phase A: 5 attempts leave none for work once the finalization reserve is held back
    res, _ = solve(max_calls=5)
    st = res["stages"]
    assert res["fallback"] is None and res["stopped"]["stage"] == "extract"
    assert st["plan"]["status"] == st["draft"]["status"] == "completed"
    assert st["extract"]["status"] == "failed" and "budget" in st["extract"]["error"]
    for name in STAGES[STAGES.index("specialists") : STAGES.index("write")]:
        assert st[name] == {"status": "not_executed"}, name
    for name in ("write", "number_check", "leak_check"):  # finalization ran: nothing to write
        assert st[name]["status"] == "skipped", name


def test_stages_that_finished_keep_their_status_when_a_later_round_stops(solve):
    _, p = solve()
    # the budget runs out in round 1's verification, after round 0's revision finished
    # (simulated: the revision guard would otherwise decline to start that revision)
    seen = {"revised": False}
    real_qw, real_rw = mock.question_writer, mock.revision_worker

    def rw(v):
        seen["revised"] = True
        return real_rw(v)

    def qw(v):
        if seen["revised"]:
            raise BudgetExceeded("request-attempt budget of 120 exhausted during question_writer")
        return real_qw(v)

    res, _ = solve(handlers={"question_writer": qw, "revision_worker": rw})
    st = res["stages"]
    assert st["revision"]["status"] == "completed" and st["revision"]["attempts"] == 1
    assert st["consistency"]["status"] == "completed"
    assert st["verification"]["status"] == "failed" and "budget" in st["verification"]["error"]
    assert st["write"]["status"] == "completed" and res["outcome"]["team"] == "partial"


def test_partial_trace_of_a_job_that_never_started():
    s = make_settings()
    tr = Pipeline(Runner(MockProvider(), s.model), s).partial_trace("boom")
    assert all(v == {"status": "not_executed"} for v in tr["stages"].values())
    assert tr["claim_trail"] == [] and tr["planner_output"] is None


def test_failed_arm_keeps_usage_and_partial_trace_and_leaves_means(env, monkeypatch):
    def draft(v):
        if "credit card" in str(v["prompt"]):  # the team's first item only
            raise ProviderError("generalist_answer: provider call failed (HTTP 503)")
        return mock.generalist_answer(v)

    _providers(monkeypatch, team={"generalist_answer": draft})
    rep = _run(env)
    first, second = rep["rows"]
    t = first["arms"]["team"]
    assert t["error"].startswith("ProviderError") and t["model_calls"] >= 1
    assert any(c["outcome"] == "provider_error" for c in t["call_log"])
    st = t["trace"]["stages"]
    assert st["draft"]["status"] == "failed" and "503" in st["draft"]["error"]
    assert st["verification"] == {"status": "not_executed"}
    assert t["unsupported"]["status"] == "not_run" and t["unsupported"]["unsupported"] is None
    assert first["comparisons"][0]["outcome"] == "not_run"  # baseline vs the failed team

    s = rep["summary"]["team"]
    assert (s["items_ok"], s["items_error"]) == (1, 1)
    assert s["failed_arm_model_calls"] == t["model_calls"]
    assert s["total_model_calls"] == second["arms"]["team"]["model_calls"]
    assert s["unsupported_judge"]["not_run"] == 1
    pw = s["pairwise"]["baseline"]
    assert pw["not_run"] == 1 and pw["unjudged"] == 0 and pw["stable_ties"] == 1
    d = rep["disclosure"]["team"]
    ok_t, ok_b = second["arms"]["team"], second["arms"]["baseline"]
    assert d["paired_items"] == 1
    assert d["call_ratio_vs_baseline"] == round(ok_t["model_calls"] / ok_b["model_calls"], 3)


# ---------------------------------------------------------------- judges


def test_failed_unsupported_judge_is_unavailable_not_zero(env, monkeypatch, capsys):
    def judge(v):
        if any("36" in i["sentence"] for i in v["sentences_json"]):  # only the team's answer
            return "I cannot answer in JSON."
        return mock.unsupported_claim_judge(v)

    _providers(monkeypatch, judge={"unsupported_claim_judge": judge})
    rep = _run(env)
    for row in rep["rows"]:
        u = row["arms"]["team"]["unsupported"]
        assert u["status"] == "failed" and u["unsupported"] is None
        assert u["unsupported_rate"] is None and u["attempts"] == 3
        assert "invalid JSON after 3 attempts" in u["error"]
        ju = row["arms"]["team"]["judge_usage"]
        assert [c["outcome"] for c in ju["call_log"]] == ["invalid_json"] * 3
        assert ju["prompt_tokens"] > 0  # tokens of the failed attempts are kept
        b = row["arms"]["baseline"]["unsupported"]
        assert b["status"] == "completed" and b["unsupported"] == 0  # a measured zero
    s = rep["summary"]
    assert s["team"]["total_unsupported_sentences"] is None
    assert s["team"]["mean_unsupported_rate"] is None
    assert s["team"]["unsupported_judge"] == {
        "completed": 0,
        "partial": 0,
        "failed": 2,
        "not_run": 0,
    }
    assert s["baseline"]["total_unsupported_sentences"] == 0
    assert s["baseline"]["mean_unsupported_rate"] == 0
    assert "not counted as 0" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("results", "status", "unsupported", "rate"),
    [
        ([{"index": 0, "supported": False, "reason": "x"}], "partial", 1, 1.0),
        ([{"index": 99, "supported": False, "reason": "x"}], "failed", None, None),
    ],
)
def test_judge_verdicts_that_miss_sentences(results, status, unsupported, rate):
    judge = harness.Arm("judge", MOCK, make_settings(), set())
    judge.provider = MockProvider({"unsupported_claim_judge": lambda v: {"results": results}})
    out, usage = asyncio.run(harness.judge_unsupported(judge, {"prompt": "p"}, ["A.", "B."]))
    assert (out["status"], out["unsupported"], out["unsupported_rate"]) == (
        status,
        unsupported,
        rate,
    )
    assert usage["calls"] == out["attempts"] == 1


def test_no_sentences_is_a_real_zero_without_a_rate():
    judge = harness.Arm("judge", MOCK, make_settings(), set())
    out, usage = asyncio.run(harness.judge_unsupported(judge, {"prompt": "p"}, []))
    assert (out["status"], out["unsupported"], out["unsupported_rate"]) == ("completed", 0, None)
    assert usage["calls"] == 0


def test_failed_pairwise_judge_is_not_a_tie_or_loss(env, monkeypatch, capsys):
    _providers(monkeypatch, judge={"pairwise_judge": lambda v: "no verdict"})
    rep = _run(env)
    for row in rep["rows"]:
        for c in row["comparisons"]:
            assert c["outcome"] == "unjudged" and c["winner_arm"] is None
            for p in c["judgments"]:
                assert p["status"] == "failed" and "winner_arm" not in p and p["attempts"] == 3
                assert len(p["judge_usage"]["call_log"]) == 3
    pw = rep["summary"]["team"]["pairwise"]["baseline"]
    assert (pw["stable_wins"], pw["stable_losses"], pw["stable_ties"]) == (0, 0, 0)
    assert pw["unjudged"] == 2 and pw["not_run"] == 0 and pw["position_sensitive"] == 0
    assert "not ties or losses" in capsys.readouterr().out


def test_metrics_from_failed_stages_are_unknown_not_zero(env, monkeypatch):
    garbage = {"claim_extractor": lambda v: "garbage", "consistency_checker": lambda v: "garbage"}
    _providers(monkeypatch, team=garbage)
    rep = _run(env, limit="1")
    t = rep["rows"][0]["arms"]["team"]
    st = t["trace"]["stages"]
    assert st["extract"]["status"] == st["consistency"]["status"] == "failed"
    assert t["team"]["baseline_claims_rejected"] is None
    assert t["team"]["contradictions_found"] is None
    assert {"extract", "consistency"} <= set(t["team"]["degraded_stages"])
    s = rep["summary"]["team"]
    assert s["mean_baseline_claims_rejected"] is None and s["mean_contradictions_found"] is None
    assert t["per_agent"]["claim_extractor"]["invalid_json"] == 3
    assert t["failed_model_calls"] >= 6


# ---------------------------------------------------------------- token accounting


def test_retry_tokens_are_counted_per_call_and_per_agent():
    replies = iter(["not json", {"claim_id": "C1", "verdict": "agree", "reason": "r"}])
    r = Runner(MockProvider({"comparer": lambda v: next(replies)}), MOCK)
    asyncio.run(r.json("comparer", {"claim_json": "{}", "verifier_json": "{}"}, Comparison))
    log = r.usage.call_log
    assert [(c["attempt"], c["outcome"]) for c in log] == [(1, "invalid_json"), (2, "ok")]
    assert log[0]["error"] and log[0]["total_tokens"] > 0
    assert r.usage.prompt_tokens == sum(c["prompt_tokens"] for c in log)
    assert r.usage.completion_tokens == sum(c["completion_tokens"] for c in log)
    a = r.usage.per_agent()["comparer"]
    assert (a["calls"], a["ok"], a["invalid_json"], a["json_retries"]) == (2, 1, 1, 1)
    assert a["prompt_tokens"] == r.usage.prompt_tokens and r.usage.failed_calls == 1


def _http(payload, status=200, retries=0):
    p = OpenAICompatibleProvider(
        ModelConfig(base_url="http://x/v1", model="m"), max_retries=retries
    )
    p._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(status, json=payload))
    )
    return p


def test_ollama_usage_is_parsed_and_thinking_stays_out_of_the_answer():
    # response shape observed from Ollama's OpenAI-compatible API with qwen3 (thinking on)
    payload = {
        "choices": [
            {
                "message": {"role": "assistant", "content": '{"a": 42}', "reasoning": "x" * 500},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 31, "prompt_tokens_details": {"cached_tokens": 3},
                  "completion_tokens": 2752, "total_tokens": 2783},
    }  # fmt: skip
    c = asyncio.run(_http(payload).complete(REQ))
    assert c.text == '{"a": 42}'
    assert (c.prompt_tokens, c.completion_tokens, c.cached_tokens) == (31, 2752, 3)
    assert c.reasoning_chars == 500 and c.reasoning_tokens is None  # not reported separately
    assert c.finish_reason == "stop" and c.usage_reported and c.attempts == 1


def test_reported_reasoning_tokens_are_captured():
    payload = {
        "choices": [{"message": {"content": "hi"}, "finish_reason": "length"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 9,
                  "completion_tokens_details": {"reasoning_tokens": 7}},
    }  # fmt: skip
    # MP8 (H1): a reply cut off at max_tokens is rejected, but what it reported is still kept
    with pytest.raises(IncompleteOutput) as e:
        asyncio.run(_http(payload).complete(REQ))
    c = e.value.completion
    assert (c.reasoning_tokens, c.reasoning_chars, c.finish_reason) == (7, None, "length")
    payload["choices"][0]["finish_reason"] = "stop"
    c = asyncio.run(_http(payload).complete(REQ))
    assert (c.reasoning_tokens, c.text) == (7, "hi")


def test_provider_error_is_logged_with_its_transport_attempts(monkeypatch):
    async def no_sleep(s):
        return None

    monkeypatch.setattr("seed_chain.provider.asyncio.sleep", no_sleep)
    r = Runner(_http({}, status=500, retries=2), MOCK)
    with pytest.raises(ProviderError):
        asyncio.run(r.text("generalist_answer", {"prompt": "x"}))
    (rec,) = r.usage.call_log
    assert rec["outcome"] == "provider_error" and rec["transport_attempts"] == 3
    assert rec["total_tokens"] is None and r.usage.failed_calls == 1


def test_missing_usage_is_not_reported_as_zero_tokens():
    assert not asyncio.run(
        _http({"choices": [{"message": {"content": "hi"}}]}).complete(REQ)
    ).usage_reported

    class NoUsage:
        async def complete(self, req):
            return Completion("plain answer", usage_reported=False)

    r = Runner(NoUsage(), MOCK)
    asyncio.run(r.text("generalist_answer", {"prompt": "x"}))
    (rec,) = r.usage.call_log
    assert rec["prompt_tokens"] is None and rec["total_tokens"] is None
    assert r.usage.calls_without_usage == 1
    assert r.usage.per_agent()["generalist_answer"]["calls_without_usage"] == 1


def test_arms_with_missing_usage_are_left_out_of_token_metrics(env, monkeypatch):
    class PartialUsage(MockProvider):
        async def complete(self, req):
            c = await super().complete(req)
            c.usage_reported = req.name != "lead_planner"
            return c

    providers = iter([MockProvider(), PartialUsage(), MockProvider(), MockProvider()])
    monkeypatch.setattr(harness, "make_provider", lambda cfg, r=2: next(providers))
    rep = _run(env)
    t = rep["rows"][0]["arms"]["team"]
    assert t["tokens_complete"] is False and t["calls_without_usage"] == 1
    assert t["estimated_cost_usd"] is None
    s = rep["summary"]["team"]
    assert s["mean_total_tokens"] is None and s["total_tokens"] is None
    assert s["items_with_incomplete_token_usage"] == 2
    assert rep["summary"]["baseline"]["mean_total_tokens"] > 0
    d = rep["disclosure"]["team"]
    assert d["token_ratio_vs_baseline"] is None and d["call_ratio_vs_baseline"] is not None


# ---------------------------------------------------------------- interruption and resume


def test_interrupted_arm_calls_are_checkpointed_and_resume_reruns_the_arm(env, monkeypatch):
    monkeypatch.setattr(harness, "CALL_SAVE_INTERVAL_S", 0)
    snaps, real = [], harness.write_atomic

    def record(path, data):
        snaps.append(json.loads(json.dumps(data)))
        real(path, data)

    def cancel(v):
        raise asyncio.CancelledError("stopped by test")

    monkeypatch.setattr(harness, "write_atomic", record)
    _providers(monkeypatch, team={"claim_extractor": cancel})
    with pytest.raises(asyncio.CancelledError):
        harness.main(["--provider", "mock", "--limit", "1", "--out", str(env)])
    (ck,) = env.glob("*.json")
    m = json.loads(ck.read_text(encoding="utf-8"))["metadata"]
    assert m["status"] == "interrupted"
    live = m["progress"]["running_arm"]
    assert live["arm"] == "team"
    assert {c["agent"] for c in live["calls"]} == {"lead_planner", "generalist_answer"}
    assert list(m["progress"]["current_item"]["arms"]) == ["baseline"]
    assert snaps[-1]["summary"]["baseline"]["items_ok"] == 0  # unfinished items stay out

    # A hard kill leaves the last per-call save: still "running", with the team calls so far.
    killed = next(
        s
        for s in reversed(snaps)
        if s["metadata"]["status"] == "running"
        and (s["metadata"]["progress"]["running_arm"] or {}).get("arm") == "team"
    )
    assert killed["metadata"]["progress"]["running_arm"]["calls"]
    path = env.parent / "killed.json"
    path.write_text(json.dumps(killed), encoding="utf-8")
    monkeypatch.setattr(harness, "write_atomic", real)
    _providers(monkeypatch)
    new = _run(env.parent / "resumed", "--resume", str(path), limit="1")
    assert new["metadata"]["status"] == "completed"
    assert new["metadata"]["progress"]["running_arm"] is None
    baseline = killed["metadata"]["progress"]["current_item"]["arms"]["baseline"]
    assert new["rows"][0]["arms"]["baseline"] == baseline  # reused as saved
    team = new["rows"][0]["arms"]["team"]
    assert team["error"] is None and team["trace"]["stages"]["extract"]["status"] == "completed"
