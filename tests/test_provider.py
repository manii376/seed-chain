import asyncio

import httpx
import pytest
from pydantic import SecretStr

from seed_chain import provider as prov
from seed_chain.config import ModelConfig
from seed_chain.contracts import Comparison
from seed_chain.mock import MockProvider
from seed_chain.provider import (
    BudgetExceeded,
    LLMRequest,
    OpenAICompatibleProvider,
    ProviderError,
    Runner,
    extract_json,
)

MOCK = ModelConfig(provider="mock", model="mock")
VARS = {"claim_json": "{}", "verifier_json": "{}"}
KEY = "sk-test-SECRET-123456"


def test_extract_json_fences_and_prose():
    assert extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json('Sure! Here it is: {"a": {"b": 2}} hope this helps') == {"a": {"b": 2}}
    assert extract_json('```\nnot json\n``` then {"c": 3}') == {"c": 3}
    with pytest.raises(ValueError):
        extract_json("no json here")


def test_json_repair_retry_is_bounded():
    p = MockProvider({"comparer": lambda v: "garbage"})
    r = Runner(p, MOCK, max_retries=2)
    with pytest.raises(ProviderError):
        asyncio.run(r.json("comparer", VARS, Comparison))
    assert len(p.requests) == 3
    assert "previous reply was invalid" in p.requests[1].user


def test_json_repair_succeeds_on_retry():
    replies = iter(["oops", {"claim_id": "C1", "verdict": "agree", "reason": "r"}])
    p = MockProvider({"comparer": lambda v: next(replies)})
    out = asyncio.run(Runner(p, MOCK).json("comparer", VARS, Comparison))
    assert out.verdict == "agree" and len(p.requests) == 2


def test_budget_exceeded():
    r = Runner(MockProvider(), MOCK, max_calls=1)
    asyncio.run(r.text("generalist_answer", {"prompt": "x"}))
    with pytest.raises(BudgetExceeded):
        asyncio.run(r.text("generalist_answer", {"prompt": "x"}))
    assert r.usage.calls == 1


# ---------------------------------------------------------------- OpenAI-compatible adapter


def _http(handler, monkeypatch, max_retries=2):
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    monkeypatch.setattr(prov.asyncio, "sleep", fake_sleep)
    cfg = ModelConfig(base_url="http://x/v1", api_key=SecretStr(KEY), model="m")
    p = OpenAICompatibleProvider(cfg, max_retries=max_retries)
    p._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    req = LLMRequest(name="comparer", system="s", user="u", temperature=0, max_tokens=5)
    return p, req, sleeps


def test_http_success_parses_usage(monkeypatch):
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "hi"}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 5},
            },
        )

    p, req, _ = _http(handler, monkeypatch)
    c = asyncio.run(p.complete(req))
    assert (c.text, c.prompt_tokens, c.completion_tokens) == ("hi", 3, 5)
    assert seen[0].headers["Authorization"] == f"Bearer {KEY}"
    assert str(seen[0].url) == "http://x/v1/chat/completions"


def test_http_401_not_retried_and_key_not_leaked(monkeypatch):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(401, text=f"bad key {KEY}")

    p, req, _ = _http(handler, monkeypatch)
    with pytest.raises(ProviderError) as e:
        asyncio.run(p.complete(req))
    assert len(calls) == 1
    assert KEY not in str(e.value) and "401" in str(e.value)


def test_http_500_retried_bounded(monkeypatch):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(500)

    p, req, _ = _http(handler, monkeypatch, max_retries=2)
    with pytest.raises(ProviderError):
        asyncio.run(p.complete(req))
    assert len(calls) == 3


def test_transport_error_text_has_no_key(monkeypatch):
    def handler(request):
        raise httpx.ConnectError(f"cannot connect with {KEY}", request=request)

    p, req, _ = _http(handler, monkeypatch, max_retries=1)
    with pytest.raises(ProviderError) as e:
        asyncio.run(p.complete(req))
    assert KEY not in str(e.value)


def test_no_backoff_after_last_attempt(monkeypatch):
    p, req, sleeps = _http(lambda r: httpx.Response(500), monkeypatch, max_retries=2)
    with pytest.raises(ProviderError):
        asyncio.run(p.complete(req))
    assert len(sleeps) == 2
