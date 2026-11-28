"""Settings from environment variables (optionally a local .env). The API key is never logged."""

from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, SecretStr, field_validator

# Hosted defaults: OpenRouter (OpenAI-compatible). Team and baseline share one model so that
# comparisons are fair; the evaluation judge is a different model on its own key.
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_MODEL = "qwen/qwen3-14b"
DEFAULT_JUDGE_MODEL = "google/gemini-3.8-flash"
# OpenRouter routing (sent only to openrouter.ai): one pinned endpoint per model, no fallback.
# "deepinfra/fp8" is the exact endpoint tag in OpenRouter's public endpoint list for qwen3-14b
# (fp8, max output 16,384, context 40,960); the judge is pinned to Google AI Studio.
DEFAULT_PROVIDER_ORDER = ("deepinfra/fp8",)
DEFAULT_QUANTIZATIONS = ("fp8",)
DEFAULT_JUDGE_PROVIDER_ORDER = ("google-ai-studio",)
DEFAULT_MAX_TOKENS = 8192  # reasoning tokens count against it; well inside both models' limits
DEFAULT_SEED = 1234
REASONING = ("off", "none", "minimal", "low", "medium", "high")  # off/none: reasoning disabled
QUANTIZATION_LEVELS = ("int4", "int8", "fp4", "mxfp4", "nvfp4", "fp6", "fp8", "mxfp8", "fp16",
                       "bf16", "fp32", "unknown")  # fmt: skip
HARD_MAX_CALLS_PER_JOB = (
    120  # public endpoint, paid provider: SEED_MAX_CALLS_PER_JOB cannot exceed it
)
_SLUG = re.compile(r"[a-z0-9][a-z0-9.-]*(/[a-z0-9][a-z0-9.-]*)*")


class ModelConfig(BaseModel):
    provider: str = "openai"  # "openai" (any OpenAI-compatible API) or "mock"
    base_url: str = OPENROUTER_BASE_URL
    api_key: SecretStr = SecretStr("")
    model: str = DEFAULT_MODEL
    temperature: float | None = None  # None -> each prompt's suggested temperature
    max_tokens: int = DEFAULT_MAX_TOKENS
    timeout_s: float = 120.0
    json_mode: bool = False  # send response_format=json_object (not all servers support it)
    price_in_per_mtok: float | None = None  # USD per 1M prompt tokens, for cost estimates
    price_out_per_mtok: float | None = None
    seed: int | None = DEFAULT_SEED  # OpenAI-standard `seed` (sent to every server)
    # OpenRouter only (ignored, and reported as not applied, for other base URLs):
    provider_order: list[str] = Field(default_factory=lambda: list(DEFAULT_PROVIDER_ORDER))
    quantizations: list[str] = Field(default_factory=lambda: list(DEFAULT_QUANTIZATIONS))
    allow_fallbacks: bool = False
    reasoning: str = "off"

    @field_validator("reasoning")
    @classmethod
    def _reasoning(cls, v: str) -> str:
        if v not in REASONING:
            raise ValueError(f"reasoning must be one of {', '.join(REASONING)}, not {v!r}")
        return v

    @field_validator("quantizations")
    @classmethod
    def _quant(cls, v: list[str]) -> list[str]:
        if bad := [q for q in v if q not in QUANTIZATION_LEVELS]:
            raise ValueError(
                f"unknown quantization {bad[0]!r}; valid: {', '.join(QUANTIZATION_LEVELS)}"
            )
        return v

    @field_validator("provider_order")
    @classmethod
    def _order(cls, v: list[str]) -> list[str]:
        if bad := [s for s in v if not _SLUG.fullmatch(s)]:
            raise ValueError(f"invalid provider slug {bad[0]!r} (e.g. deepinfra/fp8)")
        return v

    @property
    def is_openrouter(self) -> bool:
        return urlsplit(self.base_url).hostname == "openrouter.ai"


class Settings(BaseModel):
    model: ModelConfig = Field(default_factory=ModelConfig)
    # optional: the blind verifier on its own model (SEED_VERIFIER_MODEL, ...); None = the team's
    verifier_model: ModelConfig | None = None
    max_prompt_chars: int = 20_000
    max_tasks: int = 6
    max_claims: int = 24  # with max_tasks 6: first pass 92 calls <= 120 (see first_pass_calls)
    concurrency: int = 4
    max_calls_per_job: int = Field(default=HARD_MAX_CALLS_PER_JOB, ge=1, le=HARD_MAX_CALLS_PER_JOB)
    max_jobs_per_day: int = 100  # accepted solve+baseline jobs per UTC day; 0 disables the limit
    max_request_bytes: int = 262_144  # HTTP request body cap
    max_trace_bytes: int = 40_000  # trace() response budget (compact JSON); 0 = unlimited
    max_retries: int = 2  # per model call, for transport errors and invalid JSON
    max_revisions: int = 2  # fixed by spec; values above 2 are clamped
    communication_rounds: int = 1
    db_path: str = "seed_chain.db"
    job_timeout_s: float = 900.0
    solve_wait_s: float = 0.0  # how long solve/baseline wait before returning a job handle
    search: str = "none"  # "none" | "searxng" | "tavily"
    search_url: str = ""  # SearXNG base URL (searxng only)
    search_api_key: SecretStr = SecretStr("")  # SEED_TAVILY_API_KEY (tavily only); server-side
    log_level: str = "INFO"


def load_dotenv(path: str | Path = ".env") -> None:
    """Minimal .env loader: KEY=VALUE lines; existing environment variables win."""
    p = Path(path)
    if not p.is_file():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if value[:1] in ("'", '"'):
            value = value[1:].partition(value[0])[0]  # quoted: keep everything up to the close
        else:
            value = re.sub(r"(?:^|\s+)#.*$", "", value)  # unquoted: drop an inline "  # comment"
        os.environ.setdefault(key.strip(), value)


def _env_int(key: str, value: str) -> int:
    """Parse a non-negative integer environment variable, naming the variable on failure."""
    try:
        n = int(value)
    except ValueError:
        n = -1
    if n < 0:
        raise ValueError(f"{key} must be a non-negative integer, got {value!r}")
    return n


def model_from_env(prefix: str = "SEED_", fallback: ModelConfig | None = None) -> ModelConfig:
    """Read a model config from <prefix>PROVIDER, <prefix>BASE_URL, ... falling back to `fallback`."""
    base = (fallback or ModelConfig()).model_dump()
    base["api_key"] = (fallback or ModelConfig()).api_key
    env = os.environ
    mapping = {
        "provider": "PROVIDER",
        "base_url": "BASE_URL",
        "api_key": "API_KEY",
        "model": "MODEL",
        "temperature": "TEMPERATURE",
        "max_tokens": "MAX_TOKENS",
        "timeout_s": "TIMEOUT_S",
        "json_mode": "JSON_MODE",
        "price_in_per_mtok": "PRICE_IN_PER_MTOK",
        "price_out_per_mtok": "PRICE_OUT_PER_MTOK",
        "seed": "MODEL_SEED",
        "provider_order": "PROVIDER_ORDER",
        "quantizations": "QUANTIZATIONS",
        "allow_fallbacks": "ALLOW_FALLBACKS",
        "reasoning": "REASONING",
    }
    if prefix != "SEED_" and env.get(prefix + "BASE_URL") and not env.get(prefix + "API_KEY"):
        base["api_key"] = SecretStr("")  # a different endpoint must not receive the fallback key
    for field, suffix in mapping.items():
        if (v := env.get(prefix + suffix)) not in (None, ""):
            if field in ("json_mode", "allow_fallbacks"):
                base[field] = v.lower() in ("1", "true", "yes")
            elif field == "max_tokens":
                base[field] = _env_int(prefix + suffix, v)
            elif field == "seed":
                base[field] = None if v.lower() == "none" else _env_int(prefix + suffix, v)
            elif field in ("provider_order", "quantizations"):  # comma list; "none" = no filter
                base[field] = [] if v.lower() == "none" else [s.strip() for s in v.split(",")]
            else:
                base[field] = v
    return ModelConfig.model_validate(base)


def first_pass_calls(max_tasks: int, max_claims: int) -> int:
    """Model calls of a team job that verifies every claim once, with no JSON re-asks, no
    revision and no gap answering: planner, draft, extractor, writer, leak checker (5), up to
    three consistency checks (3), each task's specialist run and one re-run after
    communication (2 per task), and question writer, blind verifier and comparer per claim
    (3 per claim). The per-job request-attempt budget must cover at least this. Work it does not
    cover (revisions, gap answers, re-asks) stops early: the team then writes from the claims it
    has already approved, using attempts held back for the writer and leak checker
    (pipeline.final_reserve), and never returns the unverified draft."""
    return 8 + 2 * max_tasks + 3 * max_claims


def judge_from_env(default: ModelConfig) -> ModelConfig:
    """The evaluation judge: SEED_JUDGE_* over `default`, but with its own defaults (OpenRouter,
    DEFAULT_JUDGE_MODEL) and never the application's key: it gets SEED_JUDGE_API_KEY or nothing,
    so judge spending stays on its own key and limit."""
    base = default.model_copy(
        update={
            "model": DEFAULT_JUDGE_MODEL,
            "base_url": OPENROUTER_BASE_URL,
            "api_key": SecretStr(""),
            "max_tokens": DEFAULT_MAX_TOKENS,
            "provider_order": list(DEFAULT_JUDGE_PROVIDER_ORDER),
            "quantizations": [],
            "allow_fallbacks": False,
            "reasoning": "low",
            "json_mode": False,
        }
    )  # fmt: skip  -- the judge never inherits the application's routing, budget or reasoning
    return model_from_env("SEED_JUDGE_", fallback=base)


def load_settings() -> Settings:
    load_dotenv()
    env = os.environ
    s = Settings(model=model_from_env("SEED_"))
    ints = {
        "max_prompt_chars": "SEED_MAX_PROMPT_CHARS",
        "max_tasks": "SEED_MAX_TASKS",
        "max_claims": "SEED_MAX_CLAIMS",
        "concurrency": "SEED_CONCURRENCY",
        "max_calls_per_job": "SEED_MAX_CALLS_PER_JOB",
        "max_jobs_per_day": "SEED_MAX_JOBS_PER_DAY",
        "max_request_bytes": "SEED_MAX_REQUEST_BYTES",
        "max_trace_bytes": "SEED_MAX_TRACE_BYTES",
        "max_retries": "SEED_MAX_RETRIES",
        "communication_rounds": "SEED_COMMUNICATION_ROUNDS",
    }
    for field, key in ints.items():
        if env.get(key):
            setattr(s, field, _env_int(key, env[key]))
    if not 1 <= s.max_calls_per_job <= HARD_MAX_CALLS_PER_JOB:
        raise ValueError(
            f"SEED_MAX_CALLS_PER_JOB must be between 1 and {HARD_MAX_CALLS_PER_JOB}, "
            f"got {s.max_calls_per_job}"
        )
    if (need := first_pass_calls(s.max_tasks, s.max_claims)) > s.max_calls_per_job:
        raise ValueError(
            f"SEED_MAX_TASKS={s.max_tasks} and SEED_MAX_CLAIMS={s.max_claims} need {need} calls "
            f"for one verification pass, more than SEED_MAX_CALLS_PER_JOB={s.max_calls_per_job}; "
            "lower the tasks or claims (the request-attempt budget cannot exceed 120)"
        )
    for field, key in {
        "db_path": "SEED_DB_PATH",
        "search": "SEED_SEARCH",
        "search_url": "SEED_SEARCH_URL",
        "log_level": "SEED_LOG_LEVEL",
    }.items():
        if env.get(key):
            setattr(s, field, env[key])
    if env.get("SEED_TAVILY_API_KEY"):
        s.search_api_key = SecretStr(env["SEED_TAVILY_API_KEY"])
    if env.get("SEED_JOB_TIMEOUT_S"):
        s.job_timeout_s = float(env["SEED_JOB_TIMEOUT_S"])
    if env.get("SEED_SOLVE_WAIT_S"):
        s.solve_wait_s = float(env["SEED_SOLVE_WAIT_S"])
    s.max_revisions = min(s.max_revisions, 2)
    if env.get("SEED_VERIFIER_MODEL"):  # other SEED_VERIFIER_* settings fall back to the team's
        # but never its OpenRouter pins, reasoning setting or prices, which are specific to
        # its model and endpoint (unset verifier prices make the job's estimate unknown)
        base = s.model.model_copy(update={"provider_order": [], "quantizations": [],
                                          "reasoning": ModelConfig().reasoning,
                                          "price_in_per_mtok": None,
                                          "price_out_per_mtok": None})  # fmt: skip
        s.verifier_model = model_from_env("SEED_VERIFIER_", fallback=base)
    return s
