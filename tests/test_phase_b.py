"""Phase B (MP22): per-agent verifier model, call identity metadata, and end-to-end failure
handling through the real OpenAI-compatible adapter.

MOCK EVIDENCE ONLY. Every test here runs offline: the network is an httpx.MockTransport and the
model replies are the mock provider's canned outputs. Real-model runs are in
tests/test_live_ollama.py (environment-gated) and docs/PHASE_B_REAL_MODEL_VALIDATION.md."""

import asyncio
import contextvars
import json

import httpx
import pytest
from conftest import make_settings

from seed_chain import mock
from seed_chain import provider as prov
from seed_chain.config import ModelConfig, load_settings
from seed_chain.mock import MockProvider
from seed_chain.pipeline import Pipeline
from seed_chain.provider import OpenAICompatibleProvider, Runner
from seed_chain.server import JobService
from seed_chain.store import Store

PROMPT = "Plan the batches."
_current: contextvars.ContextVar = contextvars.ContextVar("req")


def trail(r):
    return {c["id"]: c for c in r["claim_trail"]}


def invariant(r):
    """The Phase A promise: only approved claims are written; never the draft."""
    assert r["fallback"] is None
    t = trail(r)
    fa = r["final_answer"]
    if fa is None:
        assert r["outcome"]["team"] == "unavailable"
        assert r["baseline_answer"] is None or r["baseline_answer"] not in r["final_text"]
        return
    for s in fa["answer"]:
        assert s["claims"] and all(t[c]["status"] == "accepted" for c in s["claims"])
    for s in fa["assumptions_section"]:
        assert s["claims"] and all(
            t[c]["status"] in ("accepted", "assumption") for c in s["claims"]
        )


# ================================================================ per-agent verifier model


class Tagged(MockProvider):
    """A mock provider whose replies name a model, like a real server."""

    def __init__(self, name, handlers=None):
        super().__init__(handlers)
        self.name = name

    async def complete(self, req):
        c = await super().complete(req)
        c.response_model = self.name
        return c


def team_and_verifier(max_calls=300):
    team, ver = Tagged("team-model"), Tagged("verifier-model")
    s = make_settings()
    vcfg = ModelConfig(provider="mock", model="verifier-model")
    runner = Runner(team, ModelConfig(provider="mock", model="team-model"), max_calls=max_calls,
                    overrides={"blind_verifier": (ver, vcfg)})  # fmt: skip
    r = asyncio.run(Pipeline(runner, s).solve(PROMPT))
    return r, team, ver, runner


def test_blind_verifier_runs_on_its_own_model_and_shares_the_job_budget():
    r, team, ver, runner = team_and_verifier()
    assert {q.name for q in ver.requests} == {"blind_verifier"}
    assert "blind_verifier" not in {q.name for q in team.requests}
    log = r["usage"]["call_log"]
    for c in log:
        if c["agent"] == "blind_verifier":
            assert (c["model"], c["response_model"], c["provider"]) == (
                "verifier-model", "verifier-model", "mock")  # fmt: skip
        else:
            assert (c["model"], c["response_model"]) == ("team-model", "team-model")
            assert "provider" not in c  # the team's provider is usage.provider
    assert runner.usage.provider_request_attempts == len(team.requests) + len(ver.requests)
    invariant(r)


def test_verify_events_link_to_the_verifiers_call_and_flag_model_independence():
    r, team, ver, _ = team_and_verifier()
    by_id = {c["logical_call_id"]: c for c in r["usage"]["call_log"]}
    seen = 0
    for c in r["claim_trail"]:
        for e in c["events"]:
            if e["stage"] == "verify" and "blind_answer" in e:
                v = e["verifier"]
                call = by_id[v["call"]]
                assert call["agent"] == "blind_verifier" and call["outcome"] == "ok"
                assert call["response_model"] == "verifier-model"
                assert v["same_model_as_author"] is False
                seen += 1
    assert seen >= 5
    # what the verifier could see: exactly the five claim-free inputs, every time
    assert {frozenset(q.variables) for q in ver.requests} == {
        frozenset({"answer_type", "claim_id", "prompt", "question", "tool_results"})
    }
    texts = {v["text"] for c in r["claim_trail"] for v in c["versions"]}
    assert not any(t in str(q.variables) for q in ver.requests for t in texts)


def test_same_model_verification_is_labelled_as_such():
    s = make_settings()
    one = ModelConfig(provider="mock", model="one-model")  # requested = the model replies name
    r = asyncio.run(Pipeline(Runner(Tagged("one-model"), one), s).solve(PROMPT))
    flags = [e["verifier"]["same_model_as_author"] for c in r["claim_trail"]
             for e in c["events"] if e["stage"] == "verify" and "verifier" in e]  # fmt: skip
    assert flags and all(flags)


def test_revised_claims_say_an_earlier_verifier_answer_reached_the_reviser():
    r, *_ = team_and_verifier()
    revised = [c for c in r["claim_trail"] if c["revisions"]]
    assert revised
    for c in revised:
        verifies = [e for e in c["events"] if e["stage"] == "verify" and "verifier" in e]
        assert verifies[0]["verifier"]["prior_answer_reached_reviser"] is False
        assert verifies[-1]["verifier"]["prior_answer_reached_reviser"] is True


def test_call_records_carry_a_start_time():
    r, *_ = team_and_verifier()
    assert all(c["started_at"].endswith("+00:00") for c in r["usage"]["call_log"])


def test_estimated_cost_is_unknown_when_another_model_answered():
    team = ModelConfig(provider="mock", model="team-model", price_in_per_mtok=1.0,
                       price_out_per_mtok=1.0)  # fmt: skip
    runner = Runner(Tagged("team-model"), team,
                    overrides={"blind_verifier": (Tagged("v"), ModelConfig(provider="mock",
                                                                           model="v"))})  # fmt: skip
    s = make_settings()
    r = asyncio.run(Pipeline(runner, s).solve(PROMPT))
    assert r["usage"]["estimated_cost_usd"] is None  # never priced at the team model's rates


def test_settings_read_the_verifier_model_and_never_reuse_a_key_on_another_endpoint(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)  # no repository .env
    for k in [k for k in __import__("os").environ if k.startswith("SEED_")]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("SEED_PROVIDER", "openai")
    monkeypatch.setenv("SEED_BASE_URL", "http://team.test/v1")
    monkeypatch.setenv("SEED_API_KEY", "team-key-not-for-others")
    monkeypatch.setenv("SEED_MODEL", "team-model")
    assert load_settings().verifier_model is None
    monkeypatch.setenv("SEED_VERIFIER_MODEL", "verifier-model")
    v = load_settings().verifier_model
    assert (v.model, v.base_url) == ("verifier-model", "http://team.test/v1")
    monkeypatch.setenv("SEED_VERIFIER_BASE_URL", "http://other.test/v1")
    v = load_settings().verifier_model
    assert v.base_url == "http://other.test/v1" and v.api_key.get_secret_value() == ""


def test_job_service_wires_the_verifier_provider():
    s = make_settings()
    s.verifier_model = ModelConfig(provider="mock", model="verifier-model")
    svc = JobService(s, provider=MockProvider(), store=Store(":memory:"), verifier=MockProvider())
    runner = svc._pipeline("job-v").r
    assert set(runner.overrides) == {"blind_verifier"}
    assert runner.overrides["blind_verifier"][1].model == "verifier-model"
    assert JobService(make_settings(), provider=MockProvider(),
                      store=Store(":memory:"))._pipeline("j").r.overrides == {}  # fmt: skip


# ================================================================ end to end through the adapter


class ViaHTTP(OpenAICompatibleProvider):
    """The real adapter; the network is a MockTransport that answers each request with the mock
    provider's output for that agent, unless `fail` says otherwise."""

    def __init__(self, fail=None, model="served-model", usage=True, max_retries=1):
        super().__init__(ModelConfig(provider="openai", base_url="http://x.test/v1",
                                     model="served-model", timeout_s=5), max_retries=max_retries)  # fmt: skip
        self.fail, self.model_name, self.usage = dict(fail or {}), model, usage
        self.sent: list[str] = []
        self._client = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))

    async def complete(self, req):
        token = _current.set(req)
        try:
            return await super().complete(req)
        finally:
            _current.reset(token)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        req = _current.get()
        self.sent.append(req.name)
        if req.name in self.fail:
            return self.fail[req.name](request)
        out = mock.DEFAULT_HANDLERS[req.name](req.variables)
        return reply(out if isinstance(out, str) else json.dumps(out), self.model_name, self.usage)


def reply(content, model="served-model", usage=True, finish="stop"):
    body = {"model": model,
            "choices": [{"message": {"role": "assistant", "content": content},
                         "finish_reason": finish}]}  # fmt: skip
    if usage:
        body["usage"] = {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}
    return httpx.Response(200, json=body)


def solve_via(p, max_calls=300):
    s = make_settings()
    runner = Runner(p, p.cfg, max_calls=max_calls)
    return asyncio.run(Pipeline(runner, s).solve(PROMPT)), runner


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch):
    real = asyncio.sleep

    async def instant(_):  # no retry backoff, but still yield to the event loop
        await real(0)

    monkeypatch.setattr(prov.asyncio, "sleep", instant)  # prov.asyncio is asyncio itself


def test_e2e_healthy_run_through_the_adapter_records_identity_and_usage():
    r, runner = solve_via(ViaHTTP())
    assert r["outcome"]["team"] == "completed"
    log = r["usage"]["call_log"]
    assert all(c["response_model"] == "served-model" and c["total_tokens"] == 18 for c in log)
    assert r["usage"]["calls_without_usage"] == 0 and r["usage"]["estimated_cost_usd"] is None
    invariant(r)


def test_e2e_provider_unavailable_fails_the_job_honestly():
    def refused(request):
        raise httpx.ConnectError("connection refused")

    with pytest.raises(prov.ProviderError):  # the draft itself cannot be produced
        solve_via(ViaHTTP(fail={"generalist_answer": refused, "lead_planner": refused}))


def test_e2e_timeouts_in_verification_never_approve_the_claim():
    def slow(request):
        raise httpx.ReadTimeout("read timed out")

    p = ViaHTTP(fail={"blind_verifier": slow})
    r, _ = solve_via(p)
    assert p.sent.count("blind_verifier") >= 2  # the verifier really was asked (and timed out)
    assert not any(
        c["status"] == "accepted" and c["claim"]["evidence"]["type"] != "calculation"
        for c in r["claim_trail"]
    )  # fmt: skip  (only recomputed numbers survive)
    assert r["usage"]["calls_without_usage"] > 0  # a timed-out request: usage unknown, not 0
    invariant(r)


def test_e2e_rate_limit_is_retried_then_reported():
    def limited(request):
        return httpx.Response(429, headers={"Retry-After": "1"}, json={"error": "rate"})

    p = ViaHTTP(fail={"comparer": limited})
    r, _ = solve_via(p)
    assert p.sent.count("comparer") >= 2  # retried (max_retries=1), then given up
    errs = [c for c in r["usage"]["call_log"] if c["agent"] == "comparer"]
    assert errs and all(c["outcome"] == "provider_error" and "429" in c["error"] for c in errs)
    invariant(r)


@pytest.mark.parametrize("bad", [
    lambda request: httpx.Response(200, content=b"<html>gateway</html>"),   # malformed body
    lambda request: reply(""),                                             # empty content
    lambda request: reply("I think the answer is probably fine."),          # not JSON
    lambda request: reply('{"answer": [], "assumptions_section": 3}'),      # wrong schema
])  # fmt: skip
def test_e2e_bad_writer_output_never_reaches_the_answer(bad):
    r, _ = solve_via(ViaHTTP(fail={"closed_book_writer": bad}))
    assert r["stages"]["write"]["status"] == "failed"
    t = trail(r)
    for s in r["final_answer"]["answer"]:  # the claim-per-sentence writer, then the leak check
        assert s["sentence"] == t[s["claims"][0]]["claim"]["text"]
    invariant(r)


def test_e2e_missing_usage_is_unknown_never_zero():
    r, _ = solve_via(ViaHTTP(usage=False))
    u = r["usage"]
    assert u["calls_without_usage"] == len(u["call_log"])
    assert all(c["total_tokens"] is None for c in u["call_log"])
    assert u["reported_cost_complete"] is False and u["reported_cost_usd"] is None


def test_e2e_substituted_model_is_refused_not_recorded_as_the_requested_one():
    # every reply names another model: the very first calls (draft, planner) are refused, so
    # the job fails rather than run on a model nobody asked for
    with pytest.raises(prov.ModelMismatch, match="requested model 'served-model' but the reply "
                       "names 'some-other-model'"):  # fmt: skip
        solve_via(ViaHTTP(model="some-other-model"))

    # only the blind verifier's replies are substituted: none of its verdicts is used
    def other(request):
        out = {"claim_id": "C1", "answer": "yes", "basis": "reasoning", "confidence": "high"}
        return reply(json.dumps(out), model="some-other-model")

    r, _ = solve_via(ViaHTTP(fail={"blind_verifier": other}))
    bv = [c for c in r["usage"]["call_log"] if c["agent"] == "blind_verifier"]
    assert bv and all(c["failure"] == "model_mismatch" and c["outcome"] == "provider_error"
                      and c["response_model"] == "some-other-model" for c in bv)  # fmt: skip
    assert not any(c["status"] == "accepted" and c["claim"]["evidence"]["type"] != "calculation"
                   for c in r["claim_trail"])  # fmt: skip
    invariant(r)


def test_e2e_budget_exhaustion_stops_with_only_approved_claims():
    full, runner = solve_via(ViaHTTP())
    n = runner.usage.provider_request_attempts
    for cap in (n // 2, n - 3):
        r, rr = solve_via(ViaHTTP(), max_calls=cap)
        assert rr.usage.provider_request_attempts <= cap
        assert r["outcome"]["team"] in ("partial", "unavailable") and r["stopped"]
        invariant(r)


# ================================================================ review fixes (MP22) [MOCK]


def test_review_m1_flag_is_set_only_when_a_verifier_answer_reached_the_reviser():
    # a claim whose question always leaks is revised without any verifier answer in its feedback
    def leaky(v):
        c = _load_claim(v)
        return {"claim_id": c["id"], "question": c["text"], "answer_type": "short_text"}

    s = make_settings()
    p = Tagged("m", {"question_writer": leaky})
    r = asyncio.run(Pipeline(Runner(p, s.model), s).solve(PROMPT))
    revised = [c for c in r["claim_trail"] if c["revisions"]]
    assert revised
    for c in revised:
        fb = [e["feedback"] for e in c["events"] if e["stage"] == "revision" and "feedback" in e]
        assert fb and all(f["independent_answer"] is None for f in fb)
    flags = [e["verifier"]["prior_answer_reached_reviser"] for c in r["claim_trail"]
             for e in c["events"] if e["stage"] == "verify" and "verifier" in e]  # fmt: skip
    assert not any(flags)  # no blind answer ever existed, so none reached a reviser


def _load_claim(v):
    from seed_chain.mock import _load

    return _load(v["claim_json"])


def test_review_l1_same_model_is_unknown_when_the_reply_names_no_model():
    s = make_settings()  # the plain mock provider names no model in its replies
    r = asyncio.run(Pipeline(Runner(MockProvider(), s.model), s).solve(PROMPT))
    flags = {e["verifier"]["same_model_as_author"] for c in r["claim_trail"]
             for e in c["events"] if e["stage"] == "verify" and "verifier" in e}  # fmt: skip
    assert flags == {None}


def test_review_l1_ollama_latest_tag_is_the_same_model():
    from seed_chain.provider import model_matches

    assert model_matches("qwen3:4b", "qwen3:4b", ollama=True)
    assert model_matches("llama3.2", "llama3.2:latest", ollama=True)


def test_review_m2_preflight_checks_the_verifier(tmp_path, monkeypatch):
    from seed_chain import preflight

    monkeypatch.chdir(tmp_path)
    for k in [k for k in __import__("os").environ if k.startswith("SEED_")]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("SEED_PROVIDER", "mock")
    monkeypatch.setenv("SEED_VERIFIER_MODEL", "verifier-model")
    monkeypatch.setenv("SEED_VERIFIER_PROVIDER", "openai")
    monkeypatch.setenv("SEED_VERIFIER_BASE_URL", "http://localhost:11434/v1")
    rep = preflight.check(production=False)
    assert any("verifier" in line and "verifier-model" in line for line in rep.lines)
    prod = preflight.check(production=True)  # a local, plain-http verifier is refused
    assert any("SEED_VERIFIER_" in e or "verifier" in e for e in prod.errors), prod.errors


def test_review_m3_verifier_never_inherits_openrouter_pins(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in [k for k in __import__("os").environ if k.startswith("SEED_")]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("SEED_PROVIDER", "openai")
    monkeypatch.setenv("SEED_BASE_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("SEED_MODEL", "qwen/qwen3-14b")
    monkeypatch.setenv("SEED_PROVIDER_ORDER", "deepinfra/fp8")
    monkeypatch.setenv("SEED_QUANTIZATIONS", "fp8")
    monkeypatch.setenv("SEED_REASONING", "low")
    monkeypatch.setenv("SEED_VERIFIER_MODEL", "google/gemini-3.8-flash")
    s = load_settings()
    assert s.model.provider_order == ["deepinfra/fp8"]
    v = s.verifier_model
    assert (v.provider_order, v.quantizations, v.reasoning) == ([], [], "off")
    monkeypatch.setenv("SEED_VERIFIER_PROVIDER_ORDER", "google-ai-studio")
    assert load_settings().verifier_model.provider_order == ["google-ai-studio"]


def test_review_l6_override_provider_must_match_its_config():
    good = ModelConfig(provider="openai", base_url="http://v.test/v1", model="v")
    bad = ModelConfig(provider="openai", base_url="http://v.test/v1", model="other")
    s = make_settings()
    with pytest.raises(ValueError):
        Runner(MockProvider(), s.model, overrides={"blind_verifier": (
            OpenAICompatibleProvider(good), bad)})  # fmt: skip


def test_review_t1_override_through_the_real_adapter_keeps_key_and_identity_apart():
    """Team and verifier on two endpoints. The team's key never reaches the verifier endpoint,
    and the verifier's reply is checked against the verifier's own model."""
    seen = {"team_auth": set(), "verifier_auth": set()}

    def make(model, url, key, side, served=None):
        cfg = ModelConfig(provider="openai", base_url=url, model=model, api_key=key, timeout_s=5)
        p = ViaHTTP.__new__(ViaHTTP)
        OpenAICompatibleProvider.__init__(p, cfg, max_retries=0)
        p.fail, p.model_name, p.usage, p.sent = {}, served or model, True, []

        def handle(request):
            seen[side].add(request.headers.get("authorization"))
            return ViaHTTP._handle(p, request)

        p._client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        return p

    team = make("team-model", "http://team.test/v1", "team-secret", "team_auth")
    ver = make("verifier-model", "http://verifier.test/v1", "", "verifier_auth")
    s = make_settings()
    runner = Runner(team, team.cfg, overrides={"blind_verifier": (ver, ver.cfg)})
    r = asyncio.run(Pipeline(runner, s).solve(PROMPT))
    assert seen["team_auth"] == {"Bearer team-secret"}
    assert (
        seen["verifier_auth"] <= {None, "Bearer "}
        and "Bearer team-secret" not in seen["verifier_auth"]
    )
    bv = [c for c in r["usage"]["call_log"] if c["agent"] == "blind_verifier"]
    assert bv and all(c["response_model"] == "verifier-model" and c["outcome"] == "ok" for c in bv)
    assert "team-secret" not in json.dumps(r)

    # the verifier endpoint substitutes a model: refused against the VERIFIER's config
    ver2 = make("verifier-model", "http://verifier.test/v1", "", "verifier_auth", served="evil")
    runner = Runner(team, team.cfg, overrides={"blind_verifier": (ver2, ver2.cfg)})
    r = asyncio.run(Pipeline(runner, s).solve(PROMPT))
    bv = [c for c in r["usage"]["call_log"] if c["agent"] == "blind_verifier"]
    assert bv and all(c["failure"] == "model_mismatch" for c in bv)
    assert all("verifier-model" in c["error"] and "evil" in c["error"] for c in bv)


def test_review_t5_estimated_cost_is_a_number_when_one_priced_model_answered():
    priced = ModelConfig(provider="mock", model="team-model", price_in_per_mtok=1.0,
                         price_out_per_mtok=2.0)  # fmt: skip
    s = make_settings()
    r = asyncio.run(Pipeline(Runner(Tagged("team-model"), priced), s).solve(PROMPT))
    assert isinstance(r["usage"]["estimated_cost_usd"], float) and r["usage"][
        "estimated_cost_usd"] > 0  # fmt: skip


def test_review_m4_live_smoke_reassembles_a_bounded_trace():
    import importlib.util
    import pathlib

    spec = importlib.util.spec_from_file_location(
        "live_smoke", pathlib.Path(__file__).parents[1] / "scripts" / "live_smoke.py")  # fmt: skip
    live = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(live)
    svc = JobService(make_settings(max_trace_bytes=3000), provider=MockProvider(),
                     store=Store(":memory:"))  # fmt: skip

    class Result:
        def __init__(self, data):
            self.is_error, self.structured_content, self.content = False, data, None

    class FakeClient:  # what the MCP client returns, served by the in-process JobService
        async def call_tool(self, tool, args, read_timeout_seconds=None):
            return Result(svc.trace(args["job_id"], args.get("section"), args.get("page", 1)))

    async def go():
        env = await svc.start("solve", PROMPT)
        while not svc.store.get(env["job_id"])["done"]:
            await asyncio.sleep(0.01)
        view = svc.trace(env["job_id"])
        assert view["truncated"]["omitted_sections"]
        return await live.full_trace(FakeClient(), json.loads(json.dumps(view))), env["job_id"]

    job, jid = asyncio.run(go())
    full = svc.store.get(jid)
    assert job["result"]["claim_trail"] == full["result"]["claim_trail"]
    assert job["result"]["usage"]["call_log"] == full["result"]["usage"]["call_log"]
    assert job["events"] == full["events"] and "truncated" not in job
    s = live.summarise("factual", job)
    assert s["calls"] == len(full["result"]["usage"]["call_log"])


# ================================================================ MP22.1 corrective review fixes

OLLAMA = "http://localhost:11434/v1"
HOSTED = "https://openrouter.ai/api/v1"


def _cfg(model, url=HOSTED, **kw):
    return ModelConfig(provider="openai", base_url=url, model=model, **kw)


# ---- finding 1: each side's model name is read under its own endpoint's rules


def test_mp221_same_model_both_ollama():
    team = _cfg("llama3.2", OLLAMA)
    one, other = _cfg("qwen3:4b", OLLAMA), _cfg("qwen3:4b", "http://gpu-box:11434/v1")
    assert prov.same_model(team, one, "llama3.2:latest") is True  # Ollama: name == name:latest
    assert prov.same_model(team, one, "qwen3:4b") is False  # one server: different models
    assert prov.same_model(team, other, "llama3.2:latest") is True
    assert prov.same_model(team, other, "qwen3:4b") is None  # names are per-server aliases


def test_mp221_same_model_team_hosted_verifier_ollama_is_unknown():
    team, ver = _cfg("qwen/qwen3-14b"), _cfg("qwen3:14b", OLLAMA)
    assert prov.same_model(team, ver, "qwen3:14b") is None  # different naming schemes
    assert prov.same_model(team, ver, "qwen/qwen3-14b:latest") is None  # no alias on hosted


def test_mp221_same_model_team_ollama_verifier_hosted_is_unknown():
    team, ver = _cfg("llama3.2", OLLAMA), _cfg("llama3.2")
    # the old code applied the team's Ollama rule to the hosted reply and answered True
    assert prov.same_model(team, ver, "llama3.2:latest") is None
    assert prov.same_model(team, ver, "llama3.2") is None


def test_mp221_same_model_missing_reported_identity_is_unknown():
    for team, ver in [(_cfg("a", OLLAMA), _cfg("b", OLLAMA)), (_cfg("a"), _cfg("b")),
                      (_cfg("a"), _cfg("a", OLLAMA))]:  # fmt: skip
        assert prov.same_model(team, ver, None) is None


def test_mp221_same_model_hosted_endpoints():
    team = _cfg("qwen/qwen3-14b")
    assert prov.same_model(team, team, "qwen/qwen3-14b-04-28") is True  # dated snapshot
    assert prov.same_model(team, team, "google/gemini-3.8-flash") is False  # one endpoint
    other = _cfg("google/gemini-3.8-flash", "https://api.other.test/v1")
    assert prov.same_model(team, other, "google/gemini-3.8-flash") is None  # ids differ per host
    assert prov.same_model(team, _cfg("x", "https://api.other.test/v1"), "qwen/qwen3-14b") is True


def test_mp221_pipeline_reads_the_verifier_under_the_verifiers_config():
    s = make_settings()
    team_cfg = ModelConfig(provider="mock", base_url=OLLAMA, model="llama3.2")
    ver_cfg = ModelConfig(provider="mock", base_url=HOSTED, model="llama3.2")
    runner = Runner(Tagged("llama3.2:latest"), team_cfg,
                    overrides={"blind_verifier": (Tagged("llama3.2:latest"), ver_cfg)})  # fmt: skip
    r = asyncio.run(Pipeline(runner, s).solve(PROMPT))
    flags = {e["verifier"]["same_model_as_author"] for c in r["claim_trail"]
             for e in c["events"] if e["stage"] == "verify" and "verifier" in e}  # fmt: skip
    assert flags == {None}  # Ollama team, hosted verifier: not comparable, never True


# ---- finding 2: the provider's own config and the runner's config must be the same config


def _override(p, c):
    return Runner(MockProvider(), make_settings().model, overrides={"blind_verifier": (p, c)})


def test_mp221_matching_provider_config_pair_is_accepted():
    c = _cfg("v", "http://v.test/v1", api_key="k")
    assert _override(OpenAICompatibleProvider(c), c.model_copy(deep=True)).overrides
    assert _override(MockProvider(), c).overrides  # a mock has no transport config to compare


def test_mp221_different_model_is_refused():
    with pytest.raises(ValueError, match="model"):
        _override(OpenAICompatibleProvider(_cfg("v")), _cfg("other"))


def test_mp221_same_model_different_base_url_is_refused():
    with pytest.raises(ValueError, match="base_url"):
        _override(OpenAICompatibleProvider(_cfg("v", "http://a.test/v1")),
                  _cfg("v", "http://b.test/v1"))  # fmt: skip


def test_mp221_same_model_incompatible_config_is_refused_without_leaking_secrets():
    p = OpenAICompatibleProvider(_cfg("v", api_key="sk-transport-secret"))
    with pytest.raises(ValueError) as e:
        _override(p, _cfg("v", api_key="sk-recorded-secret"))
    assert "api_key" in str(e.value) and "secret" not in str(e.value)
    for field, val in [("provider", "mock"), ("provider_order", ["other/fp8"]),
                       ("timeout_s", 1.0), ("price_in_per_mtok", 9.0)]:  # fmt: skip
        with pytest.raises(ValueError, match=field):
            _override(
                OpenAICompatibleProvider(_cfg("v")), _cfg("v").model_copy(update={field: val})
            )


# ---- finding 3: each call priced at its own config's prices, or unknown

TEAM_PRICED = ModelConfig(provider="mock", model="team-model", price_in_per_mtok=1.0,
                          price_out_per_mtok=2.0)  # fmt: skip


def _priced_run(ver_cfg, ver=None):
    over = {"blind_verifier": (ver or Tagged(ver_cfg.model), ver_cfg)} if ver_cfg else None
    runner = Runner(Tagged("team-model"), TEAM_PRICED, overrides=over)
    asyncio.run(Pipeline(runner, make_settings()).solve(PROMPT))
    return runner


def test_mp221_cost_all_calls_on_one_priced_config():
    for over in (None, TEAM_PRICED.model_copy(deep=True)):  # an override equal to the team's
        r = _priced_run(over)
        u = r.usage
        assert u.prompt_tokens > 0 and u.calls_without_usage == 0
        assert r.cost_usd() == pytest.approx((u.prompt_tokens + 2 * u.completion_tokens) / 1e6)


def test_mp221_cost_same_model_different_endpoint_is_unknown():
    ver = ModelConfig(provider="mock", base_url="http://elsewhere.test/v1", model="team-model")
    assert _priced_run(ver).cost_usd() is None  # the team's prices are not the other endpoint's


def test_mp221_cost_different_model_is_unknown():
    assert _priced_run(ModelConfig(provider="mock", model="v")).cost_usd() is None


def test_mp221_cost_missing_token_usage_is_unknown_not_zero():
    class NoUsage(Tagged):
        async def complete(self, req):
            c = await super().complete(req)
            c.usage_reported = False
            return c

    priced = ModelConfig(provider="mock", model="v", price_in_per_mtok=1.0, price_out_per_mtok=1.0)
    r = _priced_run(priced, ver=NoUsage("v"))
    assert r.usage.calls_without_usage > 0 and r.cost_usd() is None


def test_mp221_cost_separate_verifier_pricing():
    ver = ModelConfig(provider="mock", model="v", price_in_per_mtok=10.0, price_out_per_mtok=20.0)
    r = _priced_run(ver)
    bv = [c["agent"] == "blind_verifier" for c in r.usage.call_log]
    want = sum(c["prompt_tokens"] * (10.0 if v else 1.0) + c["completion_tokens"] * (20.0 if v else 2.0)
               for c, v in zip(r.usage.call_log, bv, strict=True)) / 1e6  # fmt: skip
    assert any(bv) and want > 0 and r.cost_usd() == pytest.approx(want)


def test_mp221_verifier_never_inherits_team_prices(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for k in [k for k in __import__("os").environ if k.startswith("SEED_")]:
        monkeypatch.delenv(k)
    monkeypatch.setenv("SEED_PRICE_IN_PER_MTOK", "1")
    monkeypatch.setenv("SEED_PRICE_OUT_PER_MTOK", "2")
    monkeypatch.setenv("SEED_VERIFIER_MODEL", "verifier-model")
    v = load_settings().verifier_model
    assert (v.price_in_per_mtok, v.price_out_per_mtok) == (None, None)
    monkeypatch.setenv("SEED_VERIFIER_PRICE_IN_PER_MTOK", "3")
    monkeypatch.setenv("SEED_VERIFIER_PRICE_OUT_PER_MTOK", "4")
    v = load_settings().verifier_model
    assert (v.price_in_per_mtok, v.price_out_per_mtok) == (3.0, 4.0)


# ---- lifecycle and injection


def test_mp221_job_service_closes_the_clients_it_built():
    s = make_settings()
    s.model = _cfg("team-model", "http://team.test/v1")
    s.verifier_model = _cfg("verifier-model", "http://verifier.test/v1")
    svc = JobService(s, store=Store(":memory:"))
    assert isinstance(svc.verifier, OpenAICompatibleProvider)
    asyncio.run(svc.aclose())
    assert svc.provider._client.is_closed and svc.verifier._client.is_closed


def test_mp221_injected_mock_never_builds_a_real_verifier():
    s = make_settings()
    s.verifier_model = _cfg("verifier-model", "https://api.hosted.test/v1", api_key="k")
    svc = JobService(s, provider=MockProvider(), store=Store(":memory:"))
    assert svc.verifier is None and svc._pipeline("j").r.overrides == {}
    with pytest.raises(ValueError, match="verifier_model"):
        JobService(make_settings(), provider=MockProvider(), store=Store(":memory:"),
                   verifier=MockProvider())  # fmt: skip


def test_mp221_malformed_then_good_reply_leaves_usage_unknown():
    replies = iter([httpx.Response(200, content=b"not json"), httpx.Response(200, json={
        "model": "m", "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 5, "completion_tokens": 1}})])  # fmt: skip
    p = OpenAICompatibleProvider(_cfg("m", "http://x.test/v1"), max_retries=1)
    p._client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: next(replies)))
    c = asyncio.run(p.complete(prov.LLMRequest("t", "s", "u", 0.0, 10)))
    assert c.text == "ok" and c.usage_reported is False and c.cost is None  # attempt 1 billed?


def test_mp221_cost_capped_unsent_call_is_priced_at_zero_and_verifier_at_own_rates():
    ver = ModelConfig(provider="mock", base_url="http://elsewhere.test/v1", model="team-model",
                      price_in_per_mtok=5.0, price_out_per_mtok=5.0)  # fmt: skip
    r = _priced_run(ver)
    log_ = r.usage.call_log
    want = sum(c["prompt_tokens"] * (5.0 if c["agent"] == "blind_verifier" else 1.0)
               + c["completion_tokens"] * (5.0 if c["agent"] == "blind_verifier" else 2.0)
               for c in log_) / 1e6  # fmt: skip
    assert r.cost_usd() == pytest.approx(want)
    log_.append({"agent": "writer", "prompt_tokens": None, "completion_tokens": None})
    assert r.cost_usd() == pytest.approx(want)  # capped before sending: nothing billed
