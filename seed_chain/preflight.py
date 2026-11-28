"""Offline configuration check: `seed-chain-preflight [--production] [--require-search]`.

Reads the same environment (and .env) as the server and the evaluation harness, makes no network
call, and never prints a secret: keys are reported only as "set" or "missing".

Exit codes: 0 ready (for mock testing or for a live provider connection), 2 missing
credentials, 1 invalid configuration. "Ready for live provider connection" means the
configuration is complete; it does not mean any provider has been reached.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from seed_chain.config import ModelConfig, judge_from_env, load_settings, model_from_env

JUDGE_PROMPTS = {"pairwise_judge", "unsupported_claim_judge"}
RUNTIME_DIR = Path(__file__).resolve().parents[1] / "prompts" / "runtime"
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "0.0.0.0", "host.docker.internal"}  # noqa: S104
FAIRNESS_FIELDS = ("provider", "base_url", "model", "temperature", "max_tokens", "json_mode",
                   "timeout_s", "seed", "provider_order", "quantizations", "allow_fallbacks",
                   "reasoning")  # fmt: skip

READY_MOCK = "READY FOR MOCK TESTING"
READY_LIVE = "READY FOR LIVE PROVIDER CONNECTION"
MISSING = "MISSING CREDENTIALS"
INVALID = "INVALID CONFIGURATION"


@dataclass
class Report:
    lines: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    mock_only: bool = True

    @property
    def status(self) -> str:
        if self.errors:
            return INVALID
        if self.missing:
            return MISSING
        return READY_MOCK if self.mock_only else READY_LIVE


def _local(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host in LOCAL_HOSTS or host.endswith(".local") or ":11434" in url


def _check_model(rep: Report, role: str, prefix: str, cfg: ModelConfig, production: bool) -> None:
    key = "set" if cfg.api_key.get_secret_value() else "missing"
    rep.lines.append(f"  {role:<9} provider={cfg.provider} model={cfg.model or '(empty)'} "
                     f"base_url={cfg.base_url} key={key}")  # fmt: skip
    routing = (f"order={','.join(cfg.provider_order) or 'any'} "
               f"quantizations={','.join(cfg.quantizations) or 'any'} "
               f"allow_fallbacks={cfg.allow_fallbacks} reasoning={cfg.reasoning}"
               if cfg.is_openrouter else "not sent (OpenRouter-only settings; not an OpenRouter URL)")  # fmt: skip
    rep.lines.append(f"            max_tokens={cfg.max_tokens} seed={cfg.seed} routing: {routing}")
    if cfg.provider not in ("openai", "mock"):
        rep.errors.append(f"{role}: {prefix}PROVIDER must be openai or mock, not {cfg.provider!r}")
        return
    if cfg.provider == "mock":
        return
    rep.mock_only = False
    if not cfg.model.strip():
        rep.errors.append(f"{role}: {prefix}MODEL is empty")
    parts = urlsplit(cfg.base_url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        rep.errors.append(f"{role}: {prefix}BASE_URL is not an http(s) URL")
        return
    if parts.username or parts.password or parts.query:
        rep.errors.append(f"{role}: {prefix}BASE_URL must not contain credentials or a query")
    local = _local(cfg.base_url)
    if production and local:
        rep.errors.append(f"{role}: {prefix}BASE_URL points at a local server (Ollama?), "
                          "which a public deployment cannot reach")  # fmt: skip
    if production and parts.scheme != "https":
        rep.errors.append(f"{role}: {prefix}BASE_URL must use https (the key is sent in a header)")
    if not local and key == "missing":
        rep.missing.append(f"{role}: {prefix}API_KEY")


def check(production: bool = False, require_search: bool = False) -> Report:
    s = load_settings()
    default = model_from_env("SEED_")
    team = model_from_env("SEED_TEAM_", default)
    baseline = model_from_env("SEED_BASELINE_", default)
    judge = judge_from_env(default)
    rep = Report()

    roles = sorted(p.stem for p in RUNTIME_DIR.glob("*.toml") if p.stem not in JUDGE_PROMPTS)
    rep.lines.append("Runtime roles (MCP server: solve and baseline), all on SEED_*:")
    rep.lines.append("  " + ", ".join(roles))
    _check_model(rep, "runtime", "SEED_", s.model, production)
    if s.verifier_model is not None:  # MCP server: the blind verifier on its own model
        _check_model(rep, "verifier", "SEED_VERIFIER_", s.verifier_model, production)
    rep.lines.append("Evaluation arms (seed-chain-eval):")
    _check_model(rep, "team", "SEED_TEAM_", team, production)
    _check_model(rep, "baseline", "SEED_BASELINE_", baseline, production)
    _check_model(rep, "judge", "SEED_JUDGE_", judge, production)

    diff = [f for f in FAIRNESS_FIELDS if getattr(team, f) != getattr(baseline, f)]
    if diff:
        rep.errors.append("unfair comparison: team and baseline differ in " + ", ".join(diff))
    else:
        rep.lines.append("Fairness: team and baseline use identical model and generation settings")
    if judge.provider != "mock":
        if judge.model == team.model or judge.model == baseline.model:
            rep.errors.append("judge: SEED_JUDGE_MODEL must differ from the team/baseline model")
        jkey = judge.api_key.get_secret_value()
        if jkey and jkey in (team.api_key.get_secret_value(), baseline.api_key.get_secret_value()):
            rep.errors.append("judge: SEED_JUDGE_API_KEY must be a separate key from SEED_API_KEY")

    rep.lines.append(f"Search: SEED_SEARCH={s.search}")
    rep.lines.append(
        "  evaluation: closed-book, allowed" if s.search == "none" else
        "  evaluation: seed-chain-eval REFUSES to run (the baseline has no search; not like for like)"
    )  # fmt: skip
    rep.lines.append(
        f"Budget: SEED_MAX_CALLS_PER_JOB={s.max_calls_per_job} model request attempts per job "
        "(retries included; hard maximum 120; not a spending limit)"
    )
    if s.search not in ("none", "searxng", "tavily"):
        rep.errors.append(f"SEED_SEARCH must be none, searxng or tavily, not {s.search!r}")
    elif s.search == "tavily" and not s.search_api_key.get_secret_value():
        rep.missing.append("search: SEED_TAVILY_API_KEY")
    elif s.search == "searxng" and not s.search_url:
        rep.errors.append("search: SEED_SEARCH=searxng needs SEED_SEARCH_URL")
    elif s.search == "none" and require_search:
        rep.errors.append("search is required (--require-search) but SEED_SEARCH=none")
    if s.search_api_key.get_secret_value():
        rep.lines.append("  SEED_TAVILY_API_KEY: set")
    return rep


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Offline Seed Chain configuration check")
    ap.add_argument("--production", action="store_true",
                    help="public deployment rules: https only, no local model URLs")  # fmt: skip
    ap.add_argument("--require-search", action="store_true", help="fail if search is disabled")
    args = ap.parse_args(argv)
    try:
        rep = check(args.production, args.require_search)
    except ValueError as e:  # e.g. a non-integer SEED_* limit
        print(f"{INVALID}\n  {e}")
        return 1
    print("\n".join(rep.lines))
    for label, items in (("ERROR", rep.errors), ("MISSING", rep.missing)):
        for item in items:
            print(f"{label}: {item}")
    print(rep.status + ("" if rep.status != READY_LIVE else " (configuration only; nothing was "
                                                           "contacted)"))  # fmt: skip
    return {INVALID: 1, MISSING: 2}.get(rep.status, 0)


if __name__ == "__main__":
    sys.exit(main())
