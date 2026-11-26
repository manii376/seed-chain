import asyncio

import pytest

from seed_chain.config import ModelConfig, Settings
from seed_chain.mock import MockProvider
from seed_chain.pipeline import Pipeline
from seed_chain.provider import Runner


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
