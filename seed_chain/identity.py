"""Provider and model identity of every evaluation model call (MP11 N1, N6).

Each settled call gets an `identity` record. A request body that asks for a pinned provider
proves nothing about what served it: only what the reply reports counts. States:

- verified:   the reply reports the expected value.
- unverified: there is nothing to verify against (no provider pinned, or not an OpenRouter
              endpoint, where no routing is sent).
- mismatch:   the reply reports a different value (including a model snapshot that differs
              from the first verified snapshot of this experiment: `snapshot_drift`).
- unknown:    the reply does not report it (absent field, or a failed call with no reply).

Absence is never turned into `verified`. OpenRouter replies report `provider` but not the
quantization, so `quantization_verification` is `unknown` unless a reply ever reports it.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from seed_chain.config import ModelConfig
from seed_chain.provider import _norm, is_ollama, model_matches

POLICY_VERSION = "identity-policy-v1"
VERIFIED, UNVERIFIED, MISMATCH, UNKNOWN = "verified", "unverified", "mismatch", "unknown"
# an arm run in which no call returned an answer (or no call was made): nothing to verify, and
# its outcome is a failure, not an identity violation (a reported mismatch still counts)
NOT_APPLICABLE = "not_applicable"
ACCEPTABLE = (VERIFIED, NOT_APPLICABLE)
DEVELOPMENT, PRIMARY = "development", "primary"


def call_identity(cfg: ModelConfig, rec: dict[str, Any]) -> dict[str, Any]:
    model, served = rec.get("response_model"), rec.get("response_provider")
    answered = rec.get("total_tokens") is not None or model is not None or served is not None
    reasons: list[str] = []
    if not isinstance(model, str) or not model:
        model_v = UNKNOWN
        reasons.append("reply named no model" if answered else "no reply metadata (call failed)")
    elif model_matches(cfg.model, model, ollama=is_ollama(cfg)):
        model_v = VERIFIED
    else:
        model_v = MISMATCH
        reasons.append(f"reply names model {model!r}, not {cfg.model!r}")
    pinned = sorted({_norm(s.split("/")[0]) for s in cfg.provider_order})
    if not cfg.is_openrouter:
        provider_v = UNVERIFIED
        reasons.append("not an OpenRouter endpoint: no provider routing to verify")
    elif not pinned:
        provider_v = UNVERIFIED
        reasons.append("no provider pinned")
    elif not isinstance(served, str) or not served:
        provider_v = UNKNOWN
        reasons.append("reply did not report the serving provider")
    elif _norm(served) in pinned:
        provider_v = VERIFIED
    else:
        provider_v = MISMATCH
        reasons.append(f"served by {served!r}, not the pinned {pinned}")
    first = _norm(cfg.provider_order[0].split("/")[0]) if cfg.provider_order else None
    return {
        "requested_model": cfg.model,
        "returned_model": model,
        "requested_provider": list(cfg.provider_order) if cfg.is_openrouter else None,
        "requested_quantizations": list(cfg.quantizations) if cfg.is_openrouter else None,
        "returned_provider": served,
        "provider_verification": provider_v,
        "model_verification": model_v,
        "quantization_verification": UNKNOWN,  # not reported in OpenRouter chat replies
        # served by a provider other than the first in the order: fallback routing happened
        "fallback_reported": (
            None
            if not (cfg.is_openrouter and first and isinstance(served, str) and served)
            else _norm(served) != first
        ),
        "snapshot_drift": False,
        "reasons": reasons,
    }


class IdentityGuard:
    """Shared by every application-model arm of one experiment (the judge gets its own, so
    its identity is tracked separately). The first verified snapshot of each requested model
    is the experiment's snapshot; any later different one is drift (a mismatch).

    development: records everything, stops nothing. primary: `check` returns why a successful
    reply is not verified (provider and model both `verified`, no drift), and the Runner then
    stops the job. Failed calls are recorded but cannot halt on `unknown` (they returned no
    answer); a failed reply that reports a mismatch does halt."""

    def __init__(self, policy: str = DEVELOPMENT) -> None:
        if policy not in (DEVELOPMENT, PRIMARY):
            raise ValueError(f"unknown identity policy {policy!r}")
        self.policy = policy
        self.snapshots: dict[str, str] = {}  # requested model -> first verified returned id

    def seed(self, calls: list[dict[str, Any]]) -> None:
        """Re-establish snapshots from calls of reused (resumed) rows, in order."""
        for c in calls:
            i = c.get("identity") or {}
            if i.get("model_verification") == VERIFIED and not i.get("snapshot_drift"):
                self.snapshots.setdefault(i["requested_model"], i["returned_model"])

    def check(self, cfg: ModelConfig, rec: dict[str, Any]) -> str | None:
        ident = call_identity(cfg, rec)
        if ident["model_verification"] == VERIFIED:
            first = self.snapshots.setdefault(cfg.model, ident["returned_model"])
            if ident["returned_model"] != first:
                ident.update(model_verification=MISMATCH, snapshot_drift=True)
                ident["reasons"].append(
                    f"snapshot drift: {ident['returned_model']!r} after {first!r}"
                )
        rec["identity"] = ident
        if self.policy != PRIMARY:
            return None
        failed = bool(rec.get("failure"))  # checked before the call is settled
        statuses = (ident["provider_verification"], ident["model_verification"])
        if MISMATCH in statuses or (not failed and statuses != (VERIFIED, VERIFIED)):
            return "identity not verified: " + "; ".join(ident["reasons"] or ["unverified"])
        return None


def arm_identity(calls: list[dict[str, Any]]) -> dict[str, Any]:
    """One arm's identity over its calls. `verified` only when every call that returned an
    answer is verified for both provider and model and no call reports a mismatch;
    `not_applicable` when no call returned an answer and none reported a mismatch."""
    ids = [c.get("identity") for c in calls]
    answered = [i for c, i in zip(calls, ids, strict=True)
                if c.get("outcome") not in ("provider_error", "budget_exhausted")]  # fmt: skip
    if any(i is None for i in ids):
        status = UNKNOWN  # calls recorded without an identity check (older results)
    elif any(MISMATCH in (i["provider_verification"], i["model_verification"]) for i in ids):
        status = MISMATCH
    elif not answered:
        status = NOT_APPLICABLE
    elif all(i["provider_verification"] == i["model_verification"] == VERIFIED for i in answered):
        status = VERIFIED
    elif any(UNKNOWN in (i["provider_verification"], i["model_verification"]) for i in answered):
        status = UNKNOWN
    else:
        status = UNVERIFIED
    known = [i for i in ids if i]
    return {
        "status": status,
        "calls": len(calls),
        "provider": dict(Counter(i["provider_verification"] for i in known)),
        "model": dict(Counter(i["model_verification"] for i in known)),
        "returned_models": sorted({i["returned_model"] for i in known if i["returned_model"]}),
        "returned_providers": sorted(
            {i["returned_provider"] for i in known if i["returned_provider"]}
        ),  # fmt: skip
        "fallback_reported": sum(bool(i.get("fallback_reported")) for i in known),
        "snapshot_drift": any(i.get("snapshot_drift") for i in known),
        "reasons": sorted({r for i in known for r in i["reasons"]}),
    }


def manifest(policy: str) -> dict[str, Any]:
    return {
        "version": POLICY_VERSION,
        "policy": policy,
        "states": [VERIFIED, UNVERIFIED, MISMATCH, UNKNOWN],
        "verified_requires": "every application-model reply reports the pinned provider and the "
        "configured model (exact id, a valid dated snapshot of it, or Ollama name:latest), and "
        "the same exact snapshot as the experiment's first verified reply",
        "quantization": "requested only; OpenRouter replies do not report it (unknown)",
        "primary_enforcement": "the first unverified reply stops the job; the item is "
        "`unverified` and excluded from verified primary metrics; the run stops",
    }
