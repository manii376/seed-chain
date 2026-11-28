"""MP8 remediation of the MP7 audit: incomplete output (H1), model identity (M1), provider
pinning and generation settings (H2), closed-book evaluation (H3), reported cost (M2), judge
reliability (M5), exact URL matching (L1) and the 120-call cap. All HTTP is an httpx mock
transport: nothing here reaches OpenRouter or Tavily, so none of it is live-verified."""

import asyncio
import json
import os
import random

import httpx
import pytest
from conftest import make_settings
from test_hosted_providers import APP_KEY, REQ, ok_body, openrouter

from seed_chain.config import (
    HARD_MAX_CALLS_PER_JOB,
    ModelConfig,
    Settings,
    judge_from_env,
    load_settings,
    model_from_env,
)
from seed_chain.contracts import Claim
from seed_chain.evaluation import harness
from seed_chain.mock import MockProvider
from seed_chain.models import TeamState
from seed_chain.pipeline import Pipeline
from seed_chain.preflight import INVALID, check
from seed_chain.provider import (
    Completion,
    IncompleteOutput,
    ModelMismatch,
    ProviderError,
    Runner,
    model_matches,
)
from seed_chain.search import SearchResult
from seed_chain.server import JobService
from seed_chain.store import Store

PINNED = {"order": ["deepinfra/fp8"], "quantizations": ["fp8"], "allow_fallbacks": False,
          "require_parameters": True}  # fmt: skip


@pytest.fixture
def env(monkeypatch, tmp_path):
    for k in [k for k in os.environ if k.startswith("SEED_")]:
        monkeypatch.delenv(k)
    monkeypatch.chdir(tmp_path)
    saved = dict(os.environ)
    yield monkeypatch
    for k in set(os.environ) - set(saved):
        del os.environ[k]


def reply(content="ok", finish="stop", **over):
    b = ok_body(choices=[{"message": {"role": "assistant", "content": content},
                          "finish_reason": finish}])  # fmt: skip
    if content is ...:  # the "content" key is absent
        del b["choices"][0]["message"]["content"]
    return {**b, **over}


class Failing:
    """MockProvider, except that one prompt always fails the way a real provider can."""

    def __init__(self, name, exc, handlers=None):
        self.name, self.exc, self.inner = name, exc, MockProvider(handlers)

    async def complete(self, req):
        if req.name == self.name:
            raise self.exc
        return await self.inner.complete(req)


TRUNCATED = IncompleteOutput(
    "generalist_answer: no usable answer: output truncated at max_tokens=8192 "
    "(finish_reason=length, 12 chars discarded)",
    attempts=1,
    completion=Completion("", 900, 8192, finish_reason="length", cost=0.002),
)


# ---------------------------------------------------------------- H1: incomplete output


@pytest.mark.parametrize(
    "content", ["", "   \n\t", None, ...], ids=["empty", "space", "null", "missing"]
)
def test_empty_null_or_missing_content_is_never_a_success(monkeypatch, content):
    p, sleeps = openrouter(
        lambda r: httpx.Response(200, json=reply(content)), monkeypatch, retries=2
    )
    with pytest.raises(IncompleteOutput, match="no usable answer") as e:
        asyncio.run(p.complete(REQ))
    assert e.value.attempts == 3 and len(sleeps) == 2  # bounded: max_retries + 1 attempts
    c = e.value.completion  # every rejected reply was billed: usage and cost are summed
    assert (c.prompt_tokens, c.completion_tokens, c.cost) == (360, 90, pytest.approx(0.000126))
    assert APP_KEY not in str(e.value)


def test_truncated_output_fails_at_once_even_with_usable_looking_text(monkeypatch):
    p, sleeps = openrouter(lambda r: httpx.Response(200, json=reply('{"answer": "The total is', "length")),
                           monkeypatch, retries=2)  # fmt: skip
    with pytest.raises(IncompleteOutput, match="truncated at max_tokens") as e:
        asyncio.run(p.complete(REQ))
    assert e.value.attempts == 1 and sleeps == []  # the same request would be cut off again
    assert e.value.completion.finish_reason == "length"


def test_a_complete_reply_still_succeeds(monkeypatch):
    p, _ = openrouter(lambda r: httpx.Response(200, json=reply("The total is 12.")), monkeypatch)
    assert asyncio.run(p.complete(REQ)).text == "The total is 12."


def test_truncated_json_is_not_re_asked_and_is_logged_with_its_cost(monkeypatch):
    p, _ = openrouter(
        lambda r: httpx.Response(200, json=reply('{"claims": [', "length")), monkeypatch
    )
    r = Runner(p, ModelConfig(api_key=APP_KEY))
    from seed_chain.models import ClaimList

    with pytest.raises(IncompleteOutput):
        asyncio.run(r.json("claim_extractor", {"answer": "a", "tasks_json": []}, ClaimList))
    (rec,) = r.usage.call_log  # one call: no JSON re-ask for a cut-off reply
    assert (rec["outcome"], rec["failure"], rec["finish_reason"]) == (
        "provider_error",
        "incomplete_output",
        "length",
    )
    assert rec["completion_tokens"] == 30 and rec["cost_reported"] == pytest.approx(0.000042)


def test_runner_text_rejects_an_empty_answer_from_any_provider():
    class Blank:
        async def complete(self, req):
            return Completion("  ", 5, 0)

    r = Runner(Blank(), ModelConfig(provider="mock"))
    with pytest.raises(IncompleteOutput, match="empty content"):
        asyncio.run(r.text("generalist_answer", {"prompt": "p"}))
    assert r.usage.call_log[0]["outcome"] == "provider_error"


def run_job(kind, provider):
    async def go():
        svc = JobService(make_settings(), provider=provider, store=Store(":memory:"))
        job = await svc.start(kind, "Plan the batches.")
        await asyncio.gather(*list(svc._tasks))
        return svc.trace(job["job_id"])

    return asyncio.run(go())


@pytest.mark.parametrize("kind", ["baseline", "solve"])
def test_truncated_baseline_answer_or_team_draft_fails_the_job(kind):
    t = run_job(kind, Failing("generalist_answer", TRUNCATED))
    assert (t["status"], t["done"]) == ("failed", True)
    assert "truncated at max_tokens" in t["error"]
    assert t.get("result") is None  # a failed job never carries a result
    log = t["partial_result"]["usage"]["call_log"]
    bad = [c for c in log if c["agent"] == "generalist_answer"]
    assert (
        bad and bad[0]["outcome"] == "provider_error" and bad[0]["failure"] == "incomplete_output"
    )
    assert bad[0]["completion_tokens"] == 8192  # the spend of the rejected reply is kept


def judge_arm(monkeypatch, provider):
    monkeypatch.setattr(harness, "make_provider", lambda cfg, r=2: provider)
    return harness.Arm("judge", ModelConfig(provider="mock"), make_settings(), set())


def test_a_truncated_or_empty_judge_verdict_is_a_failure_never_a_tie(monkeypatch):
    item = {"id": "x", "prompt": "q", "reference": ""}
    base = {"arm": "baseline", "answer": "A.", "error": None}
    team = {"arm": "team", "answer": "B.", "error": None}
    for exc in (TRUNCATED, IncompleteOutput("pairwise_judge: no usable answer: empty content")):
        judge = judge_arm(monkeypatch, Failing("pairwise_judge", exc))
        out = asyncio.run(harness.pairwise(judge, item, base, team, random.Random(0)))
        assert out["status"] == "failed" and "winner_arm" not in out
        assert "no usable answer" in out["error"]
        # the truncated verdict was billed and reported its cost; the bare error reported none
        assert out["judge_usage"]["reported_cost_complete"] is (exc is TRUNCATED)
    judge = judge_arm(monkeypatch, Failing("unsupported_claim_judge", TRUNCATED))
    out, usage = asyncio.run(harness.judge_unsupported(judge, item, ["A sentence."]))
    assert out["status"] == "failed" and out.get("unsupported") is None
    assert usage["call_log"][0]["failure"] == "incomplete_output"


# ---------------------------------------------------------------- M1: model identity


@pytest.mark.parametrize(("returned", "ok"), [
    ("qwen/qwen3-14b", True), ("qwen/qwen3-14b-04-28", True),
    ("google/gemini-3.8-flash-20260902", False),  # a different model, dated or not
    ("qwen/qwen3-8b", False), ("qwen/qwen3-14b-instruct", False), ("qwen/qwen3-14b:free", False),
    ("qwen/qwen3-14b-04-28-x", False), ("QWEN/QWEN3-14B", False), ("qwen/qwen3-14", False),
])  # fmt: skip
def test_model_comparison_allows_only_exact_ids_or_dated_snapshots(returned, ok):
    assert model_matches("qwen/qwen3-14b", returned) is ok
    assert model_matches("google/gemini-3.8-flash", "google/gemini-3.8-flash-20260902")


@pytest.mark.parametrize(("model", "match"), [
    ("qwen/qwen3-8b", "but the reply names 'qwen/qwen3-8b'"),
    (None, "did not name the model"), (123, "did not name the model"),
])  # fmt: skip
def test_a_different_missing_or_malformed_model_fails_without_retry(monkeypatch, model, match):
    p, sleeps = openrouter(
        lambda r: httpx.Response(200, json=reply(model=model)), monkeypatch, retries=2
    )
    with pytest.raises(ModelMismatch, match=match) as e:
        asyncio.run(p.complete(REQ))
    assert e.value.attempts == 1 and sleeps == [] and APP_KEY not in str(e.value)


def test_model_mismatch_reaches_the_call_log_and_the_job(monkeypatch):
    p, _ = openrouter(lambda r: httpx.Response(200, json=reply(model="qwen/qwen3-8b")), monkeypatch)
    r = Runner(p, ModelConfig(api_key=APP_KEY))
    with pytest.raises(ModelMismatch):
        asyncio.run(r.text("generalist_answer", {"prompt": "p"}))
    rec = r.usage.call_log[0]
    assert (rec["model"], rec["response_model"], rec["failure"]) == (
        "qwen/qwen3-14b",
        "qwen/qwen3-8b",
        "model_mismatch",
    )
    t = run_job(
        "baseline",
        Failing(
            "generalist_answer",
            ModelMismatch(
                "generalist_answer: requested model 'qwen/qwen3-14b' but the reply names 'qwen/qwen3-8b'"
            ),
        ),
    )
    assert t["status"] == "failed" and "qwen/qwen3-8b" in t["error"]


def test_local_servers_keep_working_without_openrouter_fields(monkeypatch):
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=reply(model="qwen3:4b"))

    p, _ = openrouter(handler, monkeypatch, base_url="http://localhost:11434/v1", model="qwen3:4b",
                      json_mode=True)  # fmt: skip
    req = REQ.__class__(**{**REQ.__dict__, "json_mode": True})
    assert asyncio.run(p.complete(req)).response_model == "qwen3:4b"
    body = seen[0]
    assert "provider" not in body and "reasoning" not in body  # OpenRouter-only, never sent here
    assert body["response_format"] == {"type": "json_object"} and body["seed"] == 1234
    nameless = reply()
    del nameless["model"]
    p, _ = openrouter(lambda r: httpx.Response(200, json=nameless), monkeypatch,
                      base_url="http://localhost:11434/v1")  # fmt: skip
    assert asyncio.run(p.complete(REQ)).response_model is None  # local servers may omit it


# ---------------------------------------------------------------- H2: routing, reasoning, seed


def test_default_request_pins_provider_quantization_reasoning_seed_and_budget(monkeypatch):
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=reply(provider="DeepInfra"))

    p, _ = openrouter(handler, monkeypatch)
    r = Runner(p, ModelConfig(api_key=APP_KEY))
    asyncio.run(r.text("generalist_answer", {"prompt": "p"}))
    body = seen[0]
    assert body["provider"] == PINNED
    assert body["reasoning"] == {"enabled": False} and body["seed"] == 1234
    assert body["max_tokens"] == 8192 and body["model"] == "qwen/qwen3-14b"
    rec = r.usage.call_log[0]
    assert rec["routing"] == {"provider": PINNED, "reasoning": {"enabled": False}}
    assert rec["response_provider"] == "DeepInfra"


def test_a_reply_from_an_unpinned_provider_fails(monkeypatch):
    p, _ = openrouter(lambda r: httpx.Response(200, json=reply(provider="NextBit")), monkeypatch)
    with pytest.raises(ModelMismatch, match="served by 'NextBit'"):
        asyncio.run(p.complete(REQ))
    p, _ = openrouter(lambda r: httpx.Response(503), monkeypatch)  # pinned endpoint unavailable
    with pytest.raises(ProviderError, match="no provider is available"):
        asyncio.run(p.complete(REQ))


def test_reasoning_effort_and_routing_overrides(env):
    env.setenv("SEED_REASONING", "low")
    env.setenv("SEED_PROVIDER_ORDER", "none")
    env.setenv("SEED_QUANTIZATIONS", "fp8,bf16")
    env.setenv("SEED_ALLOW_FALLBACKS", "true")
    env.setenv("SEED_MODEL_SEED", "none")
    cfg = model_from_env("SEED_")
    from seed_chain.provider import OpenAICompatibleProvider

    fields = OpenAICompatibleProvider(cfg).openrouter_fields()
    assert fields == {"provider": {"allow_fallbacks": True, "require_parameters": True,
                                   "quantizations": ["fp8", "bf16"]},
                      "reasoning": {"effort": "low"}}  # fmt: skip
    assert cfg.seed is None


@pytest.mark.parametrize(("key", "value", "match"), [
    ("SEED_REASONING", "turbo", "reasoning must be one of"),
    ("SEED_QUANTIZATIONS", "fp9", "unknown quantization"),
    ("SEED_PROVIDER_ORDER", "Deep Infra", "invalid provider slug"),
    ("SEED_MODEL_SEED", "abc", "SEED_MODEL_SEED must be a non-negative integer"),
])  # fmt: skip
def test_unsupported_settings_fail_clearly(env, key, value, match):
    env.setenv(key, value)
    with pytest.raises(ValueError, match=match):
        model_from_env("SEED_")


def test_judge_has_its_own_routing_reasoning_and_budget(env):
    env.setenv("SEED_PROVIDER_ORDER", "deepinfra/fp8")
    env.setenv("SEED_REASONING", "high")
    env.setenv("SEED_MAX_TOKENS", "3000")
    judge = judge_from_env(model_from_env("SEED_"))
    assert (judge.provider_order, judge.quantizations, judge.reasoning, judge.max_tokens) == (
        ["google-ai-studio"],
        [],
        "low",
        8192,
    )
    env.setenv("SEED_JUDGE_REASONING", "medium")
    env.setenv("SEED_JUDGE_MAX_TOKENS", "4096")
    judge = judge_from_env(model_from_env("SEED_"))
    assert (judge.reasoning, judge.max_tokens) == ("medium", 4096)


def test_preflight_flags_any_reproducibility_difference(env):
    env.setenv("SEED_API_KEY", APP_KEY)
    env.setenv("SEED_JUDGE_API_KEY", "sk-or-test-other")
    for key, value in (("SEED_TEAM_MODEL_SEED", "7"), ("SEED_BASELINE_REASONING", "low"),
                       ("SEED_TEAM_PROVIDER_ORDER", "nextbit/int4"),
                       ("SEED_BASELINE_QUANTIZATIONS", "int4")):  # fmt: skip
        env.setenv(key, value)
        rep = check()
        assert rep.status == INVALID and any("unfair comparison" in e for e in rep.errors)
        env.delenv(key)


# ---------------------------------------------------------------- H3 + resume


def _harness(tmp_path, *extra):
    out = tmp_path / "results"
    assert harness.main(["--provider", "mock", "--limit", "1", "--out", str(out), *extra]) == 0
    (f,) = list(out.glob("*.json"))
    return f, json.loads(f.read_text(encoding="utf-8"))


def test_standard_evaluation_refuses_search(env, tmp_path):
    env.setenv("SEED_SEARCH", "tavily")
    env.setenv("SEED_TAVILY_API_KEY", "tvly-test")
    with pytest.raises(SystemExit, match="closed-book only") as e:
        harness.main(["--provider", "mock", "--limit", "1", "--out", str(tmp_path / "r")])
    assert "baseline cannot" in str(e.value) and not (tmp_path / "r").exists()
    assert "REFUSES" in "\n".join(check().lines)


def test_metadata_records_and_resume_checks_every_reproducibility_setting(env, tmp_path):
    f, rep = _harness(tmp_path)
    md = rep["metadata"]
    assert md["search"] == "none"
    for arm in (*md["arms"].values(), md["judge"]):
        assert {"seed", "provider_order", "quantizations", "allow_fallbacks", "reasoning",
                "max_tokens", "json_mode"} <= set(arm)  # fmt: skip
    assert md["arms"]["team"] == md["arms"]["baseline"] | {"ablations": []}
    for key, value in (("SEED_MODEL_SEED", "99"), ("SEED_REASONING", "low"),
                       ("SEED_PROVIDER_ORDER", "nextbit/int4"), ("SEED_JUDGE_REASONING", "high")):  # fmt: skip
        env.setenv(key, value)
        with pytest.raises(SystemExit, match="differs from the checkpoint"):
            harness.main(["--provider", "mock", "--limit", "1", "--out", str(tmp_path / "x"),
                          "--resume", str(f)])  # fmt: skip
        env.delenv(key)


# ---------------------------------------------------------------- M2: reported cost


def costed_runner(costs):
    class Costs:
        def __init__(self):
            self.left = list(costs)

        async def complete(self, req):
            c = self.left.pop(0)
            if isinstance(c, Exception):
                raise c
            return Completion("answer", 10, 5, cost=c)

    return Runner(
        Costs(), ModelConfig(provider="openai", price_in_per_mtok=1.0, price_out_per_mtok=1.0)
    )


def run_calls(r, n):
    for _ in range(n):
        try:
            asyncio.run(r.text("generalist_answer", {"prompt": "p"}))
        except ProviderError:
            pass


@pytest.mark.parametrize(("costs", "usd", "known", "complete", "missing"), [
    ([0.001, 0.002], 0.003, 0.003, True, 0),
    ([0.001, None], None, 0.001, False, 1),
    ([None, None], None, None, False, 2),
    ([0.001, ProviderError("HTTP 503")], None, 0.001, False, 1),  # a failed call: cost unknown
])  # fmt: skip
def test_reported_cost_is_complete_or_explicitly_not(costs, usd, known, complete, missing):
    r = costed_runner(costs)
    run_calls(r, len(costs))
    rc = r.reported_cost()
    assert rc["reported_cost_usd"] == (pytest.approx(usd) if usd else None)
    assert rc["reported_cost_known_usd"] == (pytest.approx(known) if known else None)
    assert (rc["reported_cost_complete"], rc["calls_without_reported_cost"]) == (complete, missing)


def test_estimated_and_reported_cost_stay_separate():
    r = costed_runner([0.5])
    run_calls(r, 1)
    pipe = Pipeline(r, make_settings())
    u = pipe.usage_report()
    assert u["estimated_cost_usd"] == pytest.approx(15 / 1e6) and u["reported_cost_usd"] == 0.5


class CostlyMock(MockProvider):
    def __init__(self, cost_for=lambda name: 0.001):
        super().__init__()
        self.cost_for = cost_for

    async def complete(self, req):
        c = await super().complete(req)
        c.cost = self.cost_for(req.name)
        return c


def test_reported_cost_reaches_rows_summaries_and_the_experiment_total(env, tmp_path, monkeypatch):
    monkeypatch.setattr(harness, "make_provider", lambda cfg, r=2: CostlyMock())
    _, rep = _harness(tmp_path / "a")
    row = rep["rows"][0]["arms"]
    for arm in row.values():
        assert arm["reported_cost_complete"] is True
        assert arm["reported_cost_usd"] == pytest.approx(arm["model_calls"] * 0.001)
        assert arm["reported_cost_usd"] != arm["estimated_cost_usd"]  # never mixed (no prices)
    s = rep["summary"]["team"]
    assert s["reported_cost"]["complete"] and s["items_with_incomplete_reported_cost"] == 0
    total = rep["disclosure"]["reported_cost"]
    assert total["arms"]["complete"] and total["judge"]["complete"]
    assert total["arms"]["usd"] == pytest.approx(sum(a["reported_cost_usd"] for a in row.values()))

    judge_free = lambda name: None if "judge" in name else 0.001  # noqa: E731
    monkeypatch.setattr(harness, "make_provider", lambda cfg, r=2: CostlyMock(judge_free))
    _, rep = _harness(tmp_path / "b")
    total = rep["disclosure"]["reported_cost"]
    assert total["arms"]["complete"] is True
    assert (total["judge"]["usd"], total["judge"]["complete"]) == (None, False)


def test_mock_runs_report_cost_as_unknown_never_zero(env, tmp_path):
    _, rep = _harness(tmp_path)
    s = rep["summary"]["baseline"]
    assert s["reported_cost"]["usd"] is None and s["mean_reported_cost_usd"] is None
    assert s["items_with_incomplete_reported_cost"] == 1


# ---------------------------------------------------------------- L1: exact URL matching


def linked(detail, urls=("https://e.test/p",), seen=True):
    s = make_settings()
    pipe = Pipeline(Runner(MockProvider(), s.model), s)
    st = TeamState()
    agent = "T1" if seen else "T9"
    pipe._register_sources(st, [SearchResult(title=f"t{i}", snippet="s", url=u)
                                for i, u in enumerate(urls)], "q", agent=agent, stage="s")  # fmt: skip
    claim = Claim.model_validate({"id": "C1", "task_id": "T1", "text": "t", "kind": "fact",
                                  "evidence": {"type": "source", "detail": detail, "depends_on": []}})  # fmt: skip
    pipe._link_sources(claim, "specialist", st)
    return st.claim_sources["C1"]


@pytest.mark.parametrize(("detail", "expected"), [
    ("See https://e.test/p for details", ["S1"]),
    ("See https://e.test/page for details", []),  # path prefix collision
    ("See https://e.test/p?q=2 here", []),  # different query
    ("As stated at https://e.test/p.", ["S1"]),  # trailing punctuation
    ("(source: https://e.test/p), again", ["S1"]),
    ("Mirror https://x.test/?u=https://e.test/p only", []),  # URL inside another URL
])  # fmt: skip
def test_urls_match_exactly(detail, expected):
    assert linked(detail) == expected


def test_exact_urls_need_the_agent_to_have_received_them_and_can_be_several():
    assert linked("See https://e.test/p", seen=False) == []
    both = linked("Both https://e.test/p and https://e.test/q.", urls=("https://e.test/p",
                  "https://e.test/q", "https://e.test/page"))  # fmt: skip
    assert both == ["S1", "S2"]


# ---------------------------------------------------------------- call limit


def test_calls_per_job_default_to_and_cannot_exceed_120(env):
    assert load_settings().max_calls_per_job == HARD_MAX_CALLS_PER_JOB == 120
    env.setenv("SEED_MAX_CALLS_PER_JOB", "120")
    assert load_settings().max_calls_per_job == 120
    for bad in ("121", "300", "0"):
        env.setenv("SEED_MAX_CALLS_PER_JOB", bad)
        with pytest.raises(ValueError, match="SEED_MAX_CALLS_PER_JOB must be between 1 and 120"):
            load_settings()
    with pytest.raises(ValueError):
        Settings(max_calls_per_job=121)
    env.setenv("SEED_MAX_CALLS_PER_JOB", "40")  # MP9: below one verification pass (92 calls)
    with pytest.raises(ValueError, match="need 92 calls for one verification pass"):
        load_settings()
    env.setenv("SEED_MAX_CALLS_PER_JOB", "100")
    svc = JobService(load_settings(), provider=MockProvider(), store=Store(":memory:"))
    assert svc._pipeline("job").r.max_calls == 100
