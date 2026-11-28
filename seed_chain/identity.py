"""Provider and model identity of every evaluation model call (MP11 N1, N6; MP13 I-3).

Each settled call gets an `identity` record with explicit requested and returned fields for the
model, the provider and the quantization, and one verification status for each. A request body
that asks for a pinned provider proves nothing about what served it: only what the reply
reports counts. Call-level statuses:

- verified:       independently supported by returned metadata.
- unknown:        a reply arrived but the evidence is unavailable (the field is absent).
- mismatch:       returned evidence conflicts with the request (including a model snapshot that
                  differs from the experiment's first verified snapshot: `snapshot_drift`).
- not_applicable: nothing can be checked: no response was received, or nothing was requested
                  to check against (no pinned provider, no requested quantization, or not an
                  OpenRouter endpoint).

Absence is never turned into `verified`. OpenRouter replies report `provider` but no
quantization, so `returned_quantization` is always null and a requested quantization is
`unknown`: a reply served by DeepInfra does not show that fp8 was used. The requested
quantization is never copied into the returned field.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from seed_chain.config import ModelConfig
from seed_chain.provider import _norm, is_ollama, model_matches

POLICY_VERSION = "identity-policy-v2"
VERIFIED, MISMATCH, UNKNOWN = "verified", "mismatch", "unknown"
NOT_APPLICABLE = "not_applicable"
# arm level only: replies arrived and none conflicted, but some identity was not pinned to check
UNVERIFIED = "unverified"
ACCEPTABLE = (VERIFIED, NOT_APPLICABLE)  # arm-level states that do not stop a primary run
DEVELOPMENT, PRIMARY = "development", "primary"
P = "provider_verification_status"
M = "model_verification_status"
Q = "quantization_verification_status"


def call_identity(cfg: ModelConfig, rec: dict[str, Any]) -> dict[str, Any]:
    model, served = rec.get("response_model"), rec.get("response_provider")
    answered = rec.get("total_tokens") is not None or model is not None or served is not None
    pinned = (
        sorted({_norm(s.split("/")[0]) for s in cfg.provider_order}) if cfg.is_openrouter else []
    )
    quant = list(cfg.quantizations) if cfg.is_openrouter else []
    reasons: list[str] = []
    if not answered:
        model_v = provider_v = quant_v = NOT_APPLICABLE
        reasons.append("no response received: identity cannot be checked")
    else:
        if not isinstance(model, str) or not model:
            model_v = UNKNOWN
            reasons.append("reply named no model")
        elif model_matches(cfg.model, model, ollama=is_ollama(cfg)):
            model_v = VERIFIED
        else:
            model_v = MISMATCH
            reasons.append(f"reply names model {model!r}, not {cfg.model!r}")
        if not cfg.is_openrouter:
            provider_v = NOT_APPLICABLE
            reasons.append("not an OpenRouter endpoint: no provider routing to verify")
        elif not pinned:
            provider_v = NOT_APPLICABLE
            reasons.append("no provider pinned")
        elif not isinstance(served, str) or not served:
            provider_v = UNKNOWN
            reasons.append("reply did not report the serving provider")
        elif _norm(served) in pinned:
            provider_v = VERIFIED
        else:
            provider_v = MISMATCH
            reasons.append(f"served by {served!r}, not the pinned {pinned}")
        quant_v = UNKNOWN if quant else NOT_APPLICABLE  # no reply field reports quantization
    first = _norm(cfg.provider_order[0].split("/")[0]) if pinned else None
    return {
        "requested_model": cfg.model,
        "returned_model": model,
        M: model_v,
        "requested_provider": list(cfg.provider_order) if cfg.is_openrouter else None,
        "returned_provider": served,
        P: provider_v,
        "requested_quantization": quant or None,
        "returned_quantization": None,  # never reported by the provider; never the request
        Q: quant_v,
        # served by a provider other than the first in the order: fallback routing happened
        "fallback_reported": (
            None if not (first and isinstance(served, str) and served) else _norm(served) != first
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
            if i.get(M) == VERIFIED and not i.get("snapshot_drift"):
                self.snapshots.setdefault(i["requested_model"], i["returned_model"])

    def check(self, cfg: ModelConfig, rec: dict[str, Any]) -> str | None:
        ident = call_identity(cfg, rec)
        if ident[M] == VERIFIED:
            first = self.snapshots.setdefault(cfg.model, ident["returned_model"])
            if ident["returned_model"] != first:
                ident.update({M: MISMATCH, "snapshot_drift": True})
                ident["reasons"].append(
                    f"snapshot drift: {ident['returned_model']!r} after {first!r}"
                )
        rec["identity"] = ident
        if self.policy != PRIMARY:
            return None
        failed = bool(rec.get("failure"))  # checked before the call is settled
        statuses = (ident[P], ident[M])  # quantization cannot be verified: never required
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
    elif any(MISMATCH in (i[P], i[M]) for i in ids):
        status = MISMATCH
    elif not answered:
        status = NOT_APPLICABLE
    elif all(i[P] == i[M] == VERIFIED for i in answered):
        status = VERIFIED
    elif any(UNKNOWN in (i[P], i[M]) for i in answered):
        status = UNKNOWN
    else:
        status = UNVERIFIED
    known = [i for i in ids if i]
    return {
        "status": status,
        "calls": len(calls),
        "provider": dict(Counter(i[P] for i in known)),
        "model": dict(Counter(i[M] for i in known)),
        "quantization": dict(Counter(i[Q] for i in known)),
        "requested_quantization": sorted(
            {q for i in known for q in i["requested_quantization"] or []}
        ),
        "returned_quantization": None,  # no reply reports it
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
        "call_states": [VERIFIED, UNKNOWN, MISMATCH, NOT_APPLICABLE],
        "arm_states": [VERIFIED, UNKNOWN, MISMATCH, NOT_APPLICABLE, UNVERIFIED],
        "verified_requires": "every application-model reply reports the pinned provider and the "
        "configured model (exact id, a valid dated snapshot of it, or Ollama name:latest), and "
        "the same exact snapshot as the experiment's first verified reply",
        "quantization": "requested only; OpenRouter replies do not report it, so "
        "returned_quantization is null and its status unknown; never required for `verified`",
        "primary_enforcement": "the first unverified reply stops the job; the item is "
        "`unverified` and excluded from verified primary metrics; the run stops",
    }
