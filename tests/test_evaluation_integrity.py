"""MP11: evaluation integrity. Provider/model identity, all-item and common-item reporting,
degraded completions, unknown usage, token-budget-matched terminology, model snapshots,
structure-preserving answers, request-attempt accounting, exact tolerance, selector
reservation, the preregistration gate and neutral judge labels.

Mock providers and local git repositories only: no live API, no experiment, and no request
body built here proves anything about how a live provider routes a request."""

import asyncio
import json
import os
import re
import subprocess
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr
from test_evaluation_fairness import Sized, per_arm_providers, run_c, run_eval

from seed_chain import answer_format, identity
from seed_chain import provider as prov
from seed_chain.config import ModelConfig
from seed_chain.contracts import Comparison, FinalAnswer
from seed_chain.evaluation import equal_budget, harness, prereg
from seed_chain.mock import MockProvider
from seed_chain.pipeline import render_text
from seed_chain.provider import (
    BudgetExceeded,
    Completion,
    IdentityUnverified,
    OpenAICompatibleProvider,
    ProviderError,
    Runner,
    model_matches,
    valid_snapshot_suffix,
)

ROOT = Path(__file__).resolve().parent.parent
OR = "https://openrouter.ai/api/v1"
PINNED = ModelConfig(base_url=OR, model="qwen/qwen3-14b", provider_order=["deepinfra/fp8"],
                     quantizations=["fp8"], api_key=SecretStr("k"))  # fmt: skip


# ---------------------------------------------------------------- helpers


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in [k for k in os.environ if k.startswith("SEED_")]:
        monkeypatch.delenv(k)
    saved = dict(os.environ)
    yield tmp_path
    for k in set(os.environ) - set(saved):
        del os.environ[k]


def or_body(content="ok", model="qwen/qwen3-14b-04-28", provider="DeepInfra", usage=True):
    b = {"choices": [{"message": {"role": "assistant", "content": content},
                      "finish_reason": "stop"}], "model": model}  # fmt: skip
    if provider is not None:
        b["provider"] = provider
    if usage:
        b["usage"] = {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.0001}
    return b


def http_runner(monkeypatch, replies, cfg=PINNED, max_calls=120, max_retries=2, guard=None):
    """A Runner over the real OpenAI-compatible adapter; `replies` is a list of
    (status, json body) served in order. Returns (runner, list of requests seen)."""

    async def no_sleep(s):
        return None

    monkeypatch.setattr(prov.asyncio, "sleep", no_sleep)
    seen, left = [], list(replies)

    def handler(request):
        seen.append(json.loads(request.content))
        status, body = left.pop(0) if left else (503, {})
        return httpx.Response(status, json=body)

    p = OpenAICompatibleProvider(cfg, max_retries=max_retries)
    p._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Runner(p, cfg, max_calls=max_calls, max_retries=max_retries, guard=guard), seen


def text(r):
    return asyncio.run(r.text("generalist_answer", {"prompt": "q"}))


# ---------------------------------------------------------------- N1: provider identity


def rec(model="qwen/qwen3-14b-04-28", served="DeepInfra", tokens=15):
    return {"response_model": model, "response_provider": served, "total_tokens": tokens}


@pytest.mark.parametrize(("r", "prov_v", "model_v"), [
    (rec(), "verified", "verified"),
    (rec(served=None), "unknown", "verified"),  # absent field: never verified
    (rec(served="Together"), "mismatch", "verified"),
    (rec(model="qwen/qwen3-8b"), "verified", "mismatch"),
    (rec(model=None), "verified", "unknown"),
    ({"response_model": None, "response_provider": None, "total_tokens": None},
     "not_applicable", "not_applicable"),  # no response: nothing can be checked
])  # fmt: skip
def test_call_identity_states(r, prov_v, model_v):
    i = identity.call_identity(PINNED, r)
    assert (i["provider_verification_status"], i["model_verification_status"]) == (prov_v, model_v)
    answered = model_v != "not_applicable"
    # requested fp8 is never evidence: returned is null, status unknown (or n/a without a reply)
    assert i["requested_quantization"] == ["fp8"] and i["returned_quantization"] is None
    assert i["quantization_verification_status"] == ("unknown" if answered else "not_applicable")
    assert i["requested_provider"] == ["deepinfra/fp8"]
    assert i["returned_provider"] == r["response_provider"]
    assert i["requested_model"] == "qwen/qwen3-14b" and i["returned_model"] == r["response_model"]
    if "verified" not in (prov_v, model_v) or prov_v != model_v:
        assert i["reasons"]


def test_identity_without_pinning_or_outside_openrouter_is_unverified_not_verified():
    local = ModelConfig(base_url="http://localhost:11434/v1", model="qwen3")
    i = identity.call_identity(local, rec(model="qwen3"))
    assert i["provider_verification_status"] == "not_applicable"  # nothing pinned: never verified
    assert (
        i["requested_quantization"] is None
        and i["quantization_verification_status"] == "not_applicable"
    )
    assert (
        identity.arm_identity([{**rec(model="qwen3"), "outcome": "ok", "identity": i}])["status"]
        == "unverified"
    )
    unpinned = PINNED.model_copy(update={"provider_order": []})
    assert (
        identity.call_identity(unpinned, rec())["provider_verification_status"] == "not_applicable"
    )


def test_fallback_routing_is_reported_from_the_reply():
    two = PINNED.model_copy(update={"provider_order": ["deepinfra/fp8", "novita/fp8"]})
    assert identity.call_identity(two, rec(served="Novita"))["fallback_reported"] is True
    assert identity.call_identity(two, rec())["fallback_reported"] is False
    assert identity.call_identity(two, rec(served=None))["fallback_reported"] is None


def test_development_policy_records_but_never_stops(monkeypatch):
    g = identity.IdentityGuard("development")
    r, _ = http_runner(monkeypatch, [(200, or_body(provider=None))] * 2, guard=g)
    assert text(r) == "ok" and text(r) == "ok"
    assert all(c["identity"]["provider_verification_status"] == "unknown" for c in r.usage.call_log)
    assert identity.arm_identity(r.usage.call_log)["status"] == "unknown"


def test_primary_policy_stops_generation_on_an_absent_provider_field(monkeypatch):
    g = identity.IdentityGuard("primary")
    r, seen = http_runner(monkeypatch, [(200, or_body(provider=None)), (200, or_body())], guard=g)
    with pytest.raises(IdentityUnverified, match="did not report the serving provider"):
        text(r)
    with pytest.raises(IdentityUnverified):  # latched: no further request is sent
        text(r)
    assert len(seen) == 1
    assert r.usage.call_log[0]["outcome"] == "identity_unverified"
    assert identity.arm_identity(r.usage.call_log)["status"] == "unknown"


def test_primary_policy_passes_a_verified_reply_and_mismatch_is_a_failure(monkeypatch):
    g = identity.IdentityGuard("primary")
    r, _ = http_runner(monkeypatch, [(200, or_body())], guard=g)
    assert text(r) == "ok"
    assert identity.arm_identity(r.usage.call_log)["status"] == "verified"
    r2, _ = http_runner(monkeypatch, [(200, or_body(provider="Together"))], guard=g)
    with pytest.raises(ProviderError):  # the adapter rejects a pinned-provider mismatch outright
        text(r2)
    assert identity.arm_identity(r2.usage.call_log)["status"] == "mismatch"


def test_identity_unverified_is_never_swallowed_by_a_team_step(monkeypatch):
    from conftest import make_settings

    from seed_chain.pipeline import Pipeline

    class Halting(MockProvider):
        async def complete(self, req):
            raise IdentityUnverified("identity not verified: test")

    s = make_settings()
    res = asyncio.run(Pipeline(Runner(MockProvider(), s.model), s).solve("q"))
    assert res["outcome"]["team"] == "completed"
    r = Runner(Halting(), s.model)
    with pytest.raises(IdentityUnverified):  # the baseline draft fails: nothing to fall back to
        asyncio.run(Pipeline(r, s).solve("q"))


def test_an_arm_where_nothing_answered_is_a_failure_not_an_identity_violation(monkeypatch):
    g = identity.IdentityGuard("primary")
    r, _ = http_runner(monkeypatch, [(503, {})] * 3, guard=g)
    with pytest.raises(ProviderError):
        text(r)
    ident = identity.arm_identity(r.usage.call_log)
    assert ident["status"] == "not_applicable" and r.halted is None
    harness._stop_if_unverified("primary", "i1", {"identity": ident})  # transient: no stop
    assert identity.arm_identity([])["status"] == "not_applicable"  # arm C not run
    row = {"identity_required": True, "identity": ident, "error": "ProviderError: 503"}
    assert harness.arm_outcome(row) == "failed"
    bad = {"response_model": "qwen/qwen3-8b", "response_provider": "DeepInfra", "total_tokens": 9,
           "failure": "model_mismatch"}  # fmt: skip
    assert g.check(PINNED, bad)  # a failed reply that reports a mismatch still stops the run
    assert identity.arm_identity([{**bad, "outcome": "provider_error"}])["status"] == "mismatch"


def test_stop_if_unverified_only_in_primary_mode():
    row = {"arm": "team", "identity": {"status": "unknown", "reasons": ["no provider"]}}
    harness._stop_if_unverified("development", "i1", row)  # recorded only
    with pytest.raises(harness.RunStopped, match="identity unknown"):
        harness._stop_if_unverified("primary", "i1", row)
    harness._stop_if_unverified("primary", "i1", {"identity": {"status": "verified"}})


def test_primary_mode_refuses_mock_subsets_and_unpinned_models(env, monkeypatch):
    with pytest.raises(SystemExit, match="primary mode: not allowed with"):
        harness.main(["--mode", "primary", "--provider", "mock", "--out", str(env / "r")])
    monkeypatch.setenv("SEED_BASE_URL", "http://localhost:11434/v1")
    with pytest.raises(SystemExit, match="cannot be identity-verified"):
        harness.main(["--mode", "primary", "--out", str(env / "r")])
    assert not (env / "r").exists()  # refused before any result file or model call


def test_development_run_never_claims_verified_pinning(env, monkeypatch):
    _, rep = run_eval(env / "r")
    md, ident = rep["metadata"], rep["identity"]
    assert md["run_mode"] == "development" and md["preregistered"] is False
    assert "DEVELOPMENT RUN" in md["note_development"]
    assert ident["provider_pinning_verified"] is False
    assert ident["arm_runs"] == 3 and "verified" not in ident["arm_runs_by_status"]
    for a in rep["rows"][0]["arms"].values():
        assert a["identity"]["status"] == "unknown"  # the mock names no model
        assert all("identity" in c for c in a["call_log"])
    assert ident["judge"]["tracked_separately"] is True


def test_pinning_is_verified_only_for_a_primary_run_with_every_arm_verified():
    ok = {"identity": {"status": "verified"}}
    rows = [{"id": "i1", "arms": {"baseline": ok, "team": ok}, "comparisons": []}]
    rep = harness.identity_report(rows, ["baseline", "team"], ["i1"], None, "primary", {}, {})
    assert rep["provider_pinning_verified"] is True
    dev = harness.identity_report(rows, ["baseline", "team"], ["i1"], None, "development", {}, {})
    assert dev["provider_pinning_verified"] is False
    rows[0]["arms"]["team"] = {"identity": {"status": "unknown", "reasons": ["x"]}}
    rep = harness.identity_report(rows, ["baseline", "team"], ["i1"], None, "primary", {}, {})
    assert rep["provider_pinning_verified"] is False and rep["not_verified"][0]["arm"] == "team"


# ---------------------------------------------------------------- N6 / N15: model snapshots


@pytest.mark.parametrize(("suffix", "ok"), [
    ("-04-28", True), ("-02-29", True), ("-20260902", True), ("-2026-09-02", True),
    ("-02-30", False), ("-13-01", False), ("-99-99", False), ("-20261345", False),
    ("-19990101", False), ("-2026-02-30", False), ("-0428", False), ("-04-28x", False),
])  # fmt: skip
def test_snapshot_suffix_must_be_a_real_date(suffix, ok):
    assert valid_snapshot_suffix(suffix) is ok
    assert model_matches("qwen/qwen3-14b", "qwen/qwen3-14b" + suffix) is ok


def test_other_models_still_never_match():
    for other in ("qwen/qwen3-8b", "qwen/qwen3-14b-instruct", "qwen/qwen3-14b:free",
                  "qwen/qwen3-14b:latest", "qwen/qwen3-14b-04-28-extra"):  # fmt: skip
        assert not model_matches("qwen/qwen3-14b", other)


def test_snapshot_drift_across_calls_and_arms_is_a_mismatch_and_stops_primary(monkeypatch):
    g = identity.IdentityGuard("primary")
    a, _ = http_runner(monkeypatch, [(200, or_body(model="qwen/qwen3-14b-04-28"))], guard=g)
    assert text(a) == "ok"  # arm A establishes the experiment's snapshot
    b, _ = http_runner(monkeypatch, [(200, or_body(model="qwen/qwen3-14b-05-30"))], guard=g)
    with pytest.raises(IdentityUnverified, match="snapshot drift"):
        text(b)  # arm B, same guard: a different exact snapshot
    i = b.usage.call_log[0]["identity"]
    assert i["snapshot_drift"] and i["model_verification_status"] == "mismatch"
    assert identity.arm_identity(b.usage.call_log)["snapshot_drift"] is True
    assert g.snapshots == {"qwen/qwen3-14b": "qwen/qwen3-14b-04-28"}


def test_drift_is_recorded_in_development_and_the_judge_is_tracked_apart(monkeypatch):
    g, judge_g = identity.IdentityGuard(), identity.IdentityGuard()
    for m in ("qwen/qwen3-14b-04-28", "qwen/qwen3-14b-05-30"):
        r, _ = http_runner(monkeypatch, [(200, or_body(model=m))], guard=g)
        text(r)
    assert identity.arm_identity(r.usage.call_log)["status"] == "mismatch"
    jcfg = PINNED.model_copy(update={"model": "google/gemini-3.8-flash",
                                     "provider_order": ["google-ai-studio"]})  # fmt: skip
    j, _ = http_runner(monkeypatch, [(200, or_body(model="google/gemini-3.8-flash-20260902",
                                                   provider="Google AI Studio"))],
                       cfg=jcfg, guard=judge_g)  # fmt: skip
    text(j)
    assert set(judge_g.snapshots) == {"google/gemini-3.8-flash"} and "google" not in str(
        g.snapshots
    )


def test_resumed_runs_keep_the_first_snapshot():
    g = identity.IdentityGuard("primary")
    g.seed([{"identity": {"model_verification_status": "verified", "snapshot_drift": False,
                          "requested_model": "m", "returned_model": "m-04-28"}}])  # fmt: skip
    r = {"response_model": "m-05-30", "response_provider": None, "total_tokens": 1}
    cfg = ModelConfig(base_url="http://x/v1", model="m")
    assert "snapshot drift" in g.check(cfg, r)


def test_ollama_latest_tag_is_equivalent_only_for_ollama(monkeypatch):
    ollama = ModelConfig(base_url="http://localhost:11434/v1", model="qwen3")
    assert prov.is_ollama(ollama) and not prov.is_ollama(PINNED)
    assert model_matches("qwen3", "qwen3:latest", ollama=True)
    assert model_matches("qwen3:latest", "qwen3", ollama=True)
    assert not model_matches("qwen3", "qwen3:4b", ollama=True)
    assert not model_matches("qwen3", "qwen3-04-28", ollama=True)  # no snapshot suffix there
    assert not model_matches("qwen/qwen3-14b", "qwen/qwen3-14b:latest")  # hosted: strict
    r, _ = http_runner(monkeypatch, [(200, or_body(model="qwen3:latest", provider=None))],
                       cfg=ollama, guard=identity.IdentityGuard())  # fmt: skip
    assert text(r) == "ok"
    i = r.usage.call_log[0]["identity"]
    assert (i["requested_model"], i["returned_model"]) == ("qwen3", "qwen3:latest")
    assert i["model_verification_status"] == "verified"
    assert i["provider_verification_status"] == "not_applicable"


# ---------------------------------------------------------------- N8: request attempts


def test_first_attempt_counts_once(monkeypatch):
    r, seen = http_runner(monkeypatch, [(200, or_body())])
    text(r)
    assert (r.usage.calls, r.usage.provider_request_attempts, len(seen)) == (1, 1, 1)
    assert r.usage.call_log[0]["request_attempts"] == 1


@pytest.mark.parametrize("failures", [1, 2])
def test_every_transport_retry_is_an_attempt(monkeypatch, failures):
    r, seen = http_runner(monkeypatch, [(503, {})] * failures + [(200, or_body())])
    text(r)
    assert r.usage.calls == 1 and r.usage.provider_request_attempts == len(seen) == failures + 1
    assert r.usage.call_log[0]["request_attempts"] == failures + 1


def test_a_json_reask_is_another_attempt(monkeypatch):
    good = json.dumps({"claim_id": "C1", "verdict": "agree", "reason": "same"})
    r, seen = http_runner(monkeypatch, [(200, or_body("not json")), (200, or_body(good))])
    asyncio.run(r.json("comparer", {"claim_json": "{}", "verifier_json": "{}"}, Comparison))
    assert (r.usage.calls, r.usage.provider_request_attempts, len(seen)) == (2, 2, 2)


def test_cap_reached_before_a_request_sends_nothing(monkeypatch):
    r, seen = http_runner(monkeypatch, [(200, or_body())] * 3, max_calls=1)
    text(r)
    with pytest.raises(BudgetExceeded, match="request-attempt budget of 1"):
        text(r)
    assert len(seen) == 1 and r.usage.provider_request_attempts == 1


def test_cap_reached_during_a_retry_sequence(monkeypatch):
    r, seen = http_runner(monkeypatch, [(503, {})] * 5, max_calls=2, max_retries=4)
    with pytest.raises(BudgetExceeded, match="during generalist_answer"):
        text(r)
    assert len(seen) == 2 and r.usage.provider_request_attempts == 2  # no third request
    c = r.usage.call_log[0]
    assert c["outcome"] == "budget_exhausted" and c["request_attempts"] == 2
    assert c["total_tokens"] is None and r.usage.calls_without_usage == 1  # unknown, never 0
    with pytest.raises(BudgetExceeded):
        text(r)
    assert len(seen) == 2


def test_mock_provider_attempts_are_counted_and_capped():
    r = Runner(MockProvider(), ModelConfig(provider="mock"), max_calls=2)
    text(r)
    text(r)
    with pytest.raises(BudgetExceeded):
        text(r)
    assert r.usage.provider_request_attempts == 2


def test_rows_and_fallbacks_report_logical_calls_and_attempts(env, monkeypatch):
    def exhausted(v):
        raise BudgetExceeded("request-attempt budget of 120 exhausted")

    per_arm_providers(monkeypatch, team={"specialist_worker": exhausted})
    _, rep = run_eval(env / "r")
    for a in rep["rows"][0]["arms"].values():  # arm C is not run after a team fallback: 0, 0
        assert a["logical_calls"] == a["model_calls"]
        assert a["provider_request_attempts"] >= a["logical_calls"]
    assert rep["rows"][0]["arms"]["team"]["provider_request_attempts"] >= 1
    fb = rep["rows"][0]["arms"]["team"]["stopped"]  # Phase A: a stop, never a fallback
    assert "request-attempt budget" in fb["reason"] and fb["provider_request_attempts"] >= 1
    md = rep["metadata"]["workload"]
    assert (
        md["max_provider_request_attempts_per_job"] == 120
        and "every HTTP attempt" in md["retry_policy"]
    )
    att = rep["disclosure"]["request_attempts"]
    assert att["generation"] > 0 and att["judge"] > 0 and "credit limits" in att["note"]


def test_resume_carries_over_attempts_of_discarded_work(env):
    f, rep = run_eval(env / "a", limit="2")
    first = rep["rows"][0]["id"]
    rep["rows"] = rep["rows"][:1]
    failed = {**rep["rows"][0]["arms"]["baseline"], "arm": "baseline", "error": "boom",
              "provider_request_attempts": 7}  # fmt: skip
    rep["metadata"]["progress"]["current_item"] = {"id": "x", "arms": {"baseline": failed}}
    rep["metadata"]["progress"]["running_arm"] = {"arm": "team", "calls": [
        {"request_attempts": 2}, {"request_attempts": 3}]}  # fmt: skip
    f.write_text(json.dumps(rep), encoding="utf-8")
    md = {"metadata": None}
    meta = {k: rep["metadata"][k] for k in harness.RESUME_KEYS} | {"arms": rep["metadata"]["arms"]}
    rows, _ = harness.resume_from(f, meta, [{"id": first}, {"id": "x"}])
    assert len(rows) == 1 and md["metadata"] is None
    co = meta["resume_carryover"]
    assert co["discarded_provider_request_attempts"] == 7 + 2 + 3
    assert co["discarded_arms"] == ["baseline", "team"]


# ---------------------------------------------------------------- N4: unknown usage


def test_a_failed_request_without_usage_is_unknown_not_free(monkeypatch):
    r, _ = http_runner(monkeypatch, [(503, {})] * 3)
    with pytest.raises(ProviderError):
        text(r)
    assert r.usage.call_log[0]["total_tokens"] is None and r.usage.calls_without_usage == 1
    assert r.cost_usd() is None


def test_a_retried_call_has_unknown_usage(monkeypatch):
    r, _ = http_runner(monkeypatch, [(503, {}), (200, or_body())])
    text(r)
    assert r.usage.call_log[0]["total_tokens"] is None  # the 503 may have been billed
    assert r.usage.call_log[0]["cost_reported"] is None


def test_arm_c_stops_conservatively_on_unknown_usage_and_keeps_the_failure():
    class Transient(Sized):
        async def complete(self, req):
            if req.name == "generalist_answer" and self.n == 1:
                self.n += 1
                raise ProviderError(
                    "generalist_answer: provider call failed (HTTP 503)", attempts=3
                )
            return await super().complete(req)

    p = Transient()
    out, r = run_c(p, target=5_000)
    b = out["budget"]
    assert b["stop_reason"] == "usage_unknown" and b["budget_matched"] is False
    assert b["actual_tokens"] is None and b["deviation_tokens"] is None
    assert b["unmatched_reason"] == "usage unknown for at least one call"
    bad = [c for c in out["candidates"] if not c["ok"]]
    assert len(bad) == 1 and bad[0]["total_tokens"] is None
    assert bad[0]["transport_attempts"] == 3 and bad[0]["request_attempts"] == 1
    assert p.n == 2  # no candidate after the usage became unknown


# ---------------------------------------------------------------- N9: exact tolerance


@pytest.mark.parametrize(("actual", "ok"), [
    (104_999, True), (105_000, True), (105_001, False), (105_004, False),  # 5.004% -> "5.0"
    (95_000, True), (94_999, False),
])  # fmt: skip
def test_tolerance_is_compared_unrounded(actual, ok):
    assert equal_budget.within_tolerance(actual, 100_000, 0.05) is ok


def test_a_deviation_that_rounds_to_five_percent_is_unmatched():
    class Over(Sized):
        async def complete(self, req):
            c = await super().complete(req)
            return Completion(c.text, 1, 105_004 - 1, usage_reported=True)

    out, _ = run_c(Over(), target=100_000, prior=105_004)
    b = out["budget"]
    assert b["deviation_pct"] == 5.0 and b["budget_matched"] is False  # display rounds; match not
    assert b["unmatched_reason"] == "over budget"


# ---------------------------------------------------------------- N11 / N10: arm C limits


def test_selector_reservation_scales_with_its_attempts():
    one, _ = run_c(Sized(), target=5_000)
    two = asyncio.run(_run_c_with(Sized(), 5_000, selector_attempts=2))
    assert two["candidates_ok"] < one["candidates_ok"]  # room kept for a JSON re-ask
    assert two["budget"]["actual_tokens"] <= 5_000 * 1.05


async def _run_c_with(p, target, max_calls=120, max_retries=2, **kw):
    r = Runner(p, ModelConfig(provider="mock"), max_calls=max_calls, max_retries=max_retries)
    return await equal_budget.run_equal_budget(r, "q", target, 150, 1234, **kw)


def test_selector_usage_is_in_the_total_and_an_overshoot_is_unmatched():
    class BigSelector(Sized):
        async def complete(self, req):
            if req.name == "self_consistency_selector":
                return Completion('{"selected": 1, "reason": "r"}', 20_000, 50)
            return await super().complete(req)

    p = BigSelector()
    r = Runner(p, ModelConfig(provider="mock"), max_calls=120)
    out = asyncio.run(equal_budget.run_equal_budget(r, "q", 5_000, 150, 1))
    assert out["selection"]["called"] is True
    assert out["budget"]["actual_tokens"] == sum(c["total_tokens"] for c in r.usage.call_log)
    assert (
        out["budget"]["budget_matched"] is False
        and out["budget"]["unmatched_reason"] == "over budget"
    )


def test_an_invalid_selector_reply_is_not_re_asked_beyond_its_reservation():
    class BadSelector(Sized):
        selector_calls = 0

        async def complete(self, req):
            if req.name == "self_consistency_selector":
                self.selector_calls += 1
                return Completion("not json", 100, 10)
            return await super().complete(req)

    p = BadSelector()
    with pytest.raises(ProviderError, match="invalid JSON after 1 attempts"):
        asyncio.run(_run_c_with(p, 5_000))
    assert p.selector_calls == 1


def test_arm_c_keeps_request_attempts_for_the_selection():
    p = Sized()
    out = asyncio.run(_run_c_with(p, 50_000, max_calls=6, max_retries=2))
    # 3 attempts per logical call: after one candidate, 5 left < 3 (candidate) + 3 (selector)
    assert out["budget"]["stop_reason"] == "request_attempt_budget"
    assert out["candidates_ok"] == 1 and out["selection"]["called"] is False
    assert out["budget"]["provider_request_attempts"] <= 6


def test_arm_c_stops_at_the_request_attempt_cap():
    p = Sized()
    out = asyncio.run(_run_c_with(p, 50_000, max_calls=8, max_retries=0))
    assert out["budget"]["stop_reason"] == "request_attempt_budget"
    assert out["budget"]["provider_request_attempts"] <= 8 and out["selection"]["called"]


def test_arm_c_stops_after_three_failed_candidates():
    with pytest.raises(ProviderError, match=r"no candidate answer \(failures\)"):
        run_c(Sized(fail_at=(0, 1, 2)), target=5_000)


# ---------------------------------------------------------------- N3: degraded completions


@pytest.mark.parametrize(("stages", "grade", "count"), [
    ({"extract": {"status": "completed"}, "write": {"status": "completed"}}, "clean", 0),
    ({"specialists": {"status": "skipped", "reason": "ablated"}}, "clean", 0),
    ({"extract": {"status": "failed", "error": "HTTP 503"}}, "degraded", 1),
    ({"consistency": {"status": "failed", "error": "x"}}, "degraded", 1),
    ({"extract": {"status": "failed"}, "consistency": {"status": "partial"},
      "leak_check": {"status": "not_executed"}}, "degraded", 3),
])  # fmt: skip
def test_completion_grade(stages, grade, count):
    g = harness.completion_grade(stages)
    assert g["completion_grade"] == grade and g["degraded_stage_count"] == count
    assert len(g["degradation_reasons"]) == count == len(g["degraded_stages"])


def boom(v):
    raise ProviderError("HTTP 503: no provider is available")


@pytest.mark.parametrize("failing", [("claim_extractor",), ("consistency_checker",),
                                     ("claim_extractor", "consistency_checker")])  # fmt: skip
def test_degraded_team_completions_are_not_clean(env, monkeypatch, failing):
    per_arm_providers(monkeypatch, team=dict.fromkeys(failing, boom))
    _, rep = run_eval(env / "r")
    t = rep["rows"][0]["arms"]["team"]
    assert t["outcome"] == "completed" and t["completion_grade"] == "degraded"
    assert t["degraded_stage_count"] == len(failing) and all(
        "failed" in r for r in t["degradation_reasons"]
    )
    acc = rep["accounting"]["arms"]["team"]
    assert acc["outcomes"]["completed_degraded"] == 1 and acc["outcomes"]["completed"] == 0
    assert acc["degraded_completion_rate"] == {"value": 1.0, "numerator": 1, "denominator": 1}
    s = rep["summary"]["team"]
    assert s["completion_grades"] == {"clean": 0, "degraded": 1}
    assert s["by_completion_grade"]["degraded"]["items"] == 1  # still in quality, apart
    assert rep["accounting"]["arms"]["baseline"]["outcomes"]["completed"] == 1


def test_clean_team_completion(env, monkeypatch):
    _, rep = run_eval(env / "r")
    t = rep["rows"][0]["arms"]["team"]
    assert t["completion_grade"] == "clean" and t["degraded_stages"] == []
    assert rep["summary"]["team"]["by_completion_grade"]["clean"]["items"] == 1


def test_team_outcomes_map_to_item_outcomes():
    assert (
        harness.team_outcome({"error": None}, {"fallback": None, "final_answer": None})
        == "incomplete"
    )
    assert harness.arm_outcome({"outcome": "incomplete"}) == "failed"
    assert harness.arm_outcome({"outcome": "fallback"}) == "fallback"
    assert harness.arm_outcome({"error": "x"}) == "failed"
    assert harness.arm_outcome(None) == "not_run"
    assert harness.arm_outcome(None, missing="interrupted") == "interrupted"
    assert (
        harness.arm_outcome({"outcome": "completed", "completion_grade": "degraded"})
        == "completed_degraded"
    )
    unv = {"identity_required": True, "identity": {"status": "unknown"}}
    assert harness.arm_outcome(unv) == "unverified" and harness.judgeable(unv)


def test_provider_error_fallback_is_a_fallback_not_a_completion(env, monkeypatch):
    per_arm_providers(monkeypatch, team={"specialist_worker": boom, "closed_book_writer": boom})
    _, rep = run_eval(env / "r")
    t = rep["rows"][0]["arms"]["team"]
    out = harness.arm_outcome(t)
    assert out in ("fallback", "completed_degraded")
    if out == "fallback":
        assert t["fallback"]["kind"] == "provider_error" and t["completion_grade"] is None
    assert rep["accounting"]["arms"]["team"]["outcomes"]["completed"] == 0


# ---------------------------------------------------------------- N2 / N14: reporting


def test_all_item_and_common_item_reporting(env, monkeypatch):
    def draft(v):  # the team's own draft fails on the second item only: the team arm fails
        if "ibuprofen" in v["prompt"].lower():
            raise ProviderError("HTTP 503: no provider is available")
        return MockProvider().handlers["generalist_answer"](v)

    per_arm_providers(monkeypatch, team={"generalist_answer": draft})
    _, rep = run_eval(env / "r", limit="2")
    acc = rep["accounting"]
    assert acc["preregistered_items"] == 2
    team = acc["arms"]["team"]
    assert team["outcomes"]["completed"] == 1 and team["outcomes"]["failed"] == 1
    assert team["completion_rate"] == {"value": 0.5, "numerator": 1, "denominator": 2}
    assert team["failure_rate"]["denominator"] == 2 and team["items_attempted"] == 2
    allp = rep["pairwise_all_items"]["pairs"]
    ab = allp["baseline_vs_team"]
    assert ab["items"] == 2 and ab["judged"] == 1 and ab["not_judged"] == 1 and ab["not_run"] == 1
    assert ab["stable_ties"] + ab["position_sensitive"] + sum(ab["wins"].values()) == 1
    assert list(ab["not_judged_reasons"].values()) == [1]
    assert "arm failed" in next(iter(ab["not_judged_reasons"]))
    assert allp["baseline_vs_equal_budget"]["items"] == 2  # same denominator for every pair
    common = rep["pairwise_common_items"]
    assert common["items"] == 1 and common["ids"] == [rep["rows"][0]["id"]]
    assert all(p["items"] == 1 for p in common["pairs"].values())
    q = rep["summary"]["team"]["quality_coverage"]
    assert re.fullmatch(r"Unsupported-claim rate: \S+ over 1 of 2 preregistered items \(1 with a "
                        r"genuine completed answer\)", q["unsupported_claim_rate"])  # fmt: skip


def test_items_not_reached_are_not_run_and_the_running_item_is_interrupted():
    done = {"id": "i1", "arms": {"baseline": {"outcome": "completed"}, "team": {"outcome": "completed"}},
            "comparisons": [{"pair": ["baseline", "team"], "outcome": "stable_tie", "winner_arm": "tie",
                             "judgments": [{"status": "completed"}] * 2}]}  # fmt: skip
    partial = {"id": "i2", "arms": {"baseline": {"outcome": "completed"}}}
    names, ids = ["baseline", "team"], ["i1", "i2", "i3"]
    acc = harness.accounting([done], names, ids, partial)
    assert [p["arms"]["team"] for p in acc["items"]] == ["completed", "interrupted", "not_run"]
    assert acc["arms"]["baseline"]["outcomes"]["completed"] == 2
    assert acc["arms"]["team"]["items_attempted"] == 2
    assert acc["arms"]["team"]["completion_rate"] == {
        "value": 0.3333,
        "numerator": 1,
        "denominator": 3,
    }
    pr = harness.pairwise_report([done], names, ids, partial)["all_items"]["pairs"][
        "baseline_vs_team"
    ]
    assert pr["items"] == 3 and pr["stable_ties"] == 1 and pr["not_run"] == 2
    assert pr["not_judged_reasons"] == {"item interrupted": 1, "item not_run": 1}
    assert pr["position_disagreement"]["denominator"] == 1  # unavailable pairs never ties


def test_position_disagreement_shows_numerator_denominator_and_exclusions():
    def c(outcome, winner=None):
        st = {"unjudged": "failed", "not_run": "not_run"}.get(outcome, "completed")
        return {"outcome": outcome, "winner_arm": winner,
                "judgments": [{"status": st, "error": f"{st} why"}] * 2}  # fmt: skip

    comps = [c("stable_x", "x"), c("stable_tie", "tie"), c("position_sensitive"),
             c("unjudged"), c("not_run")]  # fmt: skip
    d = harness.pair_stats(comps, "x")["position_disagreement"]
    assert (d["numerator"], d["denominator"], d["value"]) == (1, 3, 0.3333)
    assert d["excluded"] == {"unjudged": 1, "not_run": 1} and d["stable"] == 2
    # a win in one order and a tie in the other is position-sensitive, not stable
    assert (
        harness.classify(
            "x",
            "y",
            [
                {"status": "completed", "winner_arm": "x"},
                {"status": "completed", "winner_arm": "tie"},
            ],
        )
        == "position_sensitive"
    )


# ---------------------------------------------------------------- N13: neutral judge labels


def test_judge_sees_answer_1_and_2_and_no_arm_identifier(env, monkeypatch):
    made = per_arm_providers(monkeypatch)
    _, rep = run_eval(env / "r")
    reqs = [r for r in made["judge"].requests if r.name == "pairwise_judge"]
    assert reqs
    for r in reqs:
        assert "Answer 1:" in r.user and "Answer 2:" in r.user
        assert not re.search(r"Answer [ABC]\b|\barm\b|\bbaseline\b|\bteam\b|equal_budget|"
                             r"token-budget", r.user, re.IGNORECASE)  # fmt: skip
        assert '"1"|"2"|"tie"' in r.system and '"A"|"B"' not in r.system
    for c in rep["rows"][0]["comparisons"]:
        assert set(c["first_positions"]) == {"1", "2"}


# ---------------------------------------------------------------- N7: structure preserved


def fa(*sentences, caveats=()):
    return {"answer": [{"sentence": s, "claims": ["C1"]} for s in sentences],
            "assumptions_section": [{"sentence": s, "claims": ["C2"]} for s in caveats]}  # fmt: skip


@pytest.mark.parametrize(("parts", "body"), [
    (["First, a fact.", "Second, a fact!", "Third?"], "First, a fact. Second, a fact! Third?"),
    (["Options:", "- Pay the debt.", "- Save, then invest."],
     "Options:\n\n- Pay the debt.\n- Save, then invest."),
    (["1. Discount: 120 * 0.85 = 102.", "2. Tax: 102 * 1.08 = 110.16.", "Total: 110.16 USD."],
     "1. Discount: 120 * 0.85 = 102.\n2. Tax: 102 * 1.08 = 110.16.\n\nTotal: 110.16 USD."),
    (["| Item | USD |\n|---|---|\n| Price | 120 |\n| Tax | 8.16 |"],
     "| Item | USD |\n|---|---|\n| Price | 120 |\n| Tax | 8.16 |"),
    (["## Cost", "It is 102 USD.", "## Tax", "It adds 8.16 USD."],
     "## Cost\n\nIt is 102 USD.\n\n## Tax\n\nIt adds 8.16 USD."),
    (["Intro.", "\nA new paragraph."], "Intro.\n\nA new paragraph."),
])  # fmt: skip
def test_team_answer_structure_is_preserved(parts, body):
    out = answer_format.from_final_answer(fa(*parts, caveats=["Tax applies after the discount."]))
    assert out == f"Answer:\n{body}\n\nAssumptions and caveats:\n- Tax applies after the discount."


def test_mixed_content_keeps_every_word_and_drops_only_claim_tags():
    parts = ["## Plan [C1]", "Do this first [C1, C2].", "- step one [C3]", "- step two [C3]",
             "| a | b |\n|---|---|\n| 1 | 2 | [C4]", "Caveat: rates vary [C5]."]  # fmt: skip
    out = answer_format.from_final_answer(fa(*parts))
    assert "[C" not in out
    for p in parts:
        assert answer_format.strip_tags(p).strip() in out
    assert "\n- step one\n- step two\n" in out and "\n| 1 | 2 |" in out


def test_render_text_keeps_structure_and_claim_tags():
    final = FinalAnswer.model_validate(fa("Steps:", "1. Discount.", "2. Tax."))
    assert render_text(final) == "Steps: [C1]\n\n1. Discount. [C1]\n2. Tax. [C1]"
    plain = FinalAnswer.model_validate(fa("One.", "Two."))
    assert render_text(plain) == "One. [C1] Two. [C1]"  # prose is unchanged


def test_baseline_lists_tables_and_headings_survive_normalisation():
    raw = ("## Answer\n### Steps\n1. Discount: 102 USD.\n2. Tax: 110.16 USD.\n\n| a | b |\n|---|---|\n"
           "| 1 | 2 |\n\n## Assumptions and caveats\n- Tax after discount.")  # fmt: skip
    out, conformed = answer_format.normalise(raw)
    assert conformed
    assert (
        "### Steps\n1. Discount: 102 USD.\n2. Tax: 110.16 USD.\n\n| a | b |\n|---|---|\n| 1 | 2 |"
        in out
    )
    assert out.endswith("Assumptions and caveats:\n- Tax after discount.")
    s = answer_format.sentences(out)
    assert "Discount: 102 USD." in s and "Tax: 110.16 USD." in s
    assert "1." not in s and "### Steps" not in s and not any(x.startswith("|-") for x in s)


def test_both_arm_kinds_share_one_visible_contract():
    team = answer_format.from_final_answer(fa("- a.", "- b.", caveats=["c."]))
    base, _ = answer_format.normalise("Answer:\n- a.\n- b.\n\nAssumptions and caveats:\n- c.")
    assert team == base


def test_shared_instruction_asks_for_preserved_structure():
    i = answer_format.INSTRUCTION
    assert (
        "tables" in i
        and "never flattened" in i
        and answer_format.VERSION.startswith("answer-format-v2-")
    )


# ---------------------------------------------------------------- N5: terminology


def test_arm_c_is_labelled_token_budget_matched(env):
    _, rep = run_eval(env / "r")
    md = rep["metadata"]
    assert md["equal_budget"]["label"] == "token-budget-matched baseline"
    assert "not on underlying compute" in md["protocol"]["arms"]["equal_budget"]
    assert "underlying compute" in md["equal_budget"]["not_matched"]
    assert rep["accounting"]["arms"]["equal_budget"]["label"].endswith(
        "token-budget-matched baseline"
    )
    assert (
        rep["rows"][0]["arms"]["equal_budget"]["budget"]["label"] == "token-budget-matched baseline"
    )


def test_no_document_or_label_claims_equal_compute():
    files = [
        ROOT / "README.md",
        *(ROOT / "docs").glob("*.md"),
        *(ROOT / "seed_chain").rglob("*.py"),
    ]
    for f in files:
        t = f.read_text(encoding="utf-8").lower()
        for line in t.splitlines():
            if re.search(r"equal[- ]compute", line):
                assert re.search(r"not|never|does not|no claim", line), f"{f.name}: {line}"


# ---------------------------------------------------------------- reproducibility


def test_new_settings_are_in_metadata_and_resume_keys(env):
    _, rep = run_eval(env / "r")
    md = rep["metadata"]
    for k in ("run_mode", "versions", "identity_policy", "preregistration"):
        assert k in harness.RESUME_KEYS and k in md
    v = md["versions"]
    for k in ("pairwise_aggregation", "common_items_aggregation", "answer_format", "token_matching",
              "selector_reservation", "judge_labels", "position_disagreement",
              "request_attempt_accounting", "identity_policy", "completion_grade"):  # fmt: skip
        assert v[k]
    assert md["equal_budget"]["selector_max_attempts"] == 1
    assert md["protocol"]["version"] == "three-arm-double-order-v3"  # Phase A outcomes


def test_an_old_checkpoint_is_refused_not_reinterpreted(env):
    f, rep = run_eval(env / "a", limit="2")
    rep["rows"] = rep["rows"][:1]
    rep["metadata"]["versions"] = None  # what an MP9 checkpoint looks like
    rep["metadata"]["protocol"]["version"] = "three-arm-double-order-v1"
    f.write_text(json.dumps(rep), encoding="utf-8")
    with pytest.raises(SystemExit, match="differs from the checkpoint"):
        harness.main(
            ["--provider", "mock", "--limit", "2", "--out", str(env / "b"), "--resume", str(f)]
        )


def test_selector_attempts_change_invalidates_resume(env):
    f, rep = run_eval(env / "a", limit="2")
    rep["rows"] = rep["rows"][:1]
    f.write_text(json.dumps(rep), encoding="utf-8")
    with pytest.raises(SystemExit, match="equal_budget differs"):
        harness.main(["--provider", "mock", "--limit", "2", "--out", str(env / "b"),
                      "--resume", str(f), "--selector-attempts", "2"])  # fmt: skip


# ---------------------------------------------------------------- N12: preregistration


def git(repo, *args):
    subprocess.run(["git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", *args],
                   cwd=repo, check=True, capture_output=True)  # fmt: skip


def head(repo):
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                          text=True, check=True).stdout.strip()  # fmt: skip


SETTINGS = {"equal_budget": {"tolerance": 0.05}, "seed": 0, "arms": {"baseline": {"model": "m"}}}


@pytest.fixture
def repo(tmp_path):
    """A throwaway git repo with placeholder materials. The placeholders are not benchmark
    items; they only exist to exercise the hash and commit checks."""
    r = tmp_path / "repo"
    (r / "bench").mkdir(parents=True)
    (r / "seed_chain").mkdir()
    (r / "seed_chain" / "x.py").write_text("x = 1\n")
    (r / "bench" / "items.jsonl").write_text("placeholder-not-a-benchmark\n")
    (r / "bench" / "rubric.md").write_text("placeholder rubric\n")
    (r / "docs").mkdir()
    (r / "docs" / "EVALUATION_PROTOCOL.md").write_text("placeholder protocol\n")
    git(r, "init", "-q")
    git(r, "config", "core.autocrlf", "false")
    git(r, "add", ".")
    git(r, "commit", "-qm", "materials")
    materials = head(r)
    sha = {k: prereg._blob_sha(r, "HEAD", n)
           for k, n in (("benchmark", "bench/items.jsonl"), ("scoring_rubric", "bench/rubric.md"),
                        ("evaluation_protocol", "docs/EVALUATION_PROTOCOL.md"))}  # fmt: skip
    m = {
        "schema_version": "preregistration-v1", "benchmark_version": "v1",
        "preregistered_at_utc": "2026-11-28T00:00:00Z", "materials_commit": materials,
        "files": {"benchmark": {"path": "bench/items.jsonl", "sha256": sha["benchmark"]},
                  "scoring_rubric": {"path": "bench/rubric.md", "sha256": sha["scoring_rubric"]},
                  "evaluation_protocol": {"path": "docs/EVALUATION_PROTOCOL.md",
                                          "sha256": sha["evaluation_protocol"]}},
        "arm_definitions": {"baseline": "A", "team": "B", "equal_budget": "C"},
        "primary_metrics": ["pairwise stable wins over all items"],
        "pairwise_judging_protocol": "double order", "exclusion_and_failure_rules": ["none"],
        "model_provider_config": {"model": "m"}, "token_budget_tolerance": 0.05,
        "statistical_analysis": "descriptive", "run_settings": SETTINGS,
    }  # fmt: skip
    (r / "bench" / "manifest.json").write_text(json.dumps(m))
    git(r, "add", ".")
    git(r, "commit", "-qm", "manifest")
    return r


def verify(repo, **kw):
    a = {"manifest_path": repo / "bench" / "manifest.json",
         "benchmark_path": Path("bench/items.jsonl"), "benchmark_version": "v1",
         "settings": SETTINGS, "root": repo} | kw  # fmt: skip
    return prereg.verify(**a)


def test_preregistration_passes_and_records_the_commit_chain(repo):
    git(repo, "commit", "-q", "--allow-empty", "-m", "later code")
    rec = verify(repo)
    assert rec["run_commit"] == head(repo) != rec["manifest_commit"] != rec["materials_commit"]
    assert rec["manifest_sha256"] and rec["files"]["benchmark"]["path"] == "bench/items.jsonl"


def test_preregistration_missing_manifest(repo):
    with pytest.raises(SystemExit, match="does not exist"):
        verify(repo, manifest_path=repo / "nope.json")


def test_preregistration_hash_mismatch(repo):
    (repo / "bench" / "rubric.md").write_text("edited rubric\n")
    git(repo, "commit", "-qam", "edit rubric after preregistration")
    with pytest.raises(SystemExit, match="scoring_rubric.*changed after preregistration"):
        verify(repo)


def test_preregistration_uncommitted_changes_are_refused(repo):
    (repo / "bench" / "items.jsonl").write_text("changed\n")
    with pytest.raises(SystemExit, match="uncommitted changes"):
        verify(repo)
    git(repo, "checkout", "--", "bench/items.jsonl")
    (repo / "seed_chain" / "x.py").write_text("x = 2\n")
    with pytest.raises(SystemExit, match="untracked result-affecting files.*seed_chain/x.py"):
        verify(repo)


def test_preregistration_uncommitted_manifest_is_refused(repo):
    m = json.loads((repo / "bench" / "manifest.json").read_text())
    m["statistical_analysis"] = "changed"
    (repo / "bench" / "manifest.json").write_text(json.dumps(m))
    with pytest.raises(SystemExit, match="manifest.json has uncommitted changes"):
        verify(repo)


@pytest.mark.parametrize(("kw", "msg"), [
    ({"benchmark_version": "v2"}, "benchmark-version"),
    ({"settings": {**SETTINGS, "seed": 1}}, r"settings differ.*\['seed'\]"),
    ({"settings": {**SETTINGS, "equal_budget": {"tolerance": 0.1}}}, "token_budget_tolerance"),
    ({"benchmark_path": Path("bench/rubric.md")}, "not the preregistered benchmark"),
])  # fmt: skip
def test_preregistration_refuses_a_run_that_differs(repo, kw, msg):
    with pytest.raises(SystemExit, match=msg):
        verify(repo, **kw)


def test_preregistration_materials_commit_must_precede_the_manifest(repo):
    m = json.loads((repo / "bench" / "manifest.json").read_text())
    m["materials_commit"] = "0" * 40
    (repo / "bench" / "manifest.json").write_text(json.dumps(m))
    git(repo, "commit", "-qam", "bad commit")
    with pytest.raises(SystemExit, match="not in this repository"):
        verify(repo)
    git(repo, "checkout", "-q", "-b", "side")  # a commit outside the run's history
    git(repo, "commit", "-q", "--allow-empty", "-m", "elsewhere")
    m["materials_commit"] = head(repo)
    git(repo, "checkout", "-q", "-")
    (repo / "bench" / "manifest.json").write_text(json.dumps(m))
    git(repo, "commit", "-qam", "points elsewhere")
    with pytest.raises(SystemExit, match="strict ancestor"):
        verify(repo)


@pytest.mark.parametrize(("field", "value", "msg"), [
    ("schema_version", "v0", "schema_version"),
    ("primary_metrics", [], "primary_metrics"),
    ("preregistered_at_utc", "2026-11-28T00:00:00+02:00", "UTC"),
    ("statistical_analysis", None, "statistical_analysis"),
])  # fmt: skip
def test_preregistration_schema(field, value, msg):
    m = {k: ("x" if t is str else [1] if t is list else {"a": 1} if t is dict else 0.05)
         for k, t in prereg.REQUIRED.items()}  # fmt: skip
    m |= {"schema_version": "preregistration-v1", "preregistered_at_utc": "2026-11-28T00:00:00Z",
          "files": {k: {"path": "p", "sha256": "0" * 64} for k in prereg.REQUIRED_FILES}}  # fmt: skip
    prereg.check_schema(m)
    m[field] = value
    with pytest.raises(SystemExit, match=msg):
        prereg.check_schema(m)


def test_primary_mode_without_a_manifest_is_refused_before_any_call(env, monkeypatch):
    for k, v in {"SEED_PROVIDER_ORDER": "deepinfra/fp8", "SEED_QUANTIZATIONS": "fp8",
                 "SEED_BASE_URL": OR}.items():  # fmt: skip
        monkeypatch.setenv(k, v)
    with pytest.raises(SystemExit, match="requires --manifest"):
        harness.main(["--mode", "primary", "--out", str(env / "r")])
    assert not (env / "r").exists()


def test_print_run_settings_matches_what_verify_compares(env, capsys):
    with pytest.raises(SystemExit) as e:
        harness.main(["--provider", "mock", "--out", str(env / "r"), "--print-run-settings"])
    assert e.value.code == 0
    printed = json.loads(capsys.readouterr().out)
    assert set(printed) == {*prereg.RUN_SETTING_KEYS, "benchmark"}
    assert printed["versions"] == harness.VERSIONS and not (env / "r").exists()
