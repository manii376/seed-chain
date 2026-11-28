"""Evaluation arm C: the token-budget-matched baseline.

A single model given (approximately) the team's reported token budget. It writes independent
candidate answers with the baseline prompt (same model, routing, reasoning, temperature and
shared answer format), each with its own deterministic seed, then asks the same model to pick
one (self-consistency selection). It receives only the original request, its own candidates,
the target token budget and arm A's token count as a size estimate. It never sees the team's
answer, claims, evidence, verification or trace.

Matching is on reported tokens only: prompt + completion tokens, as the provider reported them,
over every call of the arm (the selection call and failed calls included) against arm B's
total for the item. Equal token counts do not establish equal underlying compute: provider-side
processing, caching and reasoning execution may differ, and cost and latency are measured
separately. An item outside the tolerance, or with any call of unknown usage, is
`budget_matched: false` and is never presented as token-budget-matched.

Before each further candidate the controller reserves what the selection would need: its
estimated tokens times the maximum selector attempts, and the selector's worst-case request
attempts (each logical call may use up to max_retries + 1 HTTP attempts). It stops when the
candidate plus that reservation would overshoot the token limit or the request-attempt budget.

(The module and the result keys keep the earlier name `equal_budget` so stored results stay
readable; the label and protocol say token-budget-matched.)
"""

from __future__ import annotations

from fractions import Fraction
from statistics import mean
from typing import Any

from seed_chain.models import SelectorVerdict
from seed_chain.prompts import wrap_data
from seed_chain.provider import BudgetExceeded, IdentityUnverified, ProviderError, Runner

LABEL = "token-budget-matched baseline"
CONTROLLER_VERSION = "token-budget-matched-v2"
MATCHING_CALCULATION = "token-match-exact-v1"  # exact rational comparison; rounding for display
TOLERANCE = 0.05  # maximum |actual - target| / target for an item to count as matched
MAX_CANDIDATES = 60  # also bounded by the per-job request-attempt budget
# Every candidate is shown to the selector in one prompt, which must fit the model's context:
# Qwen3-14B has 40,960 tokens and keeps 8,192 for output, so prompts stay under 30,000.
MAX_SELECTOR_PROMPT_TOKENS = 30_000
MAX_FAILED_CANDIDATES = 3  # stop after this many failed candidate calls
SELECTOR_OVERHEAD_TOKENS = 600  # planning estimate of the selector's own template and reply
# Logical selector calls (1 = no JSON re-ask). Each is reserved in full, so a re-ask can never
# overshoot; an invalid selector reply then fails the arm for that item (recorded, not hidden).
SELECTOR_MAX_ATTEMPTS = 1
SEED_OFFSET = 1000  # candidate i uses seed base + SEED_OFFSET + i (arm A uses the base seed)


def candidate_seed(base_seed: int | None, index: int) -> int | None:
    """Deterministic and reproducible; never derived from a runtime hash."""
    return None if base_seed is None else base_seed + SEED_OFFSET + index


def manifest(selector_attempts: int = SELECTOR_MAX_ATTEMPTS) -> dict[str, Any]:
    return {
        "label": LABEL,
        "controller_version": CONTROLLER_VERSION,
        "matching_calculation": MATCHING_CALCULATION,
        "matched_on": "reported application-model tokens (prompt + completion), all calls of "
        "arm C including the selection call and failed calls, against arm B's total for the item",
        "not_matched": "underlying compute, provider-side processing, reasoning execution, cost "
        "and latency (the last two are measured and reported separately)",
        "tolerance": TOLERANCE,
        "tolerance_rule": "matched iff usage is known for every call and "
        "|actual - target| <= tolerance * target, compared exactly (no rounding)",
        "max_candidates": MAX_CANDIDATES,
        "max_failed_candidates": MAX_FAILED_CANDIDATES,
        "selector_overhead_estimate_tokens": SELECTOR_OVERHEAD_TOKENS,
        "max_selector_prompt_tokens": MAX_SELECTOR_PROMPT_TOKENS,
        "selector_max_attempts": selector_attempts,
        "selector_reservation": "before each further candidate: selector tokens x "
        "selector_max_attempts, and selector_max_attempts x (max_retries + 1) request attempts",
        "unknown_usage": "no further candidate once any call's usage is unknown; the item is "
        "unmatched (a failed request is never assumed to be free)",
        "seed_policy": f"candidate i: base seed + {SEED_OFFSET} + i; selection: base seed",
        "candidate_prompt": "generalist_answer (same as arm A)",
        "selection_prompt": "self_consistency_selector",
        "inputs": "original request, own candidates, target tokens, arm A token count only",
    }


def _usage(runner: Runner) -> tuple[int, bool]:
    """(known total tokens of every call so far, whether any call's usage is unknown)."""
    totals = [c.get("total_tokens") for c in runner.usage.call_log]
    return sum(t for t in totals if t is not None), any(t is None for t in totals)


def within_tolerance(actual: int, target: int, tolerance: float) -> bool:
    """Exact: |actual - target| <= tolerance * target, with the tolerance read as its decimal
    string (0.05 -> 1/20), so 5.0039% is outside and exactly 5% is inside."""
    return abs(actual - target) <= Fraction(str(tolerance)) * target


async def run_equal_budget(
    runner: Runner,
    prompt: str,
    target_tokens: int,
    prior_tokens: int | None,
    base_seed: int | None,
    *,
    tolerance: float = TOLERANCE,
    max_candidates: int = MAX_CANDIDATES,
    selector_attempts: int = SELECTOR_MAX_ATTEMPTS,
) -> dict[str, Any]:
    """Generate candidates within the budget, select one, and report the budget match. Raises
    ProviderError when no candidate (or no valid selection) could be produced."""
    limit = target_tokens * (1 + tolerance)
    per_call_attempts = runner.max_retries + 1  # worst case HTTP attempts of one logical call
    select_attempts = selector_attempts * per_call_attempts
    cands: list[dict[str, Any]] = []
    tried: list[dict[str, Any]] = []
    stop = "max_candidates"
    for index in range(max(1, max_candidates)):
        used, unknown = _usage(runner)
        if unknown:
            stop = "usage_unknown"  # cannot control a budget it cannot see
            break
        if cands and runner.attempts_left() < per_call_attempts + select_attempts:
            stop = "request_attempt_budget"  # the selection must stay possible
            break
        ok = [c for c in cands if c["total_tokens"] is not None]
        est_next = mean(c["total_tokens"] for c in ok) if ok else prior_tokens
        if cands and est_next is not None:
            est_prompt = mean(c["prompt_tokens"] for c in ok)
            est_select = (est_prompt + sum(c["completion_tokens"] for c in ok)
                          + est_next - est_prompt + SELECTOR_OVERHEAD_TOKENS)  # fmt: skip
            if used + est_next + est_select * selector_attempts > limit:
                stop = "budget"
                break
            if est_select > MAX_SELECTOR_PROMPT_TOKENS:  # includes the next candidate
                stop = "selector_context"  # one more candidate would not fit the selector
                break
        seed = candidate_seed(base_seed, index)
        n_before = len(runner.usage.call_log)
        try:
            text = await runner.text("generalist_answer", {"prompt": wrap_data(prompt)}, seed=seed)
        except IdentityUnverified:
            raise  # the primary-run policy stopped the job: never swallowed
        except BudgetExceeded:
            stop = "request_attempt_budget"
            break
        except ProviderError as e:
            rec = runner.usage.call_log[-1] if len(runner.usage.call_log) > n_before else {}
            tried.append({"index": index, "seed": seed, "ok": False, "error": str(e)[:300],
                          "total_tokens": rec.get("total_tokens"),
                          "request_attempts": rec.get("request_attempts"),
                          "transport_attempts": rec.get("transport_attempts")})  # fmt: skip
            if sum(not t["ok"] for t in tried) >= MAX_FAILED_CANDIDATES:
                stop = "failures"
                break
            continue
        rec = runner.usage.call_log[-1]
        c = {"index": index, "seed": seed, "ok": True, "text": text,
             "prompt_tokens": rec.get("prompt_tokens"), "completion_tokens": rec.get("completion_tokens"),
             "total_tokens": rec.get("total_tokens")}  # fmt: skip
        cands.append(c)
        tried.append({k: v for k, v in c.items() if k != "text"})
    if not cands:
        raise ProviderError(f"token-budget-matched arm: no candidate answer ({stop})")
    selection: dict[str, Any]
    if len(cands) == 1:
        chosen = cands[0]
        selection = {"called": False, "reason": "only one candidate fitted the budget"}
    else:
        v = await runner.json(
            "self_consistency_selector",
            {"prompt": wrap_data(prompt),
             "candidates_json": [{"number": i + 1, "answer": c["text"]} for i, c in enumerate(cands)]},
            SelectorVerdict,
            max_attempts=selector_attempts,
        )  # fmt: skip
        if not 1 <= v.selected <= len(cands):
            raise ProviderError(
                f"token-budget-matched arm: selector chose {v.selected}, not 1-{len(cands)}"
            )
        chosen = cands[v.selected - 1]
        selection = {"called": True, "selected": v.selected, "reason": v.reason[:500]}
    actual, unknown = _usage(runner)
    deviation = None if unknown else actual - target_tokens
    matched = not unknown and within_tolerance(actual, target_tokens, tolerance)
    return {
        "answer": chosen["text"],
        "candidates": tried,
        "candidates_ok": len(cands),
        "selection": selection,
        "budget": {
            "label": LABEL,
            "target_tokens": target_tokens,
            "actual_tokens": None if unknown else actual,
            "deviation_tokens": deviation,
            # display only: the match above is decided on the exact numbers
            "deviation_pct": None
            if deviation is None
            else round(100 * deviation / target_tokens, 2),
            "tolerance_pct": tolerance * 100,
            "budget_matched": matched,
            "stop_reason": stop,
            "unmatched_reason": None
            if matched
            else (
                "usage unknown for at least one call"
                if unknown
                else "over budget"
                if deviation > 0
                else "under budget"
            ),
            "logical_calls": runner.usage.calls,
            "provider_request_attempts": runner.usage.provider_request_attempts,
        },  # fmt: skip
    }
