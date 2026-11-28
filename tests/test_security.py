"""Regression tests for the security audit findings (docs/security-review.md)."""

import asyncio
import json
import time

import httpx
import pytest
from conftest import make_settings

from seed_chain import arithmetic
from seed_chain.config import ModelConfig, model_from_env
from seed_chain.contracts import Claim, VerificationQuestion
from seed_chain.pipeline import numeric_check, question_leaks
from seed_chain.provider import LLMRequest, OpenAICompatibleProvider, ProviderError, extract_json


def _claim(text, expr=None, kind="number", etype="calculation"):
    return Claim.model_validate({"id": "C1", "task_id": "T1", "text": text, "kind": kind,
        "evidence": {"type": etype, "detail": "d", "expression": expr, "depends_on": []}})  # fmt: skip


@pytest.mark.parametrize(
    "expr", ["round(1,-999999999)", "round(1, 0.5)", "round(1e309)", "-(10**15*10)", "1e999"]
)
def test_c1_arithmetic_dos_and_overflow_rejected_fast(expr):
    t = time.perf_counter()
    with pytest.raises(arithmetic.ArithmeticError_):
        arithmetic.evaluate(expr)
    assert time.perf_counter() - t < 0.5


def test_functions_are_no_longer_allowed():
    with pytest.raises(arithmetic.ArithmeticError_, match="disallowed characters"):
        arithmetic.evaluate("round(2.345, 2)")


def test_h2b_trivial_expression_cannot_accept_unrelated_numbers():
    c = _claim("The bridge is 2 km long and cost 900 million.", "1+1")
    assert numeric_check(c)[0] == "partial"


def test_h2b_numbers_given_in_prompt_count_as_known():
    c = _claim("15% of 120 is 18.", "120*0.15")
    assert numeric_check(c, "What is 15% of 120?")[0] == "pass"


def test_m4_yes_no_question_restating_claim_is_a_leak():
    c = _claim("Paris is the capital of France.", kind="fact", etype="given")
    q = VerificationQuestion(claim_id="C1", question="Is Paris the capital city of France?",
                             answer_type="yes_no")  # fmt: skip
    assert question_leaks(q, c, "")


def test_m1_deeply_nested_json_is_not_a_crash():
    with pytest.raises(ValueError):
        extract_json("[" * 50000)


@pytest.mark.parametrize(
    "body", [b"not json", b'{"choices": []}', b'{"choices": [{"message": {"content": [1]}}]}']
)
def test_m1_malformed_200_is_provider_error(body):
    prov = OpenAICompatibleProvider(ModelConfig(api_key="sk-secret"), max_retries=0)
    prov._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=body))
    )
    req = LLMRequest(name="comparer", system="s", user="u", temperature=0, max_tokens=5)
    with pytest.raises(ProviderError) as e:
        asyncio.run(prov.complete(req))
    assert "malformed" in str(e.value) and "sk-secret" not in str(e.value)


def test_m1_null_usage_tokens():
    payload = {
        "choices": [{"message": {"content": "hi"}}],
        "usage": {"prompt_tokens": None},
        "model": ModelConfig().model,
    }  # a real OpenRouter reply always names its model
    prov = OpenAICompatibleProvider(ModelConfig(), max_retries=0)
    prov._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=json.dumps(payload)))
    )
    c = asyncio.run(prov.complete(LLMRequest("x", "s", "u", 0, 5)))
    assert c.text == "hi" and c.prompt_tokens == 0


def test_m2_fallback_key_not_sent_to_other_base_url(monkeypatch):
    monkeypatch.setenv("SEED_API_KEY", "sk-main")
    monkeypatch.setenv("SEED_TEAM_BASE_URL", "http://other-vendor/v1")
    monkeypatch.delenv("SEED_TEAM_API_KEY", raising=False)
    main = model_from_env("SEED_")
    team = model_from_env("SEED_TEAM_", fallback=main)
    assert main.api_key.get_secret_value() == "sk-main"
    assert team.api_key.get_secret_value() == ""


def test_m3_queue_is_bounded():
    from seed_chain.mock import MockProvider
    from seed_chain.server import JobService
    from seed_chain.store import Store

    async def run():
        s = make_settings(concurrency=1)
        gate = asyncio.Event()

        async def slow(req):
            await gate.wait()
            return await MockProvider().complete(req)

        prov = MockProvider()
        prov.complete = slow
        svc = JobService(s, provider=prov, store=Store(":memory:"))
        envs = [await svc.start("baseline", "p") for _ in range(6)]
        gate.set()
        await asyncio.gather(*list(svc._tasks))
        return envs

    envs = asyncio.run(run())
    assert sum("job_id" in e for e in envs) == 4
    assert all("busy" in e["error"] for e in envs if "job_id" not in e)
