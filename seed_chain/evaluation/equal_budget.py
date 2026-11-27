"""Evaluation arm C: a single model given (approximately) the team's inference budget.

The comparator writes independent candidate answers with the baseline prompt (same model,
routing, reasoning, temperature and shared answer format), each with its own deterministic seed,
then asks the same model to pick one (self-consistency selection). It receives only the original
request, its own candidates, the target token budget and arm A's token count as a size
estimate. It never sees the team's answer, claims, evidence, verification or trace.

Budget: matched on total application-model tokens (prompt + completion, as the provider reported
them) across every call of the arm, the selection call and failed calls included. Before each
candidate, the controller estimates what it and the selection call that follows would add, and
stops when that would overshoot the target by more than the tolerance. The final deviation is
reported. An item outside the tolerance, or with any call of unknown usage, is
`budget_matched: false` and is never presented as equal-budget.
"""

from __future__ import annotations

from statistics import mean
from typing import Any

from seed_chain.models import SelectorVerdict
from seed_chain.prompts import wrap_data
from seed_chain.provider import BudgetExceeded, ProviderError, Runner

CONTROLLER_VERSION = "equal-budget-v1"
TOLERANCE = 0.05  # maximum |actual - target| / target for an item to count as budget-matched
MAX_CANDIDATES = 60  # also bounded by the per-job call budget (one call kept for selection)
# Every candidate is shown to the selector in one prompt, which must fit the model's context:
# Qwen3-14B has 40,960 tokens and keeps 8,192 for output, so prompts stay under 30,000.
MAX_SELECTOR_PROMPT_TOKENS = 30_000
MAX_FAILED_CANDIDATES = 3  # stop after this many failed candidate calls
SELECTOR_OVERHEAD_TOKENS = 600  # planning estimate of the selector's own template and reply
SEED_OFFSET = 1000  # candidate i uses seed base + SEED_OFFSET + i (arm A uses the base seed)


def candidate_seed(base_seed: int | None, index: int) -> int | None:
    """Deterministic and reproducible; never derived from a runtime hash."""
    return None if base_seed is None else base_seed + SEED_OFFSET + index


def manifest() -> dict[str, Any]:
    return {
        "controller_version": CONTROLLER_VERSION,
        "matched_on": "total application-model tokens (prompt + completion), all calls of arm C "
        "including the selection call and failed calls, against arm B's total for the item",
        "tolerance": TOLERANCE,
        "max_candidates": MAX_CANDIDATES,
        "max_failed_candidates": MAX_FAILED_CANDIDATES,
        "selector_overhead_estimate_tokens": SELECTOR_OVERHEAD_TOKENS,
        "max_selector_prompt_tokens": MAX_SELECTOR_PROMPT_TOKENS,
        "seed_policy": f"candidate i: base seed + {SEED_OFFSET} + i; selection: base seed",
        "candidate_prompt": "generalist_answer (same as arm A)",
        "selection_prompt": "self_consistency_selector",
        "inputs": "original request, own candidates, target tokens, arm A token count only",
    }


def _usage(runner: Runner) -> tuple[int, bool]:
    """(known total tokens of every call so far, whether any call's usage is unknown)."""
    totals = [c.get("total_tokens") for c in runner.usage.call_log]
    return sum(t for t in totals if t is not None), any(t is None for t in totals)


async def run_equal_budget(
    runner: Runner,
    prompt: str,
    target_tokens: int,
    prior_tokens: int | None,
    base_seed: int | None,
    *,
    tolerance: float = TOLERANCE,
    max_candidates: int = MAX_CANDIDATES,
) -> dict[str, Any]:
    """Generate candidates within the budget, select one, and report the budget match. Raises
    ProviderError when no candidate (or no valid selection) could be produced."""
    limit = target_tokens * (1 + tolerance)
    cap = max(1, min(max_candidates, runner.max_calls - 1))  # leave one call for the selection
    cands: list[dict[str, Any]] = []
    tried: list[dict[str, Any]] = []
    stop = "max_candidates"
    for index in range(cap):
        used, unknown = _usage(runner)
        if unknown:
            stop = "usage_unknown"  # cannot control a budget it cannot see
            break
        ok = [c for c in cands if c["total_tokens"] is not None]
        est_next = mean(c["total_tokens"] for c in ok) if ok else prior_tokens
        if cands and est_next is not None:
            est_prompt = mean(c["prompt_tokens"] for c in ok)
            est_select = (est_prompt + sum(c["completion_tokens"] for c in ok)
                          + est_next - est_prompt + SELECTOR_OVERHEAD_TOKENS)  # fmt: skip
            if used + est_next + est_select > limit:
                stop = "budget"
                break
            if est_select > MAX_SELECTOR_PROMPT_TOKENS:  # includes the next candidate
                stop = "selector_context"  # one more candidate would not fit the selector
                break
        seed = candidate_seed(base_seed, index)
        n_before = len(runner.usage.call_log)
        try:
            text = await runner.text("generalist_answer", {"prompt": wrap_data(prompt)}, seed=seed)
        except BudgetExceeded:
            stop = "call_budget"
            break
        except ProviderError as e:
            rec = runner.usage.call_log[-1] if len(runner.usage.call_log) > n_before else {}
            tried.append({"index": index, "seed": seed, "ok": False, "error": str(e)[:300],
                          "total_tokens": rec.get("total_tokens")})  # fmt: skip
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
        raise ProviderError(f"equal-budget arm: no candidate answer ({stop})")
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
        )  # fmt: skip
        if not 1 <= v.selected <= len(cands):
            raise ProviderError(
                f"equal-budget arm: selector chose {v.selected}, not 1-{len(cands)}"
            )
        chosen = cands[v.selected - 1]
        selection = {"called": True, "selected": v.selected, "reason": v.reason[:500]}
    actual, unknown = _usage(runner)
    deviation = None if unknown else actual - target_tokens
    pct = None if deviation is None else round(100 * deviation / target_tokens, 2)
    matched = pct is not None and abs(pct) <= tolerance * 100
    return {
        "answer": chosen["text"],
        "candidates": tried,
        "candidates_ok": len(cands),
        "selection": selection,
        "budget": {
            "target_tokens": target_tokens,
            "actual_tokens": None if unknown else actual,
            "deviation_tokens": deviation,
            "deviation_pct": pct,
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
        },  # fmt: skip
    }
