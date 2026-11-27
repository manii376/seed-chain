"""Model providers and the bounded call runner used by every runtime agent."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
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
    kind = "provider_error"

    def __init__(
        self, message: str, attempts: int | None = None, completion: Completion | None = None
    ) -> None:
        super().__init__(message)
        self.attempts = attempts  # HTTP attempts made, when known
        self.completion = completion  # what a rejected reply reported (usage, model), if any


class IncompleteOutput(ProviderError):
    """The reply had no usable answer: empty, null or missing content, or cut off at max_tokens."""

    kind = "incomplete_output"


class ModelMismatch(ProviderError):
    """The provider did not report, or reported a different, model or pinned provider."""

    kind = "model_mismatch"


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
    seed: int | None = None  # per-call seed (arm C candidates); None: the configured seed


@dataclass
class Completion:
    text: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    usage_reported: bool = True  # False: no counts in the response; the zeros are not measurements
    cached_tokens: int | None = None  # usage.prompt_tokens_details.cached_tokens, when exposed
    reasoning_tokens: int | None = None  # usage.completion_tokens_details.reasoning_tokens
    reasoning_chars: int | None = None  # size of a separate thinking field (never answer text)
    finish_reason: str | None = None
    attempts: int = 1  # HTTP attempts inside the provider
    response_model: str | None = None  # the model id the provider says it used (never substituted)
    cost: float | None = None  # provider-reported charge, summed over every attempt of this call
    response_provider: str | None = None  # OpenRouter: the upstream provider that served it
    routing: dict[str, Any] | None = None  # the routing/reasoning actually sent (None: not sent)


def _count(v: Any) -> int | None:
    """A token count as reported, or None when absent or not a plain non-negative int."""
    return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else None


def _cost(v: Any) -> float | None:
    ok = isinstance(v, int | float) and not isinstance(v, bool) and v >= 0 and v != float("inf")
    return float(v) if ok else None


# Plain-language reasons for status codes (OpenRouter's documented meanings; generic elsewhere).
# Response bodies are never read on error, so nothing the upstream echoes can leak.
HTTP_REASONS = {
    400: "bad request (invalid parameters or an unknown model id)",
    401: "authentication failed: check the API key",
    402: "insufficient credits or the key's credit limit is reached",
    403: "forbidden (permissions, guardrail or moderation)",
    404: "not found: check the base URL and model id",
    408: "the provider timed out",
    429: "rate limited",
    502: "the model is down or returned an invalid response",
    503: "no provider is available for this model",
}
MAX_RETRY_AFTER_S = 30.0


def _retry_after(r: httpx.Response) -> float | None:
    try:
        v = float(r.headers.get("retry-after", ""))
    except ValueError:
        return None
    return min(v, MAX_RETRY_AFTER_S) if v >= 0 else None


def _nested_int(d: Any, outer: str, inner: str) -> int | None:
    v = d.get(outer) if isinstance(d, dict) else None
    return _count(v.get(inner) if isinstance(v, dict) else None)


class Provider(Protocol):
    async def complete(self, req: LLMRequest) -> Completion: ...


class OpenAICompatibleProvider:
    """POST {base_url}/chat/completions. Works with OpenAI, vLLM, Ollama, LM Studio, Together, etc."""

    def __init__(self, cfg: ModelConfig, max_retries: int = 2) -> None:
        self.cfg = cfg
        self.max_retries = max_retries
        self._client = httpx.AsyncClient(timeout=cfg.timeout_s)

    def openrouter_fields(self) -> dict[str, Any] | None:
        """Routing and reasoning for OpenRouter; None for any other server (documented: they are
        OpenRouter-specific, so a local Ollama or vLLM never receives them)."""
        c = self.cfg
        if not c.is_openrouter:
            return None
        provider: dict[str, Any] = {
            "allow_fallbacks": c.allow_fallbacks,
            "require_parameters": True,
        }
        if c.provider_order:
            provider["order"] = list(c.provider_order)
        if c.quantizations:
            provider["quantizations"] = list(c.quantizations)
        off = c.reasoning in ("off", "none")
        reasoning = {"enabled": False} if off else {"effort": c.reasoning}
        return {"provider": provider, "reasoning": reasoning}

    def _check_identity(self, model: Any, served_by: Any) -> str | None:
        """Why this reply cannot be attributed to the configured model and pinned provider."""
        if isinstance(model, str) and model:
            if not model_matches(self.cfg.model, model):
                return f"requested model {self.cfg.model!r} but the reply names {model[:100]!r}"
        elif self.cfg.is_openrouter:  # OpenRouter always names the model: absence is a fault
            return "the reply did not name the model that produced it"
        if self.cfg.is_openrouter and self.cfg.provider_order and isinstance(served_by, str):
            pinned = {_norm(s.split("/")[0]) for s in self.cfg.provider_order}
            if _norm(served_by) not in pinned:
                return f"served by {served_by[:60]!r}, not the pinned {sorted(pinned)}"
        return None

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
        seed = req.seed if req.seed is not None else self.cfg.seed
        if seed is not None:
            body["seed"] = seed
        if req.json_mode and self.cfg.json_mode:
            body["response_format"] = {"type": "json_object"}
        routing = self.openrouter_fields()
        if routing:
            body.update(routing)
        headers = {"Content-Type": "application/json"}
        if key := self.cfg.api_key.get_secret_value():
            headers["Authorization"] = f"Bearer {key}"
        url = self.cfg.base_url.rstrip("/") + "/chat/completions"
        last = "no attempt"
        attempt = 0
        # usage over every attempt of this call: a rejected 200 reply is still billed
        billed = {"prompt": 0, "completion": 0, "cost": 0.0, "usage_ok": True, "cost_ok": True}
        for attempt in range(self.max_retries + 1):
            wait: float | None = None
            try:
                r = await self._client.post(url, json=body, headers=headers)
            except httpx.HTTPError as e:
                last = type(e).__name__
                billed["cost_ok"] = False  # a timed-out request may still have been billed
            except Exception as e:  # e.g. InvalidURL, UnicodeError: the message may hold key/URL
                raise ProviderError(
                    f"{req.name}: provider call failed ({type(e).__name__})", attempts=attempt + 1
                ) from None
            else:
                if r.status_code == 200:
                    try:
                        return self._parse(r.json(), attempt + 1, billed, routing)
                    except _Retry as e:
                        last = str(e)
                    except ProviderError as e:  # rejected for good: retrying cannot fix it
                        raise type(e)(
                            f"{req.name}: {e}", attempts=attempt + 1, completion=e.completion
                        ) from None
                    except (
                        ValueError,
                        KeyError,
                        IndexError,
                        TypeError,
                        AttributeError,
                        RecursionError,
                    ):
                        last = "malformed response"
                else:
                    reason = HTTP_REASONS.get(r.status_code)
                    last = f"HTTP {r.status_code}" + (f": {reason}" if reason else "")
                    if r.status_code == 429:
                        wait = _retry_after(r)
                if (
                    r.status_code != 200
                    and r.status_code not in (408, 409, 429)
                    and r.status_code < 500
                ):
                    break  # client error: retrying will not help (and never log the body/key)
            if attempt < self.max_retries:
                await asyncio.sleep(min(2**attempt, 8) if wait is None else wait)
        err = IncompleteOutput if last.startswith("no usable answer") else ProviderError
        raise err(
            f"{req.name}: provider call failed ({last})",
            attempts=attempt + 1,
            completion=_billed_completion(billed, attempt + 1, routing),
        )

    def _parse(
        self, data: Any, attempts: int, billed: dict[str, Any], routing: dict[str, Any] | None
    ) -> Completion:
        """One 200 reply -> Completion, or _Retry (another attempt may fix it), IncompleteOutput
        or ModelMismatch (final). Usage and cost are added to `billed` before any check."""
        usage = data.get("usage") or {}
        if not isinstance(usage, dict):
            raise TypeError("usage is not an object")
        p_tok, c_tok = _count(usage.get("prompt_tokens")), _count(usage.get("completion_tokens"))
        if p_tok is None or c_tok is None:
            billed["usage_ok"] = False
        billed["prompt"] += p_tok or 0
        billed["completion"] += c_tok or 0
        cost = _cost(usage.get("cost"))
        if cost is None:
            billed["cost_ok"] = False
        else:
            billed["cost"] += cost
        choice = data["choices"][0]
        msg = choice["message"]
        finish = choice.get("finish_reason")
        err = choice.get("error")
        if finish == "error" or err:  # OpenRouter: provider failure inside a 200
            code = err.get("code") if isinstance(err, dict) else None
            code = code if isinstance(code, int) else "?"
            raise _Retry(f"provider error inside a 200 response (code {code})")
        raw = msg.get("content")
        if raw is not None and not isinstance(raw, str):
            raise TypeError("content is not a string")
        model, served_by = data.get("model"), data.get("provider")
        # lone surrogates would make every later trace() of the job unserialisable
        text = (raw or "").encode("utf-8", "replace").decode("utf-8")
        # Ollama/vLLM put thinking in a separate field; only its size is kept
        thinking = msg.get("reasoning") or msg.get("reasoning_content")
        c = Completion(
            text,
            billed["prompt"],
            billed["completion"],
            usage_reported=billed["usage_ok"],
            cached_tokens=_nested_int(usage, "prompt_tokens_details", "cached_tokens"),
            reasoning_tokens=_nested_int(usage, "completion_tokens_details", "reasoning_tokens"),
            reasoning_chars=len(thinking) if isinstance(thinking, str) else None,
            finish_reason=finish[:32] if isinstance(finish, str) else None,
            attempts=attempts,
            response_model=model[:100] if isinstance(model, str) else None,
            cost=round(billed["cost"], 10) if billed["cost_ok"] else None,
            response_provider=served_by[:60] if isinstance(served_by, str) else None,
            routing=routing,
        )
        if finish == "length":  # cut off: the same request would be cut off again, so no retry
            raise IncompleteOutput(
                f"no usable answer: output truncated at max_tokens={self.cfg.max_tokens} "
                f"(finish_reason=length, {len(text)} chars discarded)",
                completion=c,
            )
        if why := self._check_identity(model, served_by):
            raise ModelMismatch(why, completion=c)
        if not text.strip():
            what = "null or missing content" if raw is None else "empty content"
            raise _Retry(f"no usable answer: {what}")
        return c


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


_SNAPSHOT = re.compile(r"-(\d{8}|\d{4}-\d{2}-\d{2}|\d{2}-\d{2})")


def model_matches(requested: str, returned: str) -> bool:
    """Exact id, or the same id plus only a dated snapshot suffix (OpenRouter reports permaslugs
    such as qwen/qwen3-14b-04-28 or google/gemini-3.8-flash-20260902). Nothing else passes:
    qwen/qwen3-8b, qwen/qwen3-14b-instruct and qwen/qwen3-14b:free are all mismatches."""
    if returned == requested:
        return True
    return returned.startswith(requested) and bool(_SNAPSHOT.fullmatch(returned[len(requested) :]))


def _billed_completion(
    billed: dict[str, Any], attempts: int, routing: dict[str, Any] | None
) -> Completion | None:
    """Usage of 200 replies that were all rejected, so a failed call still reports its spend."""
    if not (billed["prompt"] or billed["completion"] or billed["cost"]):
        return None
    return Completion(
        "",
        billed["prompt"],
        billed["completion"],
        usage_reported=billed["usage_ok"],
        attempts=attempts,
        cost=round(billed["cost"], 10) if billed["cost_ok"] else None,
        routing=routing,
    )


class _Retry(Exception):
    """A 200 reply that another attempt may fix (an error inside the reply, empty content)."""


_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


_DECODER = json.JSONDecoder(parse_constant=_reject_constant)  # no NaN / Infinity / -Infinity


def extract_json(text: str) -> Any:
    """Parse the first JSON object in a model reply (tolerates code fences and leading prose)."""
    candidates = [m.group(1) for m in _FENCE.finditer(text)] + [text]
    for c in candidates:
        start = c.find("{")
        if start < 0:
            continue
        try:
            obj, _ = _DECODER.raw_decode(c[start:])
            # must round-trip as strict UTF-8 JSON (no lone surrogates, no 1e999 -> inf)
            json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8")
            return obj
        except (ValueError, RecursionError):  # JSONDecodeError and UnicodeError are ValueErrors
            continue
    raise ValueError("no JSON object found in model output")


CallHook = Callable[[dict[str, Any]], None]


class Runner:
    """Renders runtime prompts, enforces the per-job call budget, validates JSON, tracks usage.

    Every provider call leaves one record in `usage.call_log` (agent, attempt, outcome, latency,
    tokens as reported). `on_call`, if given, sees each record as soon as the call is settled."""

    def __init__(
        self,
        provider: Provider,
        cfg: ModelConfig,
        max_calls: int = 300,
        max_retries: int = 2,
        concurrency: int = 4,
        on_call: CallHook | None = None,
    ) -> None:
        self._sem = asyncio.Semaphore(max(1, concurrency))
        self.provider = provider
        self.cfg = cfg
        self.max_calls = max_calls
        self.max_retries = max_retries
        self.usage = Usage()
        self.on_call = on_call

    def _settle(self, rec: dict[str, Any], outcome: str, error: str | None = None) -> None:
        rec["outcome"], rec["error"] = outcome, error
        if outcome != "ok":
            self.usage.failed_calls += 1
        self.usage.call_log.append(rec)
        if self.on_call:
            self.on_call(rec)

    async def _call(
        self,
        name: str,
        variables: dict[str, str],
        json_mode: bool,
        extra: str = "",
        attempt: int = 1,
        seed: int | None = None,
    ) -> tuple[str, dict[str, Any]]:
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
            seed=seed,
        )
        self.usage.calls += 1
        self.usage.by_agent[name] = self.usage.by_agent.get(name, 0) + 1
        rec: dict[str, Any] = {"seq": self.usage.calls, "agent": name, "attempt": attempt,
                               "model": self.cfg.model, "json_mode": json_mode,
                               "seed": seed if seed is not None else self.cfg.seed}  # fmt: skip
        async with self._sem:
            t0 = time.perf_counter()  # provider time only, not the wait for a concurrency slot
            try:
                c = await self.provider.complete(req)
            except ProviderError as e:
                rec["latency_s"] = round(time.perf_counter() - t0, 3)
                rec["failure"] = e.kind
                if e.completion is not None:  # a rejected reply: record what it reported and cost
                    self._record(rec, e.completion)
                else:
                    rec.update(prompt_tokens=None, completion_tokens=None, total_tokens=None,
                               cost_reported=None)  # fmt: skip
                rec["transport_attempts"] = e.attempts
                self._settle(rec, "provider_error", str(e))
                raise
            rec["latency_s"] = round(time.perf_counter() - t0, 3)
        self._record(rec, c)
        log.debug("call %s ok (%d+%d tokens)", name, c.prompt_tokens, c.completion_tokens)
        return c.text, rec

    def _record(self, rec: dict[str, Any], c: Completion) -> None:
        self.usage.prompt_tokens += c.prompt_tokens
        self.usage.completion_tokens += c.completion_tokens
        if not c.usage_reported:
            self.usage.calls_without_usage += 1
        rec.update(
            prompt_tokens=c.prompt_tokens if c.usage_reported else None,
            completion_tokens=c.completion_tokens if c.usage_reported else None,
            total_tokens=c.prompt_tokens + c.completion_tokens if c.usage_reported else None,
            cached_tokens=c.cached_tokens,
            reasoning_tokens=c.reasoning_tokens,
            reasoning_chars=c.reasoning_chars,
            output_chars=len(c.text),
            finish_reason=c.finish_reason,
            transport_attempts=c.attempts,
            response_model=c.response_model,
            response_provider=c.response_provider,
            routing=c.routing,
            cost_reported=c.cost,
        )

    async def text(self, name: str, variables: dict[str, str], seed: int | None = None) -> str:
        text, rec = await self._call(name, variables, json_mode=False, seed=seed)
        if not text.strip():  # any provider (mock included): an empty answer is never a success
            rec["failure"] = IncompleteOutput.kind
            self._settle(rec, "provider_error", f"{name}: no usable answer: empty content")
            raise IncompleteOutput(f"{name}: no usable answer: empty content", attempts=1)
        self._settle(rec, "ok")
        return text.strip()

    async def json(self, name: str, variables: dict[str, str], model: type[M]) -> M:
        """Call and validate; on invalid output re-ask with the error, at most max_retries times."""
        extra = ""
        error = ""
        for attempt in range(1, self.max_retries + 2):
            raw, rec = await self._call(name, variables, True, extra=extra, attempt=attempt)
            try:
                out = model.model_validate(extract_json(raw))
            except (ValueError, ValidationError) as e:
                error = str(e).splitlines()[0][:300]
                self._settle(rec, "invalid_json", error)
                extra = (
                    f"\n\nYour previous reply was invalid: {error}\n"
                    "Return only one valid JSON object matching the output format."
                )
                continue
            self._settle(rec, "ok")
            return out
        raise ProviderError(
            f"{name}: invalid JSON after {self.max_retries + 1} attempts ({error})",
            attempts=self.max_retries + 1,
        )

    def cost_usd(self) -> float | None:
        """Estimate from configured prices; None (unknown) when prices are unset or any call
        reported no token counts."""
        if self.cfg.price_in_per_mtok is None or self.cfg.price_out_per_mtok is None:
            return None
        if self.usage.calls_without_usage:
            return None
        return (
            self.usage.prompt_tokens * self.cfg.price_in_per_mtok
            + self.usage.completion_tokens * self.cfg.price_out_per_mtok
        ) / 1e6

    def reported_cost(self) -> dict[str, Any]:
        """Provider-reported charges over every call, failed ones included. `reported_cost_usd`
        is the total only when every call reported a charge; otherwise it is None and
        `reported_cost_known_usd` is a lower bound over the calls that did."""
        costs = [c.get("cost_reported") for c in self.usage.call_log]
        known = [c for c in costs if c is not None]
        complete = bool(costs) and len(known) == len(costs)
        return {
            "reported_cost_usd": round(sum(known), 10) if complete else None,
            "reported_cost_known_usd": round(sum(known), 10) if known else None,
            "reported_cost_complete": complete,
            "calls_without_reported_cost": len(costs) - len(known),
        }

    def reported_cost_usd(self) -> float | None:
        return self.reported_cost()["reported_cost_usd"]


def make_provider(cfg: ModelConfig, max_retries: int = 2) -> Provider:
    if cfg.provider == "mock":
        from seed_chain.mock import MockProvider

        return MockProvider()
    return OpenAICompatibleProvider(cfg, max_retries=max_retries)
