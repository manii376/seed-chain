"""Model providers and the bounded call runner used by every runtime agent."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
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
    """The job may send no more model requests (its request-attempt budget is spent)."""

    kind = "budget"  # fallback.kind (API-stable); the message names the request-attempt cap
    attempts: int | None = None  # HTTP attempts of the interrupted call that were sent
    completion: Completion | None = None  # usage of rejected replies of that call, if any


class IdentityUnverified(BudgetExceeded):
    """Primary-run identity policy: a reply could not be attributed to the pinned provider and
    model snapshot, so the job stops generating (a BudgetExceeded so no step swallows it)."""

    kind = "identity_unverified"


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
    # called immediately before every outbound HTTP attempt; raises BudgetExceeded at the cap
    before_send: Callable[[], None] | None = None
    # called once per attempt that before_send let through, with its transport outcome:
    # ("response_received", {"http_status": ...}) or ("transport_failed", {"error": ...})
    after_attempt: Callable[[str, dict[str, Any]], None] | None = None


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

    async def aclose(self) -> None:
        await self._client.aclose()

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
        """Why this reply cannot be attributed to the configured model and pinned provider. An
        absent provider field passes here and is recorded as `unknown` by seed_chain.identity
        (never as verified); the primary-run policy then refuses it."""
        if isinstance(model, str) and model:
            if not model_matches(self.cfg.model, model, ollama=is_ollama(self.cfg)):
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
            if req.before_send:
                try:
                    req.before_send()
                except BudgetExceeded as e:  # cap reached: this attempt is never sent
                    e.attempts, e.completion = attempt, _billed_completion(billed, attempt, routing)
                    raise
            try:
                r = await self._client.post(url, json=body, headers=headers)
            except httpx.HTTPError as e:
                if req.after_attempt:
                    req.after_attempt("transport_failed", {"error": type(e).__name__})
                last = type(e).__name__
                # a failed request may still have been billed: its usage is unknown, never 0
                billed["cost_ok"] = billed["usage_ok"] = False
            except Exception as e:  # e.g. InvalidURL, UnicodeError: the message may hold key/URL
                if req.after_attempt:
                    req.after_attempt("transport_failed", {"error": type(e).__name__})
                raise ProviderError(
                    f"{req.name}: provider call failed ({type(e).__name__})", attempts=attempt + 1
                ) from None
            else:
                if req.after_attempt:  # a response arrived: the provider received the request
                    req.after_attempt("response_received", {"http_status": r.status_code})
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
                        # a 200 was likely billed, but its usage could not be read: unknown
                        billed["cost_ok"] = billed["usage_ok"] = False
                else:
                    reason = HTTP_REASONS.get(r.status_code)
                    last = f"HTTP {r.status_code}" + (f": {reason}" if reason else "")
                    # billing of a non-200 reply is not established (needs live validation)
                    billed["cost_ok"] = billed["usage_ok"] = False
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


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


_SNAPSHOT = re.compile(r"-(?:(\d{4})(\d{2})(\d{2})|(\d{4})-(\d{2})-(\d{2})|(\d{2})-(\d{2}))")


def valid_snapshot_suffix(suffix: str) -> bool:
    """`-YYYYMMDD`, `-YYYY-MM-DD` or `-MM-DD` naming a real calendar date (years 2000-2099;
    `-MM-DD` is checked against a leap year so 02-29 passes). `-99-99` or `-20261345` fail."""
    m = _SNAPSHOT.fullmatch(suffix)
    if not m:
        return False
    g = [int(x) for x in m.groups() if x is not None]
    y, mo, d = g if len(g) == 3 else (2000, *g)
    if not 2000 <= y <= 2099:
        return False
    try:
        date(y, mo, d)
    except ValueError:
        return False
    return True


def is_ollama(cfg: ModelConfig) -> bool:
    """A local Ollama server (its default port), where model names are `name:tag`."""
    return not cfg.is_openrouter and ":11434" in cfg.base_url


def _ollama_name(name: str) -> str:
    """Ollama's documented default: a name without a tag means `:latest`."""
    return name if ":" in name.rsplit("/", 1)[-1] else name + ":latest"


def model_matches(requested: str, returned: str, *, ollama: bool = False) -> bool:
    """Exact id, or the same id plus only a valid dated snapshot suffix (OpenRouter reports
    permaslugs such as qwen/qwen3-14b-04-28 or google/gemini-3.8-flash-20260902). Nothing else
    passes: qwen/qwen3-8b, qwen/qwen3-14b-instruct, qwen/qwen3-14b:free and impossible dates are
    mismatches. For Ollama only, `name` and `name:latest` are the same model (and no snapshot
    suffix is accepted)."""
    if returned == requested:
        return True
    if ollama:
        return _ollama_name(requested) == _ollama_name(returned)
    return returned.startswith(requested) and valid_snapshot_suffix(returned[len(requested) :])


def same_model(author: ModelConfig, verifier: ModelConfig, reported: str | None) -> bool | None:
    """Whether the model a verifier reply named is the authors' configured model, each name read
    under its own endpoint's naming rules. None (unknown) when the reply named no model, or the
    two endpoints name models differently (Ollama `name:tag` vs a hosted id) or are different
    hosted endpoints whose ids differ, or different Ollama servers whose names differ (Ollama
    names are local aliases), since then a different name does not prove a different model.
    The reported name is the server's own claim; nothing here verifies the weights."""
    if reported is None:
        return None
    ollama = is_ollama(author)
    if ollama != is_ollama(verifier):
        return None
    same_endpoint = (author.provider, author.base_url) == (verifier.provider, verifier.base_url)
    if same_endpoint:
        return model_matches(author.model, reported, ollama=ollama)
    return True if model_matches(author.model, reported, ollama=ollama) else None


def _config_mismatch(provider: Any, cfg: ModelConfig) -> list[str]:
    """Names (never values: one may be a key) of the fields where a provider's own config, the
    one its transport uses, differs from the config the runner records and prices with."""
    own = getattr(provider, "cfg", None)
    if not isinstance(own, ModelConfig):  # e.g. a mock provider: no transport config to compare
        return []
    return [f for f in ModelConfig.model_fields if getattr(own, f) != getattr(cfg, f)]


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
    """Renders runtime prompts, enforces the per-job request-attempt budget, validates JSON,
    tracks usage.

    `max_calls` caps outbound model HTTP request attempts: every transport retry and every JSON
    re-ask is one more attempt, and none is sent once the cap is reached. `usage.calls` counts
    logical calls, `usage.provider_request_attempts` the attempts actually sent. Every logical
    call leaves one record in `usage.call_log`; `on_call`, if given, sees each record as soon
    as it is settled. `guard` (evaluation only, see seed_chain.identity) records each reply's
    provider/model identity and, under the primary-run policy, stops the job on the first reply
    it cannot verify."""

    def __init__(
        self,
        provider: Provider,
        cfg: ModelConfig,
        max_calls: int = 300,
        max_retries: int = 2,
        concurrency: int = 4,
        on_call: CallHook | None = None,
        guard: Any = None,
        ledger: Any = None,
        overrides: dict[str, tuple[Provider, ModelConfig]] | None = None,
    ) -> None:
        self._sem = asyncio.Semaphore(max(1, concurrency))
        self.provider = provider
        self.cfg = cfg
        # per-agent model (e.g. blind_verifier on another model family): same job budget, same
        # call log; each call records the model it requested and the model the reply names
        self.overrides = dict(overrides or {})
        for agent, (p, c) in self.overrides.items():
            if bad := _config_mismatch(p, c):
                raise ValueError(
                    f"override for {agent}: provider config differs from its config in "
                    + ", ".join(bad)
                )
        self.max_calls = max_calls  # request attempts, not logical calls
        # attempts held back from ordinary work (the team's finalization reserve): while set,
        # no call may take the attempt count above max_calls - reserve, retries included
        self.reserve = 0
        self.max_retries = max_retries
        self.usage = Usage()
        self.on_call = on_call
        self.guard = guard
        self.halted: str | None = None  # set once an identity check has stopped the job
        # evaluation only: a durable per-attempt ledger scope (seed_chain.attempt_ledger)
        self.ledger = ledger
        self.runner_id = uuid.uuid4().hex[:12]

    def attempts_left(self) -> int:
        return max(0, self.max_calls - self.usage.provider_request_attempts)

    def work_left(self) -> int:
        """Attempts ordinary work may still use: what is left minus the held-back reserve."""
        return max(0, self.attempts_left() - self.reserve)

    def _cap_reached(self) -> bool:
        return self.usage.provider_request_attempts >= self.max_calls - self.reserve

    def _cap_message(self, name: str | None = None) -> str:
        during = f" during {name}" if name else ""
        held = f" ({self.reserve} held back for final writing)" if self.reserve else ""
        return f"request-attempt budget of {self.max_calls} exhausted{during}{held}"

    def _check_guard(self, rec: dict[str, Any], cfg: ModelConfig | None = None) -> str | None:
        why = self.guard.check(cfg or self.cfg, rec) if self.guard is not None else None
        if why:
            self.halted = why
        return why

    def _settle(self, rec: dict[str, Any], outcome: str, error: str | None = None) -> None:
        rec["outcome"], rec["error"] = outcome, error
        if outcome != "ok":
            self.usage.failed_calls += 1
        self.usage.call_log.append(rec)
        if self.ledger is not None:  # links each attempt to the call record holding its usage
            for aid in rec.get("attempt_ids") or []:
                self.ledger.settle(aid, outcome)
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
        if self.halted:
            raise IdentityUnverified(f"job stopped: {self.halted}")
        if self._cap_reached():
            raise BudgetExceeded(self._cap_message())
        sent = 0
        provider, cfg = self.overrides.get(name, (self.provider, self.cfg))
        lcid = f"{self.runner_id}:{self.usage.calls + 1}"
        aids: list[str] = []  # this logical call's attempt ids, in order
        pending: dict[str, str] = {}  # the attempt awaiting its transport outcome

        def before_send() -> None:  # check, reserve, count, persist: no await between them
            nonlocal sent
            if self._cap_reached():
                raise BudgetExceeded(self._cap_message(name))
            aid = None
            if self.ledger is not None:  # durable before the counter moves and before dispatch
                aid = self.ledger.reserve(agent=name, logical_call_id=lcid, retry_index=sent,
                                          model=cfg.model)  # fmt: skip
            self.usage.provider_request_attempts += 1
            sent += 1
            if aid is not None:
                aids.append(aid)
                self.ledger.dispatch(aid)  # fsynced: an interruption from here leaves a record
                pending["aid"] = aid

        def after_attempt(outcome: str, info: dict[str, Any]) -> None:
            if self.ledger is not None and "aid" in pending:
                self.ledger.finish(pending.pop("aid"), outcome, **info)

        def late_attempt(outcome: str) -> None:
            """A provider that does not call the hooks (test doubles): one attempt, recorded
            after the fact and flagged as such."""
            self.usage.provider_request_attempts += 1
            if self.ledger is not None:
                aid = self.ledger.reserve(agent=name, logical_call_id=lcid, retry_index=0,
                                          model=cfg.model)  # fmt: skip
                self.ledger.dispatch(aid)
                self.ledger.finish(aid, outcome, recorded_after_the_fact=True)
                aids.append(aid)

        p = load_prompt(name)
        req = LLMRequest(
            name=name,
            system=p.system,
            user=p.render(variables) + extra,
            temperature=p.temperature if cfg.temperature is None else cfg.temperature,
            max_tokens=cfg.max_tokens,
            json_mode=json_mode,
            variables=variables,
            seed=seed,
            before_send=before_send,
            after_attempt=after_attempt,
        )
        self.usage.calls += 1
        self.usage.by_agent[name] = self.usage.by_agent.get(name, 0) + 1
        rec: dict[str, Any] = {"seq": self.usage.calls, "agent": name, "attempt": attempt,
                               "model": cfg.model, "json_mode": json_mode,
                               "seed": seed if seed is not None else cfg.seed,
                               "logical_call_id": lcid, "attempt_ids": aids}  # fmt: skip
        async with self._sem:
            t0 = time.perf_counter()  # provider time only, not the wait for a concurrency slot
            rec["started_at"] = _utc_now()  # finished = started_at + latency_s
            if cfg is not self.cfg:  # an overridden agent: name its provider on the record
                rec["provider"] = cfg.provider
            try:
                c = await provider.complete(req)
            except (ProviderError, BudgetExceeded) as e:
                capped = isinstance(e, BudgetExceeded)
                if not sent and not capped:
                    late_attempt("transport_failed")  # a provider without the hook
                rec["latency_s"] = round(time.perf_counter() - t0, 3)
                rec["failure"] = e.kind
                if e.completion is not None:  # a rejected reply: record what it reported and cost
                    self._record(rec, e.completion)
                else:
                    if sent or not capped:  # a request went out and reported nothing: unknown
                        self.usage.calls_without_usage += 1
                    rec.update(prompt_tokens=None, completion_tokens=None, total_tokens=None,
                               cost_reported=None)  # fmt: skip
                rec["transport_attempts"] = e.attempts
                rec["request_attempts"] = sent if (sent or capped) else 1
                self._check_guard(rec, cfg)  # recorded; a failed call never verifies anything
                self._settle(rec, "budget_exhausted" if capped else "provider_error", str(e))
                raise
            if not sent:
                late_attempt("response_received")  # a provider without the hook
            rec["latency_s"] = round(time.perf_counter() - t0, 3)
        self._record(rec, c)
        rec["request_attempts"] = sent or 1
        if why := self._check_guard(rec, cfg):
            self._settle(rec, "identity_unverified", why)
            raise IdentityUnverified(f"{name}: {why}")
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

    async def json(
        self,
        name: str,
        variables: dict[str, str],
        model: type[M],
        max_attempts: int | None = None,
        record: dict[str, Any] | None = None,
    ) -> M:
        """Call and validate; on invalid output re-ask with the error. At most `max_attempts`
        logical calls (default max_retries + 1); every re-ask is another request attempt.
        `record`, if given, receives the call record of the call whose reply was used (its
        requested and reported model, usage, timing)."""
        extra = ""
        error = ""
        tries = self.max_retries + 1 if max_attempts is None else max(1, max_attempts)
        for attempt in range(1, tries + 1):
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
            if record is not None:
                record.update(rec)
            return out
        raise ProviderError(
            f"{name}: invalid JSON after {tries} attempts ({error})", attempts=tries
        )

    def cost_usd(self) -> float | None:
        """Estimate from configured prices, each call at the prices of the config it was sent
        with (an overridden agent's own config, never the team's); None (unknown) when any call
        ran on a config without both prices, or any call reported no token counts."""
        if self.usage.calls_without_usage:
            return None
        log_ = self.usage.call_log
        cfgs = [self.overrides.get(c["agent"], (None, self.cfg))[1] for c in log_]
        if any(c.price_in_per_mtok is None or c.price_out_per_mtok is None
               for c in cfgs or [self.cfg]):  # fmt: skip
            return None
        # tokens are None only for a call the cap stopped before sending: nothing was billed
        total = sum((c.get("prompt_tokens") or 0) * cfg.price_in_per_mtok
                    + (c.get("completion_tokens") or 0) * cfg.price_out_per_mtok
                    for c, cfg in zip(log_, cfgs, strict=True))  # fmt: skip
        return total / 1e6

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
