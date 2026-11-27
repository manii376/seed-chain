import asyncio

import httpx
import pytest

from seed_chain import provider as prov
from seed_chain.config import ModelConfig, Settings
from seed_chain.mock import MockProvider
from seed_chain.pipeline import Pipeline
from seed_chain.provider import OpenAICompatibleProvider, Runner


def make_settings(**kw) -> Settings:
    return Settings(model=ModelConfig(provider="mock", model="mock"), db_path=":memory:", **kw)


@pytest.fixture
def settings():
    return make_settings()


@pytest.fixture
def solve():
    """solve(prompt="...", handlers=None, ablations=(), provider=None, max_calls=300, **settings)
    -> (result, provider)."""

    def run(prompt="Plan the batches.", handlers=None, ablations=(), provider=None,
            max_calls=300, **kw):  # fmt: skip
        s = make_settings(**kw)
        p = provider or MockProvider(handlers)
        pipe = Pipeline(Runner(p, s.model, max_calls=max_calls), s, ablations=set(ablations))
        return asyncio.run(pipe.solve(prompt)), p

    return run


@pytest.fixture
def provider(monkeypatch):
    """provider(handler, base_url=..., **cfg): the real OpenAI-compatible adapter over an httpx
    mock transport (no network)."""

    def make(handler, base_url="http://x.test/v1", **cfg):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(prov.httpx, "AsyncClient", lambda **kw: client)  # skips SSL setup
        return OpenAICompatibleProvider(ModelConfig(base_url=base_url, **cfg), max_retries=0)

    return make
