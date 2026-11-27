"""Settings from environment variables (optionally a local .env). The API key is never logged."""

from __future__ import annotations

import os
import re
from pathlib import Path

from pydantic import BaseModel, Field, SecretStr

# Hosted defaults: OpenRouter (OpenAI-compatible). Team and baseline share one model so that
# comparisons are fair; the evaluation judge is a different model on its own key.
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_MODEL = "qwen/qwen3-14b"
DEFAULT_JUDGE_MODEL = "google/gemini-3.8-flash"


class ModelConfig(BaseModel):
    provider: str = "openai"  # "openai" (any OpenAI-compatible API) or "mock"
    base_url: str = OPENROUTER_BASE_URL
    api_key: SecretStr = SecretStr("")
    model: str = DEFAULT_MODEL
    temperature: float | None = None  # None -> each prompt's suggested temperature
    max_tokens: int = 2048
    timeout_s: float = 120.0
    json_mode: bool = False  # send response_format=json_object (not all servers support it)
    price_in_per_mtok: float | None = None  # USD per 1M prompt tokens, for cost estimates
    price_out_per_mtok: float | None = None


class Settings(BaseModel):
    model: ModelConfig = Field(default_factory=ModelConfig)
    max_prompt_chars: int = 20_000
    max_tasks: int = 6
    max_claims: int = 40
    concurrency: int = 4
    max_calls_per_job: int = 300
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
    }
    if prefix != "SEED_" and env.get(prefix + "BASE_URL") and not env.get(prefix + "API_KEY"):
        base["api_key"] = SecretStr("")  # a different endpoint must not receive the fallback key
    for field, suffix in mapping.items():
        if (v := env.get(prefix + suffix)) not in (None, ""):
            if field == "json_mode":
                base[field] = v.lower() in ("1", "true", "yes")
            elif field == "max_tokens":
                base[field] = _env_int(prefix + suffix, v)
            else:
                base[field] = v
    return ModelConfig.model_validate(base)


def judge_from_env(default: ModelConfig) -> ModelConfig:
    """The evaluation judge: SEED_JUDGE_* over `default`, but with its own defaults (OpenRouter,
    DEFAULT_JUDGE_MODEL) and never the application's key: it gets SEED_JUDGE_API_KEY or nothing,
    so judge spending stays on its own key and limit."""
    base = default.model_copy(
        update={"model": DEFAULT_JUDGE_MODEL, "base_url": OPENROUTER_BASE_URL,
                "api_key": SecretStr("")}
    )  # fmt: skip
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
    return s
