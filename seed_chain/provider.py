"""Model providers and the bounded call runner used by every runtime agent."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Protocol, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from seed_chain.config import ModelConfig
from seed_chain.models import Usage
from seed_chain.prompts import load_prompt

log = logging.getLogger(__name__)
M = TypeVar("M", bound=BaseModel)


class ProviderError(RuntimeError):
    pass


class BudgetExceeded(RuntimeError):  # deliberately not a ProviderError: never swallowed per step
    pass


@dataclass
class LLMRequest:
    name: str  # runtime prompt name; used for usage accounting and by the mock provider
    system: str
    user: str
    temperature: float
    max_tokens: int
    json_mode: bool = False
    variables: dict[str, str] = field(default_factory=dict)  # only read by MockProvider


@dataclass
class Completion:
    text: str
    prompt_tokens: int = 0
    completion_tokens: int = 0


class Provider(Protocol):
    async def complete(self, req: LLMRequest) -> Completion: ...


class OpenAICompatibleProvider:
    """POST {base_url}/chat/completions. Works with OpenAI, vLLM, Ollama, LM Studio, Together, etc."""

    def __init__(self, cfg: ModelConfig, max_retries: int = 2) -> None:
        self.cfg = cfg
        self.max_retries = max_retries
        self._client = httpx.AsyncClient(timeout=cfg.timeout_s)

    async def complete(self, req: LLMRequest) -> Completion:
        body: dict[str, Any] = {
            "model": self.cfg.model,
            "messages": [
                {"role": "system", "content": req.system},
                {"role": "user", "content": req.user},
            ],
            "temperature": req.temperature,
            "max_tokens": req.max_tokens,
        }
        if req.json_mode and self.cfg.json_mode:
            body["response_format"] = {"type": "json_object"}
        headers = {"Content-Type": "application/json"}
        if key := self.cfg.api_key.get_secret_value():
            headers["Authorization"] = f"Bearer {key}"
        url = self.cfg.base_url.rstrip("/") + "/chat/completions"
        last = "no attempt"
        for attempt in range(self.max_retries + 1):
            try:
                r = await self._client.post(url, json=body, headers=headers)
            except httpx.HTTPError as e:
                last = type(e).__name__
            else:
                if r.status_code == 200:
                    try:
                        data = r.json()
                        usage = data.get("usage") or {}
                        text = data["choices"][0]["message"].get("content") or ""
                        if not isinstance(text, str):
                            raise TypeError("content is not a string")
                        return Completion(
                            text,
                            int(usage.get("prompt_tokens") or 0),
                            int(usage.get("completion_tokens") or 0),
                        )
                    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                        last = "malformed response"
                else:
                    last = f"HTTP {r.status_code}"
                if (
                    r.status_code != 200
                    and r.status_code not in (408, 409, 429)
                    and r.status_code < 500
                ):
                    break  # client error: retrying will not help (and never log the body/key)
            if attempt < self.max_retries:
                await asyncio.sleep(min(2**attempt, 8))
        raise ProviderError(f"{req.name}: provider call failed ({last})")


_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def extract_json(text: str) -> Any:
    """Parse the first JSON object in a model reply (tolerates code fences and leading prose)."""
    candidates = [m.group(1) for m in _FENCE.finditer(text)] + [text]
    for c in candidates:
        start = c.find("{")
        if start < 0:
            continue
        try:
            obj, _ = json.JSONDecoder().raw_decode(c[start:])
            return obj
        except (json.JSONDecodeError, RecursionError):
            continue
    raise ValueError("no JSON object found in model output")


class Runner:
    """Renders runtime prompts, enforces the per-job call budget, validates JSON, tracks usage."""

    def __init__(
        self,
        provider: Provider,
        cfg: ModelConfig,
        max_calls: int = 300,
        max_retries: int = 2,
        concurrency: int = 4,
    ) -> None:
        self._sem = asyncio.Semaphore(max(1, concurrency))
        self.provider = provider
        self.cfg = cfg
        self.max_calls = max_calls
        self.max_retries = max_retries
        self.usage = Usage()

    async def _call(
        self, name: str, variables: dict[str, str], json_mode: bool, extra: str = ""
    ) -> str:
        if self.usage.calls >= self.max_calls:
            raise BudgetExceeded(f"call budget of {self.max_calls} exhausted")
        p = load_prompt(name)
        req = LLMRequest(
            name=name,
            system=p.system,
            user=p.render(variables) + extra,
            temperature=p.temperature if self.cfg.temperature is None else self.cfg.temperature,
            max_tokens=self.cfg.max_tokens,
            json_mode=json_mode,
            variables=variables,
        )
        self.usage.calls += 1
        self.usage.by_agent[name] = self.usage.by_agent.get(name, 0) + 1
        async with self._sem:
            c = await self.provider.complete(req)
        self.usage.prompt_tokens += c.prompt_tokens
        self.usage.completion_tokens += c.completion_tokens
        log.debug("call %s ok (%d+%d tokens)", name, c.prompt_tokens, c.completion_tokens)
        return c.text

    async def text(self, name: str, variables: dict[str, str]) -> str:
        return (await self._call(name, variables, json_mode=False)).strip()

    async def json(self, name: str, variables: dict[str, str], model: type[M]) -> M:
        """Call and validate; on invalid output re-ask with the error, at most max_retries times."""
        extra = ""
        error = ""
        for _ in range(self.max_retries + 1):
            raw = await self._call(name, variables, json_mode=True, extra=extra)
            try:
                return model.model_validate(extract_json(raw))
            except (ValueError, ValidationError) as e:
                error = str(e).splitlines()[0][:300]
                extra = (
                    f"\n\nYour previous reply was invalid: {error}\n"
                    "Return only one valid JSON object matching the output format."
                )
        raise ProviderError(f"{name}: invalid JSON after {self.max_retries + 1} attempts ({error})")

    def cost_usd(self) -> float | None:
        if self.cfg.price_in_per_mtok is None or self.cfg.price_out_per_mtok is None:
            return None
        return (
            self.usage.prompt_tokens * self.cfg.price_in_per_mtok
            + self.usage.completion_tokens * self.cfg.price_out_per_mtok
        ) / 1e6


def make_provider(cfg: ModelConfig, max_retries: int = 2) -> Provider:
    if cfg.provider == "mock":
        from seed_chain.mock import MockProvider

        return MockProvider()
    return OpenAICompatibleProvider(cfg, max_retries=max_retries)
