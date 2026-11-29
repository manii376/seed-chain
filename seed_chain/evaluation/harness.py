"""Three-arm evaluation harness: standard baseline (A), Seed Chain team (B) and a
token-budget-matched single-model baseline (C), with optional team ablation arms.

Every pair is judged blind in both answer orders, under neutral labels "Answer 1"/"Answer 2".
Team fallbacks to the baseline are never counted as team answers. Every preregistered item keeps
an outcome for every arm, and every rate states its numerator and denominator. Every number
written is computed from the runs made here. Mock runs are flagged and are not evidence of
quality. Development runs are never preregistered primary experiments. The protocol is in
docs/EVALUATION_PROTOCOL.md.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import random
import re
import subprocess  # noqa: S404 - only `git rev-parse HEAD`
import sys
import time
import uuid
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from seed_chain import answer_format, identity
from seed_chain import attempt_ledger as al
from seed_chain.config import (
    ModelConfig,
    Settings,
    first_pass_calls,
    judge_from_env,
    load_settings,
    model_from_env,
)
from seed_chain.contracts import LeakReport
from seed_chain.evaluation import equal_budget, prereg
from seed_chain.models import PairwiseVerdict
from seed_chain.pipeline import ABLATIONS, Pipeline
from seed_chain.prompts import PROMPT_DIR, PROMPT_NAMES, load_prompt, wrap_data
from seed_chain.provider import CallHook, Provider, ProviderError, Runner, make_provider
from seed_chain.search import NullSearch, SearchTool, make_search

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_PROMPTS = ROOT / "benchmarks" / "prompts.jsonl"
BASELINE = "baseline"  # arm A
TEAM = "team"  # arm B
EQUAL = "equal_budget"  # arm C: the token-budget-matched baseline (key kept for old results)
CORE = (BASELINE, TEAM, EQUAL)
LABELS = {BASELINE: "A: standard baseline", TEAM: "B: Seed Chain team",
          EQUAL: f"C: {equal_budget.LABEL}"}  # fmt: skip
PROTOCOL_VERSION = "three-arm-double-order-v3"
DEVELOPMENT, PRIMARY = identity.DEVELOPMENT, identity.PRIMARY
# Versions of every result-affecting calculation: recorded and checked on resume.
VERSIONS = {
    "pairwise_aggregation": "pairwise-all-items-v2",
    "common_items_aggregation": "common-items-v2",
    "completed_only_aggregation": "completed-only-v1",
    "completion_grade": "completion-grade-v1",
    "judge_labels": "neutral-answer-1-2-v1",
    "position_disagreement": "disagreement-explicit-denominator-v1",
    "answer_format": answer_format.VERSION,
    "answer_join": answer_format.JOIN_VERSION,
    "token_matching": equal_budget.MATCHING_CALCULATION,
    "selector_reservation": equal_budget.CONTROLLER_VERSION,
    "identity_policy": identity.POLICY_VERSION,
    "request_attempt_accounting": "provider-request-attempts-v1",
    "discarded_work_accounting": "discarded-work-v2",
    "segment_identity": "segment-id-v1",
    "attempt_ledger": al.VERSION,
    "attempt_accounting": "attempt-id-union-v1",
    "unknown_usage_report": "unknown-usage-v1",
    "answer_layout": answer_format.LAYOUT_VERSION,
    "claim_judge_input": answer_format.JUDGE_INPUT_VERSION,
    "preregistration_gate": prereg.GATE_VERSION,
}
JUDGE_AGENTS = {"unsupported_claim_judge", "pairwise_judge"}  # calls made by the judge model
# Stage statuses of a clean team run; anything else in a completed run is degradation.
CLEAN_STAGE_STATUSES = {"completed", "skipped"}
CALL_SAVE_INTERVAL_S = 1.0  # min gap between per-call checkpoint writes (arm-level writes: always)
USAGE_NOTES = (
    "Token counts are as reported by the provider (null where it reported none; sums are then "
    "lower bounds and tokens_complete is false). Thinking models served by Ollama include their "
    "thinking in completion_tokens and do not report reasoning tokens separately "
    "(reasoning_tokens null); reasoning_chars is the size of the separate thinking text."
)
UNCERTAINTY = re.compile(
    r"assum|unknown|not (?:specified|stated|given|provided|known)|depends on|missing|"
    r"(?:did not|didn't|don't|do not) (?:say|mention|specify|know)|not enough information|"
    r"would need|need to know|uncertain|unclear",
    re.IGNORECASE,
)


# ---------------------------------------------------------------- pure helpers


def split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+", text or "")
    return [p.strip(" -*\t") for p in parts if p.strip(" -*\t")]


def key_point_coverage(text: str, key_points: list[str]) -> float | None:
    """Heuristic: a key point is covered if any `|`-separated alternative occurs (case-insensitive)."""
    if not key_points:
        return None
    low = (text or "").lower()
    hit = sum(any(alt.strip().lower() in low for alt in kp.split("|")) for kp in key_points)
    return hit / len(key_points)


def handles_uncertainty(text: str) -> bool:
    """Heuristic: assumptions section / explicit unknown / assumption language present."""
    return bool(UNCERTAINTY.search(text or ""))


def _stage_measured(stages: dict[str, Any], name: str, skipped_ok: bool = False) -> bool:
    """Whether a metric derived from this stage is a measurement (results without stages: yes)."""
    if not stages:
        return True
    ok = {"completed", "partial"} | ({"skipped"} if skipped_ok else set())
    return stages.get(name, {}).get("status") in ok


def team_metrics(result: dict[str, Any]) -> dict[str, Any]:
    trail = {c["id"]: c for c in result.get("claim_trail", [])}
    stages = result.get("stages") or {}
    ok = {cid for cid, c in trail.items() if c["status"] in ("accepted", "assumption")}
    fa = result.get("final_answer")
    sents = (fa["answer"] + fa["assumptions_section"]) if fa else []
    revised = [c for c in trail.values() if c["revisions"] > 0]
    return {
        "claim_support_coverage": (
            sum(any(cid in ok for cid in s["claims"]) for s in sents) / len(sents)
            if sents
            else None
        ),
        # None, not 0, when the stage that would have found them did not run successfully
        "contradictions_found": (
            len(result.get("conflicts", []))
            if _stage_measured(stages, "consistency", skipped_ok=True)
            else None
        ),
        "revised_claims": len(revised),
        "revision_effectiveness": (
            sum(c["status"] == "accepted" for c in revised) / len(revised) if revised else None
        ),
        "baseline_claims_rejected": (
            sum(
                1 for c in trail.values() if c["origin"] == "baseline" and c["status"] == "rejected"
            )
            # needs claims (extract) and decisions on them (verification ran, or was ablated)
            if _stage_measured(stages, "extract")
            and _stage_measured(stages, "verification", skipped_ok=True)
            else None
        ),
        "claims": {
            s: sum(c["status"] == s for c in trail.values())
            for s in ("accepted", "assumption", "rejected", "pending")
        },
        "removed_sentences": len(result.get("removed_sentences", [])),
        "fallback_used": result.get("fallback") is not None,
        "fallback_reason": (result.get("fallback") or {}).get("reason"),
        "team_outcome": (result.get("outcome") or {}).get("team"),
        "stopped_kind": (result.get("stopped") or {}).get("kind"),
        "open_gaps": len(result.get("open_gaps", [])),
        "stage_status": {k: v.get("status") for k, v in stages.items()},
        **completion_grade(stages),
    }


def completion_grade(stages: dict[str, Any]) -> dict[str, Any]:
    """clean: every stage completed (or skipped by design, e.g. an ablation); degraded: any
    stage failed, partial, incomplete or never executed, even though an answer was returned."""
    bad = {k: v for k, v in stages.items() if v.get("status") not in CLEAN_STAGE_STATUSES}
    return {
        "completion_grade": "degraded" if bad else "clean",
        "degraded_stages": list(bad),
        "degraded_stage_count": len(bad),
        "degradation_reasons": [
            f"{k}: {v.get('status')}"
            + (
                f" ({str(v.get('error') or v.get('reason'))[:200]})"
                if v.get("error") or v.get("reason")
                else ""
            )
            for k, v in bad.items()
        ],  # fmt: skip
    }


POSITIONS = ("1", "2")  # judge-visible labels; A, B and C already name the experiment arms


def order_pair(rng: random.Random, first_arm: str, second_arm: str) -> dict[str, str]:
    """Randomise which arm is shown as "Answer 1". Returns {"1": arm, "2": arm}."""
    if rng.random() < 0.5:
        return {"1": first_arm, "2": second_arm}
    return {"1": second_arm, "2": first_arm}


def map_winner(winner: str, positions: dict[str, str]) -> str:
    """Map a judge verdict ("1"/"2"/"tie") back to the arm name (or "tie")."""
    return "tie" if winner == "tie" else positions[winner]


def safe_url(url: str) -> str:
    """Drop userinfo and query string, which may carry credentials."""
    p = urlsplit(url)
    host = p.hostname or ""
    if p.port:
        host += f":{p.port}"
    return urlunsplit((p.scheme, host, p.path, "", ""))


def public_cfg(cfg: ModelConfig) -> dict[str, Any]:
    return {
        "provider": cfg.provider,
        "model": cfg.model,
        "base_url": safe_url(cfg.base_url),
        "temperature": cfg.temperature,
        "max_tokens": cfg.max_tokens,
        "price_in_per_mtok": cfg.price_in_per_mtok,
        "price_out_per_mtok": cfg.price_out_per_mtok,
        # reproducibility settings: part of `arms`/`judge`, so resume refuses if any changes
        "json_mode": cfg.json_mode,
        "timeout_s": cfg.timeout_s,
        "seed": cfg.seed,
        "provider_order": cfg.provider_order,
        "quantizations": cfg.quantizations,
        "allow_fallbacks": cfg.allow_fallbacks,
        "reasoning": cfg.reasoning,
        "openrouter_fields_sent": cfg.is_openrouter,  # routing/reasoning go only to OpenRouter
    }


REPORTED_COST_KEYS = ("reported_cost_usd", "reported_cost_known_usd", "reported_cost_complete",
                      "calls_without_reported_cost")  # fmt: skip


def judge_report(r: Any) -> dict[str, Any]:
    """A judge runner's usage plus its provider-reported cost (complete or explicitly not)."""
    return {**r.usage.report(), **r.reported_cost()}


def cost_total(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Sum provider-reported cost over usage records. `usd` only when every record is complete;
    `known_usd` is then a lower bound, never presented as the total."""
    known = [x["reported_cost_known_usd"] for x in records if x.get("reported_cost_known_usd")]
    complete = bool(records) and all(x.get("reported_cost_complete") for x in records)
    return {
        "usd": round(sum(known), 10) if complete else None,
        "known_usd": round(sum(known), 10) if known else None,
        "complete": complete,
        "records": len(records),
        "incomplete_records": sum(1 for x in records if not x.get("reported_cost_complete")),
    }


def shares_key(judge: ModelConfig, *others: ModelConfig) -> bool:
    """True when the judge would spend on the same (non-empty) key as an answer-generating arm."""
    key = judge.api_key.get_secret_value()
    return bool(key) and any(key == o.api_key.get_secret_value() for o in others)


def git_commit() -> str | None:
    try:
        out = subprocess.run(  # noqa: S603
            ["git", "rev-parse", "HEAD"],  # noqa: S607
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else None


def load_items(path: Path, ids: list[str] | None, limit: int | None) -> list[dict[str, Any]]:
    items = [
        json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    if ids:
        unknown = set(ids) - {i["id"] for i in items}
        if unknown:
            raise SystemExit(f"unknown ids: {sorted(unknown)}")
        items = [i for i in items if i["id"] in ids]
    return items[:limit] if limit else items


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def prompt_versions() -> dict[str, Any]:
    """sha256 and temperature of every runtime prompt, plus the shared answer format."""
    return {
        "answer_format": {"version": answer_format.VERSION, "sha256": _sha256(answer_format.FORMAT_PATH)},
        "prompts": {n: {"sha256": _sha256(PROMPT_DIR / f"{n}.toml"),
                        "temperature": load_prompt(n).temperature} for n in PROMPT_NAMES},
    }  # fmt: skip


def benchmark_manifest(path: Path, items: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "file": str(path),
        "sha256": _sha256(path),
        "items": len(items),
        "fields": sorted({k for i in items for k in i}),
        "note": "Benchmark items, references and scoring fields must be committed (and this hash "
        "recorded) before a primary run; see docs/EVALUATION_PROTOCOL.md.",
    }


ITEM_LISTS = ("key_points", "caveats", "constraints", "expected_answers")


def validate_items(items: list[dict[str, Any]]) -> None:
    seen = set()
    for i in items:
        if not isinstance(i.get("id"), str) or not i["id"] or i["id"] in seen:
            raise SystemExit(f"benchmark: missing or duplicate id {i.get('id')!r}")
        seen.add(i["id"])
        if not isinstance(i.get("prompt"), str) or not i["prompt"].strip():
            raise SystemExit(f"benchmark {i['id']}: prompt must be a non-empty string")
        for k in ITEM_LISTS:
            if k in i and not (isinstance(i[k], list) and all(isinstance(x, str) for x in i[k])):
                raise SystemExit(f"benchmark {i['id']}: {k} must be a list of strings")
        for p in i.get("expected_answers", []):
            try:
                re.compile(p)
            except re.error as e:
                raise SystemExit(f"benchmark {i['id']}: bad expected_answers pattern {p!r}") from e


# ---------------------------------------------------------------- checkpoints

RUNNING, COMPLETED, INTERRUPTED, FAILED = "running", "completed", "interrupted", "failed"


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def reserve_path(out_dir: Path, ts: str) -> Path:
    """Claim a fresh result file with exclusive create, so no earlier evaluation is overwritten."""
    out_dir.mkdir(parents=True, exist_ok=True)
    n = 0
    while True:
        path = out_dir / (f"{ts}.json" if n == 0 else f"{ts}-{n}.json")
        try:
            with open(path, "x", encoding="utf-8"):
                return path
        except FileExistsError:
            n += 1


def write_atomic(path: Path, data: dict[str, Any]) -> None:
    """Write to a temp file, fsync, then replace: readers see the old or the new file, never half."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(5):  # Windows: a reader holding the file open blocks replace
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.1 * 2**attempt)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def resume_from(
    path: Path, metadata: dict[str, Any], items: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """Completed rows and the unfinished item's finished arms from an earlier checkpoint.
    Refuses unless the run is configured identically, so reused metrics stay comparable."""
    try:
        prior = json.loads(path.read_text(encoding="utf-8"))
        pm, rows = prior["metadata"], list(prior["rows"])
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise SystemExit(f"resume: cannot read checkpoint {path}: {e}") from e
    for k in RESUME_KEYS:
        if pm.get(k) != metadata[k]:
            raise SystemExit(f"resume: {k} differs from the checkpoint; start a fresh run")
    names = list(metadata["arms"])
    partial = (pm.get("progress") or {}).get("current_item")
    try:
        ok = all(_row_ok(r, names) for r in rows) and (
            partial is None
            or (
                isinstance(partial.get("id"), str)
                and isinstance(partial.get("arms"), dict)
                and set(partial["arms"]) <= set(names)
                and all(_arm_ok(a, n) for n, a in partial["arms"].items())
            )
        )
        if not ok:
            raise ValueError("unexpected structure")
        summarise(rows, names)  # reused rows must carry every field the summary reads
    except (ValueError, AttributeError, KeyError, TypeError) as e:
        raise SystemExit(f"resume: checkpoint {path} is malformed; start a fresh run") from e
    if [r["id"] for r in rows] != [i["id"] for i in items][: len(rows)]:
        raise SystemExit("resume: completed items are not a prefix of this run's items")
    metadata["resume_carryover"] = carryover(path, pm, partial)
    return rows, partial


def calls_record(calls: list[dict[str, Any]]) -> dict[str, Any]:
    """Usage of a list of settled call records. Unknown usage stays unknown (counted, never 0);
    the reported cost is complete only when every call reported one."""
    toks = [c.get("total_tokens") for c in calls]
    costs = [c.get("cost_reported") for c in calls]
    known = [x for x in costs if x is not None]
    return {
        "logical_calls": len(calls),
        "provider_request_attempts": sum(c.get("request_attempts") or 0 for c in calls),
        "total_tokens_known": sum(t for t in toks if t is not None),
        "calls_without_usage": sum(t is None for t in toks),
        "reported_cost_known_usd": round(sum(known), 10) if known else None,
        "reported_cost_complete": bool(costs) and len(known) == len(costs),
    }


def _split(calls: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    return {"generation": [c for c in calls if c.get("agent") not in JUDGE_AGENTS],
            "judge": [c for c in calls if c.get("agent") in JUDGE_AGENTS]}  # fmt: skip


def _ids(calls: list[dict[str, Any]]) -> list[str]:
    return sorted({a for c in calls for a in c.get("attempt_ids") or []})


def segment_id(e: dict[str, Any]) -> str:
    """Stable, collision-resistant id of one discarded-work segment: derived from its source run,
    item, arm, kind, state and attempt ids, so the same segment read again gets the same id and
    two segments with different attempts never share one. A segment without attempt ids (MP13
    and older checkpoints) is identified by its full content instead."""
    basis = {k: e.get(k) for k in ("source", "item", "arm", "kind", "state")}
    basis["attempt_ids"] = sorted(e.get("attempt_ids") or [])
    if not basis["attempt_ids"]:
        basis.update({k: e.get(k) for k in ("logical_calls", "provider_request_attempts",
                                            "total_tokens_known", "calls_without_usage",
                                            "reported_cost_known_usd")})  # fmt: skip
    digest = hashlib.sha256(json.dumps(basis, sort_keys=True, default=str).encode()).hexdigest()
    return ("seg-" if basis["attempt_ids"] else "legacy-") + digest[:32]


def _with_id(e: dict[str, Any], attempt_ids: list[str]) -> dict[str, Any]:
    e["attempt_ids"] = attempt_ids
    e["segment_id"] = segment_id(e)
    return e


def work_entries(source: Any, progress: dict[str, Any]) -> list[dict[str, Any]]:
    """Unfinished work in a checkpoint's progress, one entry per (item, arm or pair, kind):
    finished arms of the unfinished item, its finished comparisons, and the calls of the arm
    or judgment that was running. Each entry is keyed by the checkpoint that made the calls."""
    out = []
    cur = progress.get("current_item") or {}
    for name, a in (cur.get("arms") or {}).items():  # an arm's own usage fields: generation
        out.append(_with_id({"source": source, "item": cur.get("id"), "arm": name,
                    "kind": "generation", "state": "finished_arm", "reusable": not a.get("error"),
                    "logical_calls": a.get("logical_calls", a.get("model_calls", 0)) or 0,
                    "provider_request_attempts": a.get("provider_request_attempts") or 0,
                    "total_tokens_known": a.get("total_tokens") or 0,
                    "calls_without_usage": a.get("calls_without_usage") or 0,
                    "reported_cost_known_usd": a.get("reported_cost_known_usd"),
                    "reported_cost_complete": bool(a.get("reported_cost_complete"))},
                    _ids(a.get("call_log") or [])))  # fmt: skip
        if (a.get("judge_usage") or {}).get("call_log"):
            jc = a["judge_usage"]["call_log"]
            out.append(_with_id({"source": source, "item": cur.get("id"), "arm": name,
                                 "kind": "judge", "state": "finished_arm",
                                 "reusable": not a.get("error"), **calls_record(jc)}, _ids(jc)))  # fmt: skip
    for c in cur.get("comparisons") or []:
        calls = [
            x for j in c["judgments"] for x in (j.get("judge_usage") or {}).get("call_log", [])
        ]
        if calls:
            out.append(_with_id({"source": source, "item": cur.get("id"),
                                 "arm": "pairwise:" + ":".join(c["pair"]), "kind": "judge",
                                 "state": "finished_comparison", "reusable": False,
                                 **calls_record(calls)}, _ids(calls)))  # fmt: skip
    run = progress.get("running_arm") or {}
    for kind, calls in _split(run.get("calls") or []).items():
        if calls:
            out.append(_with_id({"source": source, "item": run.get("item"), "arm": run.get("arm"),
                                 "kind": kind, "state": "running", "reusable": False,
                                 **calls_record(calls)}, _ids(calls)))  # fmt: skip
    return out


def _run_uid(pm: dict[str, Any]) -> str:
    """The checkpoint's unique run id (older checkpoints: evaluation id plus start time)."""
    return pm.get("run_uid") or f"{pm.get('evaluation_id')}@{pm.get('started_at')}"


def carryover(path: Path, pm: dict[str, Any], partial: dict[str, Any] | None) -> dict[str, Any]:
    """Work of the resumed checkpoint that this run discards (it is re-run), plus everything its
    own predecessors discarded. Reused arms are not included: their calls are counted in this
    run's rows. Every segment has a `segment_id` (see segment_id); segments are de-duplicated by
    it, so the same segment met again counts once and distinct segments are never merged, even
    when they share run, item, arm and kind. Two older segments without attempt ids whose
    content is identical cannot be told apart: one is kept and `ambiguous_legacy_duplicates`
    marks the totals as not exact."""
    entries = [e for e in work_entries(_run_uid(pm), pm.get("progress") or {})
               if not e.pop("reusable")]  # fmt: skip
    prior = [dict(e) for e in (pm.get("resume_carryover") or {}).get("discarded") or []]
    ambiguous = 0
    seen_prior: set[str] = set()
    for e in prior:  # MP13 entries have no id: a stable content-derived one, never a new random id
        e.setdefault("attempt_ids", [])
        e["segment_id"] = e.get("segment_id") or segment_id(e)
        if e["segment_id"] in seen_prior and e["segment_id"].startswith("legacy-"):
            ambiguous += 1  # two identical legacy records: indistinguishable
        seen_prior.add(e["segment_id"])
    seen, unique = set(), []
    for e in [*prior, *entries]:
        if e["segment_id"] not in seen:
            seen.add(e["segment_id"])
            unique.append(e)
    totals = work_totals(unique)
    ambiguous += (pm.get("resume_carryover") or {}).get("ambiguous_legacy_duplicates", 0)
    return {
        "from": str(path),
        "from_evaluation_id": pm.get("evaluation_id"),
        "from_run_uid": _run_uid(pm),
        "prior_ledger": (
            str(path.with_name(pm["attempt_ledger"]["file"])) if pm.get("attempt_ledger") else None
        ),
        "discarded": unique,
        "totals": totals,
        "ambiguous_legacy_duplicates": ambiguous,
        "exact": ambiguous == 0 and not any(t["duplicate_attempt_ids"] for t in totals.values()),
        # MP11 fields, kept: this resume's discarded generation attempts and arms only
        "discarded_provider_request_attempts": sum(
            e["provider_request_attempts"] for e in entries if e["kind"] == "generation"),
        "discarded_arms": sorted({e["arm"] for e in entries}),
        "note": "attempts of discarded or superseded work: spent, never free, counted once",
    }  # fmt: skip


def work_totals(entries: list[dict[str, Any]]) -> dict[str, Any]:
    out = {}
    for kind in ("generation", "judge"):
        es = [e for e in entries if e["kind"] == kind]
        with_ids = [a for e in es for a in e.get("attempt_ids") or []]
        unique_ids = set(with_ids)
        out[kind] = {
            "entries": len(es),
            "segment_ids": [e.get("segment_id") for e in es],
            "logical_calls": sum(e["logical_calls"] for e in es),
            # by attempt id where known (an attempt in two merged segments counts once), plus
            # attempts a segment reports beyond its ids (older records carry no ids)
            "provider_request_attempts": len(unique_ids)
            + sum(
                max(0, e["provider_request_attempts"] - len(e.get("attempt_ids") or [])) for e in es
            ),
            "duplicate_attempt_ids": len(with_ids) - len(unique_ids),
            "total_tokens_known": sum(e["total_tokens_known"] for e in es),
            "calls_without_usage": sum(e["calls_without_usage"] for e in es),
            "reported_cost": cost_total(es) if es else None,
        }
    return out


RESUME_KEYS = ("seed", "prompts_file", "mock", "arms", "judge", "search", "git_commit", "protocol",
               "equal_budget", "prompt_versions", "benchmark", "workload", "run_mode", "versions",
               "identity_policy", "preregistration")  # fmt: skip


def _arm_ok(arm: Any, name: str) -> bool:
    return isinstance(arm, dict) and arm.get("arm") == name and "error" in arm


def _row_ok(row: Any, names: list[str]) -> bool:
    return (
        isinstance(row, dict)
        and isinstance(row.get("id"), str)
        and isinstance(row.get("arms"), dict)
        and list(row["arms"]) == names
        and all(_arm_ok(a, n) for n, a in row["arms"].items())
        and isinstance(row.get("comparisons"), list)
        and [tuple(c.get("pair", ())) for c in row["comparisons"]] == pairs_for(names)
        and all(isinstance(c.get("first_positions"), dict) and len(c.get("judgments", [])) == 2
                for c in row["comparisons"])
    )  # fmt: skip


# ---------------------------------------------------------------- run


class Arm:
    def __init__(
        self,
        name: str,
        cfg: ModelConfig,
        settings: Settings,
        ablations: set[str],
        guard: identity.IdentityGuard | None = None,
        selector_attempts: int = equal_budget.SELECTOR_MAX_ATTEMPTS,
    ):
        self.name = name
        self.cfg = cfg
        self.settings = settings.model_copy(update={"model": cfg})
        self.ablations = ablations
        self.provider: Provider = make_provider(cfg, settings.max_retries)
        self.guard = guard or identity.IdentityGuard()  # shared by A/B/C; the judge has its own
        self.selector_attempts = selector_attempts

    def runner(self, on_call: CallHook | None = None) -> Runner:  # fresh per item: per-run usage
        s = self.settings
        return Runner(self.provider, self.cfg, s.max_calls_per_job, s.max_retries, s.concurrency,
                      on_call, guard=self.guard, ledger=getattr(on_call, "ledger", None))  # fmt: skip


async def judge_unsupported(
    judge: Arm, item: dict[str, Any], sentences: list[str], on_call: CallHook | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Unsupported-sentence judgment and the judge's usage (kept on failure too).

    status: completed | partial (some sentences got no verdict) | failed (no usable verdict:
    `unsupported` and `unsupported_rate` are None, never 0)."""
    r = judge.runner(on_call)
    out: dict[str, Any] = {"status": "completed", "sentences": len(sentences), "judged": 0,
                           "unsupported": 0, "unsupported_rate": None, "details": [],
                           "error": None, "attempts": 0}  # fmt: skip
    if not sentences:  # nothing to judge: zero of zero is a real zero (rate undefined)
        return out, judge_report(r)
    payload = [{"index": i, "sentence": s} for i, s in enumerate(sentences)]
    try:
        rep = await r.json(
            "unsupported_claim_judge",
            {
                "prompt": wrap_data(item["prompt"]),
                "sentences_json": payload,
                "reference": wrap_data(item.get("reference", "")),
            },
            LeakReport,
        )
    except Exception as e:  # noqa: BLE001 - a failed judge is recorded, never fatal
        out.update(status="failed", unsupported=None, error=f"{type(e).__name__}: {e}")
        out["attempts"] = r.usage.calls
        out["provider_request_attempts"] = r.usage.provider_request_attempts
        return out, judge_report(r)
    out["attempts"] = r.usage.calls
    out["provider_request_attempts"] = r.usage.provider_request_attempts
    by_idx = {x.index: x for x in rep.results}
    bad = [
        {"index": i, "sentence": s, "reason": by_idx[i].reason}
        for i, s in enumerate(sentences)
        if i in by_idx and not by_idx[i].supported
    ]
    judged = sum(1 for i in range(len(sentences)) if i in by_idx)
    if not judged:
        out.update(status="failed", unsupported=None, error="no verdict for any sentence index")
    else:
        out.update(
            status="completed" if judged == len(sentences) else "partial",
            judged=judged,
            unsupported=len(bad),
            unsupported_rate=len(bad) / judged,
            details=bad,
        )
    return out, judge_report(r)


def usage_row(result: dict[str, Any]) -> dict[str, Any]:
    u = result["usage"]
    complete = not u.get("calls_without_usage")
    return {
        "latency_s": result["latency_s"],
        "model_calls": u["calls"],  # logical calls (kept under its old name)
        "logical_calls": u["calls"],
        # outbound model HTTP attempts (retries and re-asks included): what the job cap counts
        "provider_request_attempts": u.get("provider_request_attempts"),
        "prompt_tokens": u["prompt_tokens"],
        "completion_tokens": u["completion_tokens"],
        "total_tokens": u["prompt_tokens"] + u["completion_tokens"],
        "tokens_complete": complete,  # False: some calls reported no usage; sums are lower bounds
        "estimated_cost_usd": u["estimated_cost_usd"] if complete else None,
        # provider-reported cost, kept apart from the estimate (never added to it)
        "reported_cost_usd": u.get("reported_cost_usd"),
        "reported_cost_known_usd": u.get("reported_cost_known_usd"),
        "reported_cost_complete": bool(u.get("reported_cost_complete")),
        "calls_without_reported_cost": u.get("calls_without_reported_cost"),
        "failed_model_calls": u.get("failed_calls", 0),
        "calls_without_usage": u.get("calls_without_usage", 0),
        "calls_by_agent": u["by_agent"],
        "per_agent": u.get("per_agent", {}),
        "call_log": u.get("call_log", []),
    }


def _not_run(reason: str) -> dict[str, Any]:
    return {"status": "not_run", "sentences": None, "judged": 0, "unsupported": None,
            "unsupported_rate": None, "details": [], "error": reason, "attempts": 0}  # fmt: skip


def objective_metrics(text: str, item: dict[str, Any]) -> dict[str, Any]:
    """Reference-based measures that need no model opinion. Each is None when the benchmark item
    does not define what it needs (nothing is invented). All are labelled heuristics: substring
    or regex matching, not judgments of correctness."""
    exp = item.get("expected_answers") or []
    return {
        "key_point_coverage_heuristic": key_point_coverage(text, item.get("key_points", [])),
        "caveat_coverage_heuristic": key_point_coverage(text, item.get("caveats", [])),
        "constraint_satisfaction_heuristic": key_point_coverage(text, item.get("constraints", [])),
        "reference_match_heuristic": (
            any(re.search(p, text or "", re.IGNORECASE) for p in exp) if exp else None
        ),
        "uncertainty_handled_heuristic": (
            handles_uncertainty(text) if item.get("missing_info") else None
        ),
    }


def team_outcome(row: dict[str, Any], res: dict[str, Any] | None) -> str:
    """completed (a genuine team answer) | fallback (the disclosed baseline was returned) |
    failed (the arm raised) | incomplete (no final answer and no fallback)."""
    if row.get("error"):
        return "failed"
    if res is None:
        return "incomplete"
    if res.get("fallback") is not None:
        return "fallback"
    return "completed" if res.get("final_answer") else "incomplete"


def judgeable(row: dict[str, Any]) -> str | None:
    """Why this arm's answer must not be judged (None: it may be judged)."""
    if row.get("error"):
        return "arm failed"
    status = (row.get("identity") or {}).get("status")
    if row.get("identity_required") and status not in identity.ACCEPTABLE:
        return f"provider/model identity {status}"
    if row.get("outcome") not in (None, "completed"):
        return f"team {row['outcome']}: not a genuine team answer"
    if not (row.get("judge_text") or row.get("answer")):
        return "no answer text"
    return None


async def run_arm(
    arm: Arm,
    judge: Arm,
    item: dict[str, Any],
    search: SearchTool,
    *,
    on_call: CallHook | None = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One arm on one item. `context` carries what arm C needs and nothing else: the team's
    token total (its budget) and arm A's (a size estimate for one candidate)."""
    row = await _generate(arm, item, search, on_call=on_call, context=context)
    row["identity"] = identity.arm_identity(row.get("call_log") or [])
    row["identity_required"] = arm.guard.policy == PRIMARY
    if "completion_grade" not in row:  # A and C: one generation stage, clean when it answered
        done = not row.get("error") and row.get("outcome", "completed") == "completed"
        row.update(completion_grade({}) if done else  # no completion: no grade
                   {"completion_grade": None, "degraded_stages": [], "degraded_stage_count": 0,
                    "degradation_reasons": []})  # fmt: skip
    if why := judgeable(row):
        row["unsupported"] = _not_run(why)
        return row
    prose = answer_format.sentences(row["judge_text"])
    row["claim_judge_input"] = {  # what the claim judge saw, apart from answer and judge_text
        "version": answer_format.JUDGE_INPUT_VERSION,
        "sentences": len(prose),
        "code_blocks_excluded": answer_format.code_blocks(row["judge_text"]),
    }
    row["unsupported"], row["judge_usage"] = await judge_unsupported(judge, item, prose, on_call)
    return row


async def _generate(
    arm: Arm,
    item: dict[str, Any],
    search: SearchTool,
    *,
    on_call: CallHook | None = None,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {"arm": arm.name, "model": arm.cfg.model, "error": None}
    runner = arm.runner(on_call)
    p = Pipeline(runner, arm.settings, search, ablations=arm.ablations)
    t0 = time.perf_counter()
    res: dict[str, Any] | None = None
    try:
        if arm.name == BASELINE:
            res = await p.baseline(item["prompt"])
            row["judge_text"], row["format_conformed"] = answer_format.normalise(res["answer"])
            text = res["answer"]
            row["trace"] = {
                "mode": "baseline",
                "stages": {"generalist_answer": {"status": "completed"}},
            }
        elif arm.name == EQUAL:
            target = (context or {}).get("target_tokens")
            if not target:
                raise ProviderError(
                    "token-budget-matched arm not run: the team's token usage is unknown"
                )
            out = await equal_budget.run_equal_budget(
                runner, item["prompt"], target, (context or {}).get("prior_tokens"), arm.cfg.seed,
                selector_attempts=arm.selector_attempts,
            )  # fmt: skip
            res = {"usage": p.usage_report(), "latency_s": round(time.perf_counter() - t0, 3)}
            text = out["answer"]
            row["judge_text"], row["format_conformed"] = answer_format.normalise(text)
            row["budget"] = out["budget"]
            row["equal_budget"] = {k: out[k] for k in ("candidates", "candidates_ok", "selection")}
            row["trace"] = {"mode": "equal_budget", "candidates": out["candidates"]}
        else:
            res = await p.solve(item["prompt"])
            text = res.get("final_text") or ""
            row["team"] = team_metrics(res)
            row["trace"] = {k: v for k, v in res.items() if k not in ("usage", "latency_s")}
            row["judge_text"] = (
                answer_format.from_final_answer(res["final_answer"]) if res.get("final_answer")
                else None  # a fallback is the baseline's text, never judged as the team's
            )  # fmt: skip
            row["format_conformed"] = True
        row.update(usage_row(res))
        row["answer"] = text  # the arm's original output, kept apart from the judge-visible text
        row.update(objective_metrics(row.get("judge_text") or text, item))
    except Exception as e:  # noqa: BLE001 - per-item errors are recorded, never fatal
        row["error"] = f"{type(e).__name__}: {e}"
        # the calls made before the failure were spent: keep their usage and what was recorded
        row.update(usage_row({"usage": p.usage_report(),
                              "latency_s": round(time.perf_counter() - t0, 3)}))  # fmt: skip
        if arm.name == BASELINE:
            row["trace"] = {"mode": "baseline",
                            "stages": {"generalist_answer": {"status": "failed", "error": row["error"]}}}  # fmt: skip
        elif arm.name == EQUAL:
            row["trace"] = {"mode": "equal_budget", "error": row["error"]}
            row["budget"] = {"target_tokens": (context or {}).get("target_tokens"),
                             "budget_matched": False, "unmatched_reason": "arm failed"}  # fmt: skip
        else:
            row["trace"] = p.partial_trace(row["error"])
    if arm.name not in (BASELINE, EQUAL):
        row["outcome"] = team_outcome(row, res)
        if res is not None and res.get("fallback"):  # results written before Phase A only
            row["fallback"] = res["fallback"]
        if res is not None and res.get("stopped"):  # the team stopped early (never a fallback)
            row["stopped"] = res["stopped"]
        if row["outcome"] == "completed":  # an answer, but possibly with failed stages
            row.update({k: row["team"][k] for k in ("completion_grade", "degraded_stages",
                                                    "degraded_stage_count", "degradation_reasons")})  # fmt: skip
    return row


async def pairwise(
    judge: Arm,
    item: dict[str, Any],
    x: dict[str, Any],
    y: dict[str, Any],
    rng: random.Random | None = None,
    *,
    positions: dict[str, str] | None = None,
    on_call: CallHook | None = None,
) -> dict[str, Any]:
    """ONE blind judgment of two answers. The judge sees the neutral labels "Answer 1" and
    "Answer 2", the request, the reference notes and the shared-format texts: no arm name,
    model or trace. The verdict is mapped back to arms only after it is returned (the mapping
    is stored, never sent). status: completed | failed (no winner: never a tie) | not_run (an
    arm cannot be judged)."""
    pos = positions or order_pair(rng, x["arm"], y["arm"])  # type: ignore[arg-type]
    out: dict[str, Any] = {"positions": pos}
    if (why := judgeable(x)) or (why := judgeable(y)):
        out.update(status="not_run", error=why)
        return out
    texts = {
        x["arm"]: x.get("judge_text") or x["answer"],
        y["arm"]: y.get("judge_text") or y["answer"],
    }
    r = judge.runner(on_call)
    try:
        v = await r.json(
            "pairwise_judge",
            {
                "prompt": wrap_data(item["prompt"]),
                "answer_1": wrap_data(texts[pos["1"]]),
                "answer_2": wrap_data(texts[pos["2"]]),
                "reference": wrap_data(item.get("reference", "")),
            },
            PairwiseVerdict,
        )
    except Exception as e:  # noqa: BLE001
        out.update(status="failed", error=f"{type(e).__name__}: {e}", attempts=r.usage.calls,
                   provider_request_attempts=r.usage.provider_request_attempts,
                   judge_usage=judge_report(r))  # fmt: skip
        return out
    out.update(
        status="completed",
        response=v.model_dump(),  # the judge's verdict exactly as returned (neutral labels)
        winner_position=v.winner,
        winner_arm=map_winner(v.winner, pos),
        reason=v.reason,
        attempts=r.usage.calls,
        provider_request_attempts=r.usage.provider_request_attempts,
        judge_usage=judge_report(r),
    )
    return out


def classify(x: str, y: str, judgments: list[dict[str, Any]]) -> str:
    """One outcome per pair from its two reversed-order judgments (never two observations)."""
    if any(j["status"] == "not_run" for j in judgments):
        return "not_run"
    if any(j["status"] != "completed" for j in judgments):
        return "unjudged"
    first, second = (j["winner_arm"] for j in judgments)
    if first != second:
        return "position_sensitive"
    return {x: "stable_x", y: "stable_y", "tie": "stable_tie"}[first]


async def compare(
    judge: Arm,
    item: dict[str, Any],
    rows: dict[str, dict[str, Any]],
    x: str,
    y: str,
    rng: random.Random,
    *,
    on_call: CallHook | None = None,
) -> dict[str, Any]:
    """Both orders of one pair: a random first order, then the reverse."""
    first = order_pair(rng, x, y)  # drawn even when not judged: keeps the RNG stream stable
    second = {"1": first["2"], "2": first["1"]}
    judgments = [await pairwise(judge, item, rows[x], rows[y], positions=p, on_call=on_call)
                 for p in (first, second)]  # fmt: skip
    outcome = classify(x, y, judgments)
    out: dict[str, Any] = {
        "pair": [x, y],
        "first_positions": first,
        "judgments": judgments,
        "outcome": outcome,
        "winner_arm": {"stable_x": x, "stable_y": y, "stable_tie": "tie"}.get(outcome),
    }
    if EQUAL in (x, y):
        out["budget_matched"] = bool((rows[EQUAL].get("budget") or {}).get("budget_matched"))
    return out


def pairs_for(names: list[str]) -> list[tuple[str, str]]:
    """A vs B, A vs C, B vs C, then each ablation arm against the baseline."""
    core = [n for n in (BASELINE, TEAM, EQUAL) if n in names]
    out = [(core[i], core[j]) for i in range(len(core)) for j in range(i + 1, len(core))]
    return out + [(BASELINE, n) for n in names if n not in core]


def _mean(xs: list[Any]) -> float | None:
    vals = [x for x in xs if isinstance(x, int | float) and not isinstance(x, bool)]
    return round(mean(vals), 4) if vals else None


def _judgment_status(u: Any) -> str:
    """Status of an unsupported-claim judgment, inferring it for rows written before statuses."""
    if not isinstance(u, dict) or not u:
        return "not_run"
    return u.get("status") or ("failed" if "error" in u else "completed")


def rate(numerator: int, denominator: int) -> dict[str, Any]:
    """A rate that always carries its numerator and denominator (value None when 0/0)."""
    return {"value": round(numerator / denominator, 4) if denominator else None,
            "numerator": numerator, "denominator": denominator}  # fmt: skip


def pair_stats(comps: list[dict[str, Any]], me: str) -> dict[str, Any]:
    """Outcomes of `me` against one opponent. Each pair counts once (its two orders together).
    The position-disagreement rate is over judged pairs only (stable + position-sensitive);
    unjudged and not-run pairs are excluded and counted, never read as agreement."""
    o = [c["outcome"] for c in comps]
    mine = [c for c in comps if c["outcome"] in ("stable_x", "stable_y")]
    wins = sum(c["winner_arm"] == me for c in mine)
    stable = len(mine) + o.count("stable_tie")
    split = o.count("position_sensitive")
    reasons = Counter(
        next((j.get("error") or j["status"] for j in c["judgments"] if j["status"] != "completed"),
             c["outcome"])
        for c in comps if c["outcome"] in ("unjudged", "not_run")
    )  # fmt: skip
    return {
        "comparisons": len(comps),
        "stable_wins": wins,
        "stable_losses": len(mine) - wins,
        "stable_ties": o.count("stable_tie"),
        "position_sensitive": split,
        "unjudged": o.count("unjudged"),
        "not_run": o.count("not_run"),
        "judged": stable + split,
        "not_judged": o.count("unjudged") + o.count("not_run"),
        "not_judged_reasons": dict(reasons),
        "order_reversal_disagreement_rate": (
            round(split / (stable + split), 4) if stable + split else None
        ),
        "position_disagreement": {
            **rate(split, stable + split),
            "stable": stable,
            "eligible_judged_pairs": stable + split,
            "excluded": {"unjudged": o.count("unjudged"), "not_run": o.count("not_run")},
            "note": "denominator = judged pairs (stable + position-sensitive); unjudged and "
            "not-run pairs are excluded",
        },
    }


# ---------------------------------------------------------------- all-item accounting

OUTCOMES = ("completed", "completed_degraded", "fallback", "failed", "interrupted", "not_run",
            "unverified")  # fmt: skip


def arm_outcome(a: dict[str, Any] | None, *, missing: str = "not_run") -> str:
    """One outcome per arm per preregistered item. `missing`: why there is no record."""
    if a is None:
        return missing
    if (
        a.get("identity_required")
        and (a.get("identity") or {}).get("status") not in identity.ACCEPTABLE
    ):
        return "unverified"  # primary runs only: never part of verified metrics
    if a.get("error"):
        return "failed"
    o = a.get("outcome", "completed")
    if o == "fallback":
        return "fallback"
    if o != "completed":
        return "failed"  # team `incomplete`: no final answer and no fallback
    return "completed_degraded" if a.get("completion_grade") == "degraded" else "completed"


def item_records(
    rows: list[dict[str, Any]], item_ids: list[str], partial: dict[str, Any] | None
) -> list[tuple[str, dict[str, Any] | None, str]]:
    """(id, finished row or the interrupted item's partial record or None, missing-arm outcome)
    for every preregistered item, in order."""
    done = {r["id"]: r for r in rows}
    out = []
    for i in item_ids:
        if i in done:
            out.append((i, done[i], "not_run"))
        elif partial and partial.get("id") == i:
            out.append((i, {"id": i, "arms": partial.get("arms") or {}, "comparisons": []},
                        "interrupted"))  # fmt: skip
        else:
            out.append((i, None, "not_run"))
    return out


def accounting(
    rows: list[dict[str, Any]],
    names: list[str],
    item_ids: list[str],
    partial: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Every preregistered item, every arm: an outcome, and rates with explicit denominators
    (the preregistered item count). Nothing is dropped from this view."""
    recs = item_records(rows, item_ids, partial)
    per_item = [{"id": i, "arms": {n: arm_outcome((r or {}).get("arms", {}).get(n), missing=m)
                                   for n in names}} for i, r, m in recs]  # fmt: skip
    z = len(item_ids)
    arms = {}
    for n in names:
        c = Counter(p["arms"][n] for p in per_item)
        attempted = z - c["not_run"]
        done = c["completed"] + c["completed_degraded"]
        arms[n] = {
            "label": LABELS.get(n, n),
            "preregistered_items": z,
            "items_attempted": attempted,
            "outcomes": {k: c[k] for k in OUTCOMES},
            "completion_rate": rate(done, z),
            "clean_completion_rate": rate(c["completed"], z),
            "degraded_completion_rate": rate(c["completed_degraded"], z),
            "fallback_rate": rate(c["fallback"], z),
            "failure_rate": rate(c["failed"], z),
            "interrupted_rate": rate(c["interrupted"], z),
            "not_run_rate": rate(c["not_run"], z),
            "unverified_rate": rate(c["unverified"], z),
        }
    return {"preregistered_items": z, "arms": arms, "items": per_item,
            "note": "denominator of every rate: all preregistered items of this run"}  # fmt: skip


def _comparison(row: dict[str, Any] | None, x: str, y: str) -> dict[str, Any] | None:
    return next((c for c in (row or {}).get("comparisons", []) if c["pair"] == [x, y]), None)


def pairwise_report(
    rows: list[dict[str, Any]],
    names: list[str],
    item_ids: list[str],
    partial: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Per pair over ALL preregistered items (a missing comparison is `not_run`, with its
    reason), and separately over the common items: those where every core arm produced a valid,
    judgeable answer. The two views have different denominators and are never merged."""
    recs = item_records(rows, item_ids, partial)
    core = [n for n in CORE if n in names]

    def stats(x: str, y: str, use: list[tuple[str, dict[str, Any] | None, str]]) -> dict[str, Any]:
        comps = []
        for _, r, missing in use:
            c = _comparison(r, x, y)
            comps.append(c or {"pair": [x, y], "outcome": "not_run", "winner_arm": None,
                               "judgments": [{"status": "not_run", "error": f"item {missing}"}]})  # fmt: skip
        s = pair_stats(comps, x)
        s.update(items=len(use), wins={x: s["stable_wins"], y: s["stable_losses"]})
        return s

    def ok(r: dict[str, Any] | None, arms: list[str]) -> bool:
        return (r is not None and bool(r.get("comparisons"))
                and all(n in r["arms"] and judgeable(r["arms"][n]) is None for n in arms))  # fmt: skip

    z = len(item_ids)
    common = [(i, r, m) for i, r, m in recs if ok(r, core)]

    def scoped(st: dict[str, Any], scope: str, note: str) -> dict[str, Any]:
        return {**st, "scope": scope, "denominator_items": st["items"], "preregistered_items": z,
                "coverage": f"{st['items']} of {z} preregistered items", "scope_note": note}  # fmt: skip

    out: dict[str, Any] = {
        "all_items": {"scope": "all_items", "preregistered_items": z, "pairs": {},
                      "note": "headline view: every preregistered item; items not judged are "
                      "counted with reasons, never as ties or losses"},
        "common_items": {"scope": "common_items", "preregistered_items": z, "items": len(common),
                         "ids": [i for i, _, _ in common], "arms_required": core, "pairs": {},
                         "note": "only items where every core arm (A, B, C) produced a valid, "
                         "judgeable answer"},
        "completed_only": {"scope": "completed_only", "preregistered_items": z, "pairs": {},
                           "note": "CONDITIONAL quality comparison: per pair, only items where "
                           "both arms of that pair produced judgeable answers; denominators "
                           "differ by pair; never overall performance"},
    }  # fmt: skip
    for x, y in pairs_for(names):
        key = f"{x}_vs_{y}"
        out["all_items"]["pairs"][key] = scoped(stats(x, y, recs), "all_items",
                                                "every preregistered item")  # fmt: skip
        both = [(i, r, m) for i, r, m in recs if ok(r, [x, y])]
        out["completed_only"]["pairs"][key] = scoped(
            stats(x, y, both), "completed_only",
            f"conditional on both {x} and {y} producing judgeable answers")  # fmt: skip
        if x in core and y in core:
            out["common_items"]["pairs"][key] = scoped(
                stats(x, y, common), "common_items", "items where every core arm is judgeable")  # fmt: skip
    return out


def coverage(measured: int, ok: int, z: int) -> str:
    return f"over {measured} of {z} preregistered items ({ok} with a genuine completed answer)"


def _unsupported(arms: list[dict[str, Any]]) -> dict[str, Any]:
    measured = [a["unsupported"] for a in arms
                if _judgment_status(a.get("unsupported")) in ("completed", "partial")]  # fmt: skip
    return {"items": len(arms), "measured_items": len(measured),
            "mean_unsupported_rate": _mean([u.get("unsupported_rate") for u in measured])}  # fmt: skip


def summarise(
    rows: list[dict[str, Any]], arm_names: list[str], preregistered: int | None = None
) -> dict[str, Any]:
    """Quality and cost over the items each arm completed. Unavailable measurements (failed
    arm, failed judge, missing token usage) are excluded from means and totals and counted
    separately, never read as 0. Team quality is computed over genuine team completions only;
    every quality figure carries its coverage of the preregistered items, and clean and
    degraded completions are also reported apart. Operational reliability is in `accounting`."""
    arms: dict[str, Any] = {}
    comps = [c for r in rows for c in r.get("comparisons", [])]
    z = len(rows) if preregistered is None else preregistered
    for name in arm_names:
        every = [r["arms"][name] for r in rows]
        failed_arms = [a for a in every if a.get("error")]
        ok = [a for a in every if arm_outcome(a) in ("completed", "completed_degraded")]
        ran = [a for a in every if not a.get("error")]  # genuine or fallback: calls were made
        tok = [a for a in ok if a.get("tokens_complete", True)]
        unc = [a["uncertainty_handled_heuristic"] for a in ok]
        unc = [u for u in unc if u is not None]
        judgments = [a.get("unsupported") for a in ok]
        jstatus = [_judgment_status(u) for u in judgments]
        measured = [
            u for u, s in zip(judgments, jstatus, strict=True) if s in ("completed", "partial")
        ]
        s: dict[str, Any] = {
            "items": len(every),
            "items_ok": len(ok),
            "items_error": len(failed_arms),
            "failure_rate": round(len(failed_arms) / len(every), 4) if every else None,
            "mean_latency_s": _mean([a.get("latency_s") for a in ok]),
            "mean_model_calls": _mean([a.get("model_calls") for a in ok]),
            **{
                f"mean_{k}": _mean([a.get(k) for a in tok])
                for k in (
                    "prompt_tokens",
                    "completion_tokens",
                    "total_tokens",
                    "estimated_cost_usd",
                )
            },
            **{
                f"mean_{k}": _mean([a.get(k) for a in ok])
                for k in (
                    "key_point_coverage_heuristic",
                    "caveat_coverage_heuristic",
                    "constraint_satisfaction_heuristic",
                )
            },  # fmt: skip
            "reference_match_heuristic": (
                f"{sum(bool(a['reference_match_heuristic']) for a in ok if a.get('reference_match_heuristic') is not None)}/"
                f"{sum(a.get('reference_match_heuristic') is not None for a in ok)}"
                if any(a.get("reference_match_heuristic") is not None for a in ok)
                else None
            ),  # fmt: skip
            "total_model_calls": sum(a["model_calls"] for a in ok) if ok else None,
            "total_tokens": sum(a["total_tokens"] for a in tok) if tok else None,
            "mean_reported_cost_usd": _mean(
                [a.get("reported_cost_usd") for a in ok if a.get("reported_cost_complete")]
            ),
            "items_with_incomplete_reported_cost": sum(
                1 for a in ok if not a.get("reported_cost_complete")
            ),
            "reported_cost": cost_total(every),  # failed arms included: their calls were spent
            "items_with_incomplete_token_usage": len(ok) - len(tok),
            "failed_model_calls": sum(a.get("failed_model_calls", 0) for a in every),
            "failed_arm_model_calls": sum(a.get("model_calls", 0) for a in failed_arms),
            "unsupported_judge": {
                "completed": jstatus.count("completed"),
                "partial": jstatus.count("partial"),
                "failed": jstatus.count("failed"),
                "not_run": jstatus.count("not_run") + len(every) - len(ok),
            },
            "mean_unsupported_rate": _mean([u.get("unsupported_rate") for u in measured]),
            "total_unsupported_sentences": (
                sum(u["unsupported"] for u in measured) if measured else None
            ),
            "total_judged_sentences": (
                sum(u.get("judged", u.get("sentences", 0)) for u in measured) if measured else None
            ),
            "uncertainty_handled_heuristic": f"{sum(unc)}/{len(unc)}" if unc else None,
            "total_provider_request_attempts": sum(
                a.get("provider_request_attempts") or 0 for a in every
            ),  # every arm run, failed ones included: these requests were sent
            "total_logical_calls": sum(
                a.get("logical_calls", a.get("model_calls", 0)) or 0 for a in every
            ),  # fmt: skip
        }
        mur = s["mean_unsupported_rate"]
        s["quality_coverage"] = {
            "unsupported_claim_rate": (
                f"Unsupported-claim rate: {'n/a' if mur is None else mur} "
                + coverage(len(measured), len(ok), z)
            ),
            "measured_items": len(measured),
            "completed_items": len(ok),
            "preregistered_items": z,
            "note": "quality over completed answers only; never the arm's overall performance "
            "(see accounting for completion, fallback and failure rates)",
        }
        s["by_completion_grade"] = {
            "clean": _unsupported([a for a in ok if a.get("completion_grade") != "degraded"]),
            "degraded": _unsupported([a for a in ok if a.get("completion_grade") == "degraded"]),
        }
        if name not in (BASELINE, EQUAL):
            outcomes = [
                a.get("outcome", "failed" if a.get("error") else "completed") for a in every
            ]
            s["outcomes"] = {
                k: outcomes.count(k) for k in ("completed", "fallback", "failed", "incomplete")
            }
            s["completion_grades"] = {
                g: sum(a.get("completion_grade") == g for a in ok) for g in ("clean", "degraded")
            }
            s["fallback_rate"] = (
                round(outcomes.count("fallback") / len(every), 4) if every else None
            )
            s["fallbacks"] = [
                {"id": r["id"], **{k: r["arms"][name]["fallback"].get(k)
                                   for k in ("kind", "stage", "calls_used", "reason")}}
                for r in rows if r["arms"][name].get("fallback")
            ]  # fmt: skip
            s["operational"] = {  # every run that made calls, fallbacks included
                "runs": len(ran),
                "mean_latency_s": _mean([a.get("latency_s") for a in ran]),
                "mean_model_calls": _mean([a.get("model_calls") for a in ran]),
            }
            tm = [a["team"] for a in ok if a.get("team")]
            s.update(
                {
                    f"mean_{k}": _mean([t.get(k) for t in tm])
                    for k in ("claim_support_coverage", "contradictions_found",
                              "revision_effectiveness", "baseline_claims_rejected")
                }
            )  # fmt: skip
        if name == EQUAL:
            b = [a.get("budget") or {} for a in every]
            s["budget"] = {
                "label": equal_budget.LABEL,
                "matched": sum(bool(x.get("budget_matched")) for x in b),
                "unmatched": sum(not x.get("budget_matched") for x in b),
                "mean_abs_deviation_pct": _mean([abs(x["deviation_pct"]) for x in b
                                                 if x.get("deviation_pct") is not None]),
                "unmatched_reasons": sorted({x.get("unmatched_reason") for x in b
                                             if not x.get("budget_matched")} - {None}),
                "unmatched_by_reason": dict(Counter(x.get("unmatched_reason") or "arm not run"
                                                    for x in b if not x.get("budget_matched"))),
            }  # fmt: skip
        s["pairwise"] = {}
        for other in arm_names:
            mine = [c for c in comps if set(c["pair"]) == {name, other} and name != other]
            if not mine:
                continue
            st = pair_stats(mine, name)
            st.update(scope="finished_items_legacy", denominator_items=len(mine),
                      preregistered_items=z, scope_note="LEGACY view kept for compatibility: "
                      "items this run finished (not-run arms counted, unreached items not). Use "
                      "pairwise_all_items for overall results")  # fmt: skip
            if EQUAL in (name, other):
                st["budget_matched_only"] = pair_stats(
                    [c for c in mine if c.get("budget_matched")], name
                )
            s["pairwise"][other] = st
        arms[name] = s
    return arms


def _call_record_ids(rows: list[dict[str, Any]], progress: dict[str, Any] | None,
                     gone: list[dict[str, Any]]) -> dict[str, list[str]]:  # fmt: skip
    """Attempt ids found in call records (finished rows, unfinished work, discarded segments),
    by kind, duplicates kept so they can be reported."""
    ids: dict[str, list[str]] = {"generation": [], "judge": []}

    def add(calls: list[dict[str, Any]] | None) -> None:
        for c in calls or []:
            ids[al.kind_of(c.get("agent"))] += c.get("attempt_ids") or []

    def arms_and_comparisons(arms: dict[str, Any], comps: list[dict[str, Any]]) -> None:
        for a in arms.values():
            add(a.get("call_log"))
            add((a.get("judge_usage") or {}).get("call_log"))
        for c in comps:
            for j in c["judgments"]:
                add((j.get("judge_usage") or {}).get("call_log"))

    for r in rows:
        arms_and_comparisons(r["arms"], r.get("comparisons", []))
    cur = (progress or {}).get("current_item") or {}
    arms_and_comparisons(cur.get("arms") or {}, cur.get("comparisons") or [])
    add(((progress or {}).get("running_arm") or {}).get("calls"))
    for e in gone:
        ids[e["kind"]] += e.get("attempt_ids") or []
    return ids


def attempt_union(records: dict[str, dict[str, Any]], live: bool,
                  call_ids: dict[str, list[str]], unidentified: dict[str, int]) -> dict[str, Any]:  # fmt: skip
    """One canonical entry per attempt id over the ledger and the call records; every id counts
    once. Sent = reached dispatch_started or later in the ledger, or present in a call record
    (a call record exists only for a sent attempt). A reservation that was never dispatched is
    not sent. Attempts known only as counts (records without ids) are added and make the total
    non-authoritative."""
    out: dict[str, Any] = {}
    for kind in ("generation", "judge"):
        in_calls = set(call_ids[kind])
        led = {
            a: r for a, r in records.items() if r.get("kind", al.kind_of(r.get("agent"))) == kind
        }
        states = {a: al.resolve(r.get("state"), live=live) for a, r in led.items()}
        dispatched = {a for a, s in states.items() if s not in (al.RESERVED, al.NOT_DISPATCHED)}
        sent = dispatched | in_calls
        ledger_only = dispatched - in_calls
        recovered = [led[a] for a in ledger_only
                     if led[a].get("usage_prompt_tokens") is not None
                     and led[a].get("usage_completion_tokens") is not None]  # fmt: skip
        c = Counter(states[a] for a in sent if a in states)
        out[kind] = {
            "attempts_sent": len(sent) + unidentified[kind],
            "unique_attempt_ids": len(sent),
            "confirmed_response_received": c[al.RECEIVED],
            "confirmed_transport_failed": c[al.TRANSPORT_FAILED],
            "uncertain_in_flight": c[al.INTERRUPTED] + c[al.IN_FLIGHT],
            "reserved_not_dispatched": sum(
                1
                for a, s in states.items()
                if s in (al.RESERVED, al.NOT_DISPATCHED) and a not in in_calls
            ),  # fmt: skip
            "in_call_records": len(in_calls),
            "ledger_without_call_record": len(ledger_only),
            "usage_recovered_from_ledger": len(recovered),
            "recovered_tokens": sum(
                r["usage_prompt_tokens"] + r["usage_completion_tokens"] for r in recovered
            ),
            "recovered_cost_known_usd": round(
                sum(r["reported_cost"] for r in recovered if r.get("reported_cost") is not None), 10
            ),
            "ledger_only_usage_unknown": len(ledger_only) - len(recovered),
            "ledger_only_cost_unknown": sum(
                1 for a in ledger_only if led[a].get("reported_cost") is None
            ),
            # inconsistencies: visible, never silently resolved
            "call_record_without_ledger": len(in_calls - set(led)),
            "call_record_but_ledger_not_dispatched": len(in_calls & (set(led) - dispatched)),
            "duplicate_call_record_ids": len(call_ids[kind]) - len(in_calls),
            "attempts_without_ids": unidentified[kind],
        }
    return out


def disclosure(
    rows: list[dict[str, Any]],
    arm_names: list[str],
    resume: dict[str, Any] | None = None,
    progress: dict[str, Any] | None = None,
    ledger: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Totals over finished items, this run's unfinished work (`progress`) and the work earlier
    checkpoints discarded (`resume`), from settled call records; and, with the durable attempt
    ledger, every dispatched attempt by attempt id, including attempts whose call never settled
    (interrupted in flight), which no call record contains."""
    arm_recs = [r["arms"][n] for r in rows for n in arm_names]
    judge_recs = (
        [a["judge_usage"] for r in rows for a in r["arms"].values() if a.get("judge_usage")]
        + [j["judge_usage"] for r in rows for c in r.get("comparisons", [])
           for j in c["judgments"] if j.get("judge_usage")]
    )  # fmt: skip
    live = [{**e, "reusable": None} for e in work_entries(None, progress or {})]
    gone = (resume or {}).get("discarded") or []
    extra = {k: [e for e in live + gone if e["kind"] == k] for k in ("generation", "judge")}
    gen, jud = cost_total(arm_recs + extra["generation"]), cost_total(judge_recs + extra["judge"])
    judge_attempts = (
        [a["unsupported"].get("provider_request_attempts") or 0 for r in rows
         for a in r["arms"].values() if isinstance(a.get("unsupported"), dict)]
        + [j.get("provider_request_attempts") or 0 for r in rows
           for c in r.get("comparisons", []) for j in c["judgments"]]
    )  # fmt: skip
    rows_gen = sum(a.get("provider_request_attempts") or 0 for a in arm_recs)
    part = {k: {"in_progress": sum(e["provider_request_attempts"] for e in live if e["kind"] == k),
                "discarded": sum(e["provider_request_attempts"] for e in gone if e["kind"] == k)}
            for k in ("generation", "judge")}  # fmt: skip
    tok_unknown = sum(a.get("calls_without_usage") or 0 for a in arm_recs) + sum(
        e["calls_without_usage"] for e in extra["generation"]
    )
    calls_total = {"generation": rows_gen + part["generation"]["in_progress"]
                   + part["generation"]["discarded"],
                   "judge": sum(judge_attempts) + part["judge"]["in_progress"]
                   + part["judge"]["discarded"]}  # fmt: skip
    headline, ledger_view, union = dict(calls_total), None, None
    if ledger:  # the evaluation ledger: count by unique attempt id, never by adding counters
        ids = _call_record_ids(rows, progress, gone)
        unidentified = {k: max(0, calls_total[k] - len(ids[k])) for k in ("generation", "judge")}
        union = attempt_union(ledger["records"], ledger["live"], ids, unidentified)
        ledger_view = {"authoritative": not ledger.get("problems") and not ledger.get("prior_missing")
                       and not ledger.get("write_failed")}  # fmt: skip
        for k in ("generation", "judge"):
            u = union[k]
            headline[k] = u["attempts_sent"]
            ledger_view[k] = {**u, "possibly_sent": u["attempts_sent"],
                              "unsettled_attempts": u["ledger_without_call_record"]}  # fmt: skip
            ledger_view["authoritative"] = ledger_view["authoritative"] and not (
                u["call_record_without_ledger"] or u["call_record_but_ledger_not_dispatched"]
                or u["duplicate_call_record_ids"] or u["attempts_without_ids"])  # fmt: skip
            cost = gen if k == "generation" else jud
            if u["ledger_without_call_record"]:  # usage/cost only from what the ledger kept
                cost["known_usd"] = (
                    round((cost["known_usd"] or 0) + u["recovered_cost_known_usd"], 10)
                    or cost["known_usd"]
                )
                if u["ledger_only_cost_unknown"]:
                    cost.update(complete=False, usd=None)
                elif cost["usd"] is not None:
                    cost["usd"] = round(cost["usd"] + u["recovered_cost_known_usd"], 10)
        if ledger.get("write_failed"):  # accounting is no longer guaranteed: never complete
            gen.update(complete=False, usd=None)
            jud.update(complete=False, usd=None)
    out: dict[str, Any] = {
        "note": "The team and the token-budget-matched baseline make many more model calls than "
        "the single-call baseline; ratios below are generation calls only (judge calls excluded).",
        "request_attempts": {
            "generation_from_call_records": calls_total["generation"],
            "judge_from_call_records": calls_total["judge"],
            "ledger": ledger_view,
            # possibly sent, uncertain in-flight attempts included (never confirmed receipts)
            "generation": headline["generation"],
            "judge": headline["judge"],
            "generation_finished_items": rows_gen,
            "generation_in_progress": part["generation"]["in_progress"],
            "generation_discarded": part["generation"]["discarded"],
            "judge_finished_items": sum(judge_attempts),
            "judge_in_progress": part["judge"]["in_progress"],
            "judge_discarded": part["judge"]["discarded"],
            "generation_logical_calls": sum(
                a.get("logical_calls", a.get("model_calls", 0)) or 0 for a in arm_recs
            )
            + sum(e["logical_calls"] for e in extra["generation"]),
            "note": "outbound model HTTP attempts (retries and JSON re-asks included), counted "
            "once each: finished items, this run's unfinished work, and work discarded by "
            "earlier resumed checkpoints. Each generation job and each judgment has its own cap; "
            "judge tokens never count toward arm C's budget. Search requests are not model "
            "requests and are not counted here. These caps are not a spending limit: "
            "provider-side credit limits are still required.",
        },
        "generation_tokens": {
            "known_total": sum(a.get("total_tokens") or 0 for a in arm_recs)
            + sum(e["total_tokens_known"] for e in extra["generation"])
            + ((union or {}).get("generation", {}).get("recovered_tokens", 0)),
            "calls_without_usage": tok_unknown,
            "unsettled_attempts": (union or {})
            .get("generation", {})
            .get("ledger_without_call_record", 0),
            "usage_recovered_from_ledger": (union or {})
            .get("generation", {})
            .get("usage_recovered_from_ledger", 0),
            "complete": tok_unknown == 0
            and not (union or {}).get("generation", {}).get("ledger_only_usage_unknown")
            and not (ledger or {}).get("write_failed"),
            "note": "known_total is a lower bound unless complete",
        },  # fmt: skip
        "reported_cost": {
            "arms": gen,
            "judge": jud,
            "combined_usd": (
                round(gen["usd"] + jud["usd"], 10)
                if gen["complete"]
                and jud["complete"]
                and gen["usd"] is not None
                and jud["usd"] is not None
                else None
            ),  # fmt: skip
            "note": "provider-reported USD; `usd` is null unless every call reported a charge "
            "(`known_usd` is then only a lower bound). Generation and judging are kept apart; "
            "combined_usd is an extra figure, null unless both are complete. Never mixed with "
            "estimated_cost_usd.",
        },
    }

    def ratio(pairs: list[tuple[dict[str, Any], dict[str, Any]]], key: str) -> float | None:
        den = sum(b[key] for b, _ in pairs)
        return round(sum(t[key] for _, t in pairs) / den, 3) if den else None

    for name in arm_names:
        if name == BASELINE:
            continue
        pairs = [
            (r["arms"][BASELINE], r["arms"][name])
            for r in rows
            if not r["arms"][BASELINE].get("error") and not r["arms"][name].get("error")
        ]
        tok = [
            (b, t)
            for b, t in pairs
            if b.get("tokens_complete", True) and t.get("tokens_complete", True)
        ]
        out[name] = {
            "paired_items": len(pairs),
            "call_ratio_vs_baseline": ratio(pairs, "model_calls"),
            "token_ratio_vs_baseline": ratio(tok, "total_tokens"),
            "latency_ratio_vs_baseline": ratio(pairs, "latency_s"),
            "note": "ratios over items where both arms ran (tokens: where every call of both "
            "arms reported usage)",
        }
    return out


def unknown_usage_report(
    rows: list[dict[str, Any]],
    names: list[str],
    item_ids: list[str],
    partial: dict[str, Any] | None,
) -> dict[str, Any]:
    """How often unknown usage occurred and what it did to arm C, kept apart from every other
    budget mismatch reason. Unknown usage is never treated as zero; whether failed requests
    are billed needs live-provider validation."""
    recs = item_records(rows, item_ids, partial)
    arms_out = {}
    for n in names:
        runs = [r["arms"][n] for _, r, _ in recs if r and n in r["arms"]]
        hit = [[c for c in a.get("call_log") or [] if c.get("total_tokens") is None] for a in runs]
        calls = [c for h in hit for c in h]
        arms_out[n] = {
            "items_with_unknown_usage": sum(bool(h) for h in hit),
            "calls_with_unknown_usage": len(calls),
            "request_attempts_in_those_calls": sum(c.get("request_attempts") or 0 for c in calls),
            "retries_in_those_calls": sum(
                max(0, (c.get("request_attempts") or 1) - 1) for c in calls
            ),
        }
    c_runs = [r["arms"][EQUAL] for _, r, _ in recs if r and EQUAL in r["arms"]]
    b = [a.get("budget") or {} for a in c_runs]
    out: dict[str, Any] = {"arms": arms_out, "note": "unknown usage is never counted as zero; "
                           "billing of failed requests is not established (needs live "
                           "validation)"}  # fmt: skip
    if EQUAL in names:
        out["token_budget_matched_baseline"] = {
            "stopped_because_usage_unknown": sum(x.get("stop_reason") == "usage_unknown" for x in b),
            "unmatched_because_usage_unknown": sum(
                not x.get("budget_matched") and str(x.get("unmatched_reason") or "").startswith(
                    "usage unknown") for x in b),
            "not_run_because_team_usage_unknown": sum(
                "token usage is unknown" in str(a.get("error") or "") for a in c_runs),
            "unmatched_for_other_reasons": dict(Counter(
                x.get("unmatched_reason") or "arm failed" for x, a in zip(b, c_runs, strict=True)
                if not x.get("budget_matched")
                and not str(x.get("unmatched_reason") or "").startswith("usage unknown")
                and "token usage is unknown" not in str(a.get("error") or ""))),
        }  # fmt: skip
    return out


def identity_report(
    rows: list[dict[str, Any]],
    names: list[str],
    item_ids: list[str],
    partial: dict[str, Any] | None,
    mode: str,
    snapshots: dict[str, str],
    judge_snapshots: dict[str, str],
) -> dict[str, Any]:
    """Experiment-level provider/model identity. `provider_pinning_verified` is true only for a
    primary run in which every application-model arm run was `verified`."""
    runs = [(i, n, r["arms"][n]) for i, r, _ in item_records(rows, item_ids, partial)
            if r for n in names if n in r["arms"]]  # fmt: skip
    st = [(i, n, a.get("identity") or {"status": identity.UNKNOWN, "reasons": ["not recorded"]})
          for i, n, a in runs]  # fmt: skip
    judge_calls = [c for r in rows for a in r["arms"].values()
                   for c in (a.get("judge_usage") or {}).get("call_log", [])] + [
        c for r in rows for cmp in r.get("comparisons", []) for j in cmp["judgments"]
        for c in (j.get("judge_usage") or {}).get("call_log", [])]  # fmt: skip
    verified = any(x["status"] == identity.VERIFIED for _, _, x in st) and all(
        x["status"] in identity.ACCEPTABLE for _, _, x in st
    )  # a run where no call answered had nothing to verify
    return {
        "run_mode": mode,
        "provider_pinning_verified": mode == PRIMARY and verified,
        "note": "true only for a primary run where every application-model reply reported the "
        "pinned provider and the experiment's model snapshot; a development run never claims "
        "it. It says nothing about quantization (see `quantization`).",
        "quantization": {
            "requested": sorted(
                {q for _, _, x in st for q in x.get("requested_quantization") or []}
            ),
            "returned": None,
            "status_counts": dict(
                sum((Counter(x.get("quantization") or {}) for _, _, x in st), Counter())
            ),
            "verified": False,
            "note": "requested only: provider replies do not report the quantization served, so "
            "returned is null and every answered call's status is unknown; serving by the "
            "pinned provider does not show the requested quantization was used",
        },  # fmt: skip
        "arm_runs": len(st),
        "arm_runs_by_status": dict(Counter(x["status"] for _, _, x in st)),
        "not_verified": [
            {"id": i, "arm": n, "status": x["status"], "reasons": x.get("reasons")}
            for i, n, x in st
            if x["status"] not in identity.ACCEPTABLE
        ][:200],  # fmt: skip
        "snapshot_drift": [{"id": i, "arm": n} for i, n, x in st if x.get("snapshot_drift")],
        "model_snapshots": dict(snapshots),
        "judge": {
            "tracked_separately": True,
            "model_snapshots": dict(judge_snapshots),
            "calls_by_model_verification_status": dict(
                Counter(
                    (c.get("identity") or {}).get(identity.M, "not recorded") for c in judge_calls
                )
            ),  # fmt: skip
        },
    }


class RunStopped(Exception):
    """The primary-run policy stopped the experiment (the checkpoint says why)."""


def _stop_if_unverified(mode: str, item_id: str, arm_row: dict[str, Any]) -> None:
    """Primary runs: no further generation after an arm whose identity is not verified. The
    item stays in the checkpoint as `unverified` and out of every verified metric."""
    ident = arm_row.get("identity") or {}
    if mode == PRIMARY and ident.get("status") not in identity.ACCEPTABLE:
        raise RunStopped(
            f"{item_id}/{arm_row.get('arm')}: provider/model identity {ident.get('status')} "
            f"({'; '.join(ident.get('reasons') or [])[:300]}); primary run stopped"
        )


def application_cfg_problems(cfg: ModelConfig) -> list[str]:
    """Why an application model configuration cannot be identity-verified in a primary run."""
    out = []
    if not cfg.is_openrouter:
        out.append("not an OpenRouter endpoint (no provider routing to verify)")
    if not cfg.provider_order:
        out.append("no pinned provider (SEED_PROVIDER_ORDER)")
    if not cfg.quantizations:
        out.append("no quantization (SEED_QUANTIZATIONS)")
    if cfg.allow_fallbacks:
        out.append("provider fallbacks allowed")
    return out


async def run(args: argparse.Namespace) -> tuple[dict[str, Any], Path]:
    settings = load_settings()
    if settings.search != "none":
        raise SystemExit(
            f"SEED_SEARCH={settings.search}: the standard evaluation is closed-book only. The team "
            "can search but the single-agent baseline cannot, so a comparison with search on is "
            "not like for like. Set SEED_SEARCH=none (a search-enabled baseline does not exist yet)."
        )
    default = model_from_env("SEED_")
    cfgs = {
        "team": model_from_env("SEED_TEAM_", default),
        "baseline": model_from_env("SEED_BASELINE_", default),
        "judge": judge_from_env(default),  # own default model; never inherits SEED_API_KEY
    }
    if args.provider:
        cfgs = {k: c.model_copy(update={"provider": args.provider}) for k, c in cfgs.items()}
    if cfgs["judge"].provider != "mock" and shares_key(
        cfgs["judge"], cfgs["team"], cfgs["baseline"]
    ):
        raise SystemExit(
            "SEED_JUDGE_API_KEY must be a separate key from the team/baseline key, so that judge "
            "spending has its own limit"
        )
    mock = any(c.provider == "mock" for c in cfgs.values())
    search: SearchTool = (
        NullSearch()
        if cfgs["team"].provider == "mock"
        else make_search(settings.search, settings.search_url, settings.search_api_key)
    )

    ablations: list[str] = []
    if args.ablations:
        ablations = (
            sorted(ABLATIONS)
            if args.ablations.strip() == "all"
            else [a.strip() for a in args.ablations.split(",") if a.strip()]
        )
        unknown = set(ablations) - ABLATIONS
        if unknown:
            raise SystemExit(f"unknown ablations {sorted(unknown)}; valid: {sorted(ABLATIONS)}")

    mode = args.mode
    if mode == PRIMARY:  # refuse anything that could not be a preregistered, verified run
        bad = [f for f, on in (("--provider mock / a mock arm", mock), ("--limit", args.limit),
                               ("--ids", args.ids), ("--no-equal-budget", args.no_equal_budget))
               if on]  # fmt: skip
        if bad:
            raise SystemExit(f"primary mode: not allowed with {', '.join(bad)}")
        for role in ("team", "baseline"):
            if problems := application_cfg_problems(cfgs[role]):
                raise SystemExit(f"primary mode: {role} model cannot be identity-verified: "
                                 + "; ".join(problems))  # fmt: skip

    guard = identity.IdentityGuard(mode)  # one for arms A, B, C and the ablations
    judge_guard = identity.IdentityGuard(DEVELOPMENT)  # judge identity: recorded separately
    sel = args.selector_attempts
    arms = [
        Arm(BASELINE, cfgs["baseline"], settings, set(), guard),
        Arm(TEAM, cfgs["team"], settings, set(), guard),
    ]
    if not args.no_equal_budget:  # arm C: the baseline's model and settings, the team's budget
        arms.append(Arm(EQUAL, cfgs["baseline"], settings, set(), guard, sel))
    arms += [Arm(f"{TEAM}-{a}", cfgs["team"], settings, {a}, guard) for a in ablations]
    judge = Arm("judge", cfgs["judge"], settings, set(), judge_guard)
    names = [a.name for a in arms]

    items = load_items(Path(args.prompts), args.ids.split(",") if args.ids else None, args.limit)
    validate_items(items)
    rng = random.Random(args.seed)  # noqa: S311 - reproducible ordering, not crypto
    metadata: dict[str, Any] = {
        "timestamp": None,
        "git_commit": git_commit(),
        "run_mode": mode,
        "preregistered": False,  # set True below only after every primary-mode check passed
        "seed": args.seed,
        "mock": mock,
        "prompts_file": str(args.prompts),
        "items": [i["id"] for i in items],
        "arms": {a.name: {**public_cfg(a.cfg), "ablations": sorted(a.ablations)} for a in arms},
        "judge": public_cfg(judge.cfg),
        "search": "none" if isinstance(search, NullSearch) else settings.search,
        "protocol": {
            "version": PROTOCOL_VERSION,
            "arms": {
                BASELINE: "A: one direct answer (generalist_answer)",
                TEAM: "B: full Seed Chain team",
                EQUAL: f"C: {equal_budget.LABEL} (self-consistency over own candidates; "
                "matched on reported tokens, not on underlying compute)",
            },
            "pairs": [list(p) for p in pairs_for(names)],
            "judging": "blind, neutral labels 'Answer 1'/'Answer 2' (never arm letters), every "
            "pair judged in both orders; outcome per pair: stable_x | stable_y | stable_tie | "
            "position_sensitive | unjudged | not_run",
            "team_fallback": "never judged or scored as a team answer; reported as fallback_rate",
            "degraded_completion": "a completed answer with any stage not completed/skipped is "
            "completion_grade=degraded; counted apart from clean completions",
            "reporting": "every preregistered item keeps an outcome per arm; pairwise results "
            "over all items and, separately, over common items (all core arms judgeable)",
            "judge_text": answer_format.VERSION,
        },  # fmt: skip
        "versions": VERSIONS,
        "identity_policy": identity.manifest(mode),
        "equal_budget": equal_budget.manifest(sel) if EQUAL in names else None,
        "prompt_versions": prompt_versions(),
        "benchmark": benchmark_manifest(Path(args.prompts), items),
        "workload": {
            "max_tasks": settings.max_tasks,
            "max_claims": settings.max_claims,
            "max_calls_per_job": settings.max_calls_per_job,  # = request attempts (old name)
            "max_provider_request_attempts_per_job": settings.max_calls_per_job,
            "max_retries": settings.max_retries,
            "retry_policy": f"up to {settings.max_retries} transport retries per logical call "
            f"and up to {settings.max_retries} JSON re-asks; every HTTP attempt counts against "
            f"the {settings.max_calls_per_job}-attempt cap, and none is sent after it",
            "max_revisions": settings.max_revisions,
            "communication_rounds": settings.communication_rounds,
            "first_pass_calls": first_pass_calls(settings.max_tasks, settings.max_claims),
        },  # fmt: skip
        "preregistration": None,
        "heuristics": "key_point_coverage_heuristic and uncertainty_handled_heuristic are "
        "case-insensitive substring/regex heuristics, not judgments of correctness.",
        "token_notes": USAGE_NOTES,
    }
    if args.print_run_settings:  # what a preregistration manifest's run_settings must equal
        print(json.dumps(prereg.run_settings(metadata), indent=2, sort_keys=True))
        raise SystemExit(0)
    if mode == PRIMARY:
        if not (args.manifest and args.benchmark_version):
            raise SystemExit("primary mode requires --manifest and --benchmark-version")
        metadata["preregistration"] = prereg.verify(
            Path(args.manifest),
            Path(args.prompts),
            args.benchmark_version,
            prereg.run_settings(metadata),
            ROOT,
        )  # fmt: skip  -- raises SystemExit with the reason on any failed check
        metadata["preregistered"] = True
    else:
        metadata["note_development"] = (
            "DEVELOPMENT RUN: not a preregistered primary experiment. Provider identity is "
            "recorded but not enforced; results must not be reported as a verified, "
            "provider-pinned or preregistered benchmark."
        )
    if mock:
        metadata["note"] = (
            "MOCK RUN: at least one arm used the mock provider. Outputs are canned; "
            "numbers are not evidence of quality."
        )
    rows: list[dict[str, Any]] = []
    partial: dict[str, Any] | None = None  # arms already finished for an unfinished item
    if args.resume:
        rows, partial = resume_from(Path(args.resume), metadata, items)
        for row in rows:  # advance the RNG exactly as the original run did
            for c in row["comparisons"]:
                if order_pair(rng, *c["pair"]) != c["first_positions"]:
                    raise SystemExit("resume: judge order mismatch; start a fresh run")
        reused = [a for r in rows for a in r["arms"].values()] + [
            a for a in ((partial or {}).get("arms") or {}).values() if not a.get("error")
        ]
        guard.seed([c for a in reused for c in a.get("call_log", [])])  # same snapshot as before
    item_ids = [i["id"] for i in items]

    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = reserve_path(Path(args.out), ts)
    metadata.update(
        timestamp=ts,
        evaluation_id=path.stem,
        run_uid=uuid.uuid4().hex,  # unique per run: keys discarded work (timestamps can collide)
        status=RUNNING,
        started_at=now_iso(),
        finished_at=None,
        resumed_from=str(args.resume) if args.resume else None,
        progress={
            "last_stage": None,
            "updated_at": None,
            "completed_items": 0,
            "current_item": None,
            "running_arm": None,  # calls of the arm/judge in progress (survives a hard kill)
            "error": None,
        },
    )
    report: dict[str, Any] = {"metadata": metadata, "rows": rows}
    prior_recs: dict[str, dict[str, Any]] | None = None
    prior_problems: list[str] = []
    if args.resume:  # validate the earlier run's ledger before anything new is created
        co = metadata.get("resume_carryover") or {}
        prior = co.get("prior_ledger")
        if prior and Path(prior).is_file():
            prior_recs, prior_problems, header = al.AttemptLedger.read(Path(prior))
            owner = (header or {}).get("run_uid")
            native = {r["run_uid"] for r in prior_recs.values()
                      if r.get("run_uid") and not r.get("imported_from")}  # fmt: skip
            if (owner and owner != co["from_run_uid"]) or (
                not owner and native - {co["from_run_uid"]}
            ):
                path.unlink(missing_ok=True)  # the empty result file reserved for this run
                raise SystemExit(f"resume: ledger {Path(prior).name} belongs to run "
                                 f"{owner or sorted(native)}, not {co['from_run_uid']}")  # fmt: skip
    metadata["attempt_ledger"] = {"file": path.stem + ".attempts.jsonl", "version": al.VERSION,
                                  "imported_attempts": 0, "prior_missing": False,
                                  "write_failed": False}  # fmt: skip
    try:
        ledger = al.AttemptLedger(
            path.with_name(metadata["attempt_ledger"]["file"]), metadata["run_uid"]
        )
    except al.LedgerWriteError as e:  # fail closed: no ledger, no model request
        metadata.update(status=FAILED, finished_at=now_iso(),
                        infrastructure_error={"kind": "attempt_ledger", "stage": "create", "error": str(e)})  # fmt: skip
        metadata["attempt_ledger"]["write_failed"] = True
        write_atomic(path, report)
        raise

    def save(stage: str | None, *, final: bool = False) -> None:
        prog = metadata["progress"]
        if stage is not None:
            prog["last_stage"] = stage
        prog.update(updated_at=now_iso(), completed_items=len(rows))
        part = prog.get("current_item")
        report["accounting"] = accounting(rows, names, item_ids, part)
        pw = pairwise_report(rows, names, item_ids, part)
        report["pairwise_all_items"] = pw["all_items"]
        report["pairwise_common_items"] = pw["common_items"]
        report["pairwise_completed_only"] = pw["completed_only"]
        report["unknown_usage"] = unknown_usage_report(rows, names, item_ids, part)
        report["identity"] = identity_report(rows, names, item_ids, part, mode,
                                             guard.snapshots, judge_guard.snapshots)  # fmt: skip
        report["summary"] = summarise(rows, names, len(item_ids))
        report["attempt_ledger"] = {**metadata["attempt_ledger"],
                                    **ledger.summary(live=metadata["status"] == RUNNING)}  # fmt: skip
        report["disclosure"] = disclosure(
            rows, names, metadata.get("resume_carryover"), prog,
            {"records": ledger.records, "live": metadata["status"] == RUNNING,
             "problems": ledger.problems, "prior_missing": metadata["attempt_ledger"]["prior_missing"],
             "write_failed": bool(ledger.failed)})  # fmt: skip
        try:
            write_atomic(path, report)
        except OSError as e:
            if final:
                raise
            print(f"warning: checkpoint write failed ({e}); continuing", file=sys.stderr)

    last_call_save = 0.0

    def track(item_id: str, label: str) -> CallHook:
        """Record each settled call of an arm/judge in progress.running_arm and checkpoint it.
        The hook carries the ledger scope for the runners of this arm/judgment."""
        live: dict[str, Any] = {"item": item_id, "arm": label, "started_at": now_iso(), "calls": []}
        metadata["progress"]["running_arm"] = live

        def on_call(rec: dict[str, Any]) -> None:
            nonlocal last_call_save
            live["calls"].append(rec)
            if time.monotonic() - last_call_save >= CALL_SAVE_INTERVAL_S:
                last_call_save = time.monotonic()
                save(None)

        on_call.ledger = al.LedgerScope(ledger, item_id, label)  # type: ignore[attr-defined]
        return on_call

    def infrastructure_failure(e: al.LedgerWriteError, stage: str) -> None:
        """The durable accounting failed: stop the run, report it, never as an arm failure."""
        metadata.update(status=FAILED, finished_at=now_iso(),
                        infrastructure_error={"kind": "attempt_ledger", "stage": stage, "error": str(e)})  # fmt: skip
        metadata["progress"]["error"] = f"LedgerWriteError: {e}"
        metadata["attempt_ledger"]["write_failed"] = True
        save("aborted")
        ledger.close()

    try:
        if args.resume:  # carry every attempt of the resumed run forward, once per attempt id
            if prior_recs is not None:
                ledger.problems += prior_problems
                metadata["attempt_ledger"]["imported_attempts"] = ledger.import_records(
                    prior_recs, metadata["resume_carryover"]["from_run_uid"])  # fmt: skip
            else:
                metadata["attempt_ledger"]["prior_missing"] = True  # not authoritative
    except al.LedgerWriteError as e:
        infrastructure_failure(e, "resume_import")
        raise

    def ledger_ok() -> None:
        if ledger.failed:  # a write failed somewhere, even if a step swallowed the error
            raise al.LedgerWriteError(f"attempt ledger write failed earlier: {ledger.failed}")

    print(f"checkpoint: {path}", file=sys.stderr)
    save("started")
    try:
        for item in items[len(rows) :]:
            print(f"[{item['id']}] running {len(arms)} arms", file=sys.stderr)
            done = partial["arms"] if partial and partial["id"] == item["id"] else {}
            partial = None
            res: dict[str, Any] = {}
            metadata["progress"]["current_item"] = {"id": item["id"], "arms": res}
            for a in arms:
                if a.name in done and not done[a.name].get("error"):
                    res[a.name] = done[a.name]  # reused from the resumed checkpoint
                    _stop_if_unverified(mode, item["id"], res[a.name])
                    continue
                hook = track(item["id"], a.name)
                ctx = None
                if a.name == EQUAL:  # only numbers cross over: never the team's text or trace
                    team, base = res.get(TEAM) or {}, res.get(BASELINE) or {}
                    ctx = {
                        "target_tokens": team.get("total_tokens") if team.get("tokens_complete") else None,
                        "prior_tokens": base.get("total_tokens") if base.get("tokens_complete") else None,
                    }  # fmt: skip
                res[a.name] = await run_arm(a, judge, item, search, on_call=hook, context=ctx)
                ledger_ok()  # never continue to the next arm on a broken ledger
                res[a.name]["completed_at"] = now_iso()
                metadata["progress"]["running_arm"] = None
                save(f"{item['id']}:{a.name}")
                _stop_if_unverified(mode, item["id"], res[a.name])
            comps: list[dict[str, Any]] = []
            metadata["progress"]["current_item"]["comparisons"] = comps  # judge work in progress
            for x, y in pairs_for(names):
                hook = track(item["id"], f"pairwise:{x}:{y}")
                comps.append(await compare(judge, item, res, x, y, rng, on_call=hook))
                ledger_ok()
            metadata["progress"]["running_arm"] = None
            rows.append(
                {
                    "id": item["id"],
                    "field": item.get("field"),
                    "missing_info": item.get("missing_info", False),
                    "arms": res,
                    "comparisons": comps,
                    "completed_at": now_iso(),
                }
            )
            metadata["progress"]["current_item"] = None
            save(f"{item['id']}:done")
    except al.LedgerWriteError as e:
        infrastructure_failure(e, "run")
        raise
    except BaseException as e:  # Ctrl-C and cancellation included; a hard kill cannot be caught
        metadata["status"] = FAILED if isinstance(e, Exception) else INTERRUPTED
        metadata["progress"]["error"] = f"{type(e).__name__}: {e}"
        metadata["finished_at"] = now_iso()
        save("aborted")  # in-flight attempts are reported uncertain (interrupted_unknown)
        ledger.close()
        raise
    metadata["status"] = COMPLETED
    metadata["finished_at"] = now_iso()
    save("finished", final=True)
    ledger.close()
    return report, path


def print_table(report: dict[str, Any], path: Path) -> None:
    def f(v: Any) -> str:
        if isinstance(v, float):
            return f"{v:.0f}" if abs(v) >= 100 else f"{v:.3g}"
        return "-" if v is None else str(v)

    cols = [
        ("arm", None),
        ("ok", "items_ok"),
        ("err", "items_error"),
        ("lat_s", "mean_latency_s"),
        ("calls", "mean_model_calls"),
        ("tokens", "mean_total_tokens"),
        ("cost$", "mean_estimated_cost_usd"),
        ("unsup", "mean_unsupported_rate"),
        ("kp_cov*", "mean_key_point_coverage_heuristic"),
        ("uncert*", "uncertainty_handled_heuristic"),
        ("vsA all-items W/L/T/ps/nj", None),
    ]
    md = report["metadata"]
    allp = report["pairwise_all_items"]
    print(f"run mode: {md.get('run_mode')}; preregistered: {md.get('preregistered')}; "
          f"provider_pinning_verified: {report['identity']['provider_pinning_verified']}; "
          "quantization: requested only, not verified")  # fmt: skip
    print(f"PAIRWISE, ALL {allp['preregistered_items']} PREREGISTERED ITEMS (headline):")
    for key, p in allp["pairs"].items():
        x, y = key.split("_vs_")
        d = p["position_disagreement"]
        print(f"  {key}: {p['wins'][x]} {x} / {p['wins'][y]} {y} stable wins, {p['stable_ties']} "
              f"ties, {p['position_sensitive']} position-sensitive, {p['unjudged']} unjudged, "
              f"{p['not_run']} not run, of {p['denominator_items']} items; position "
              f"disagreement {d['numerator']}/{d['denominator']} judged pairs"
              + ("; unjudged and not-run pairs are not ties or losses" if p["not_judged"] else ""))  # fmt: skip
    lines = ["  ".join(f"{c:>18}" if i == 0 else f"{c:>8}" for i, (c, _) in enumerate(cols))]
    for name, s in report["summary"].items():
        pw = allp["pairs"].get(f"{BASELINE}_vs_{name}")
        wlt = (f"{pw['stable_losses']}/{pw['stable_wins']}/{pw['stable_ties']}/"
               f"{pw['position_sensitive']}/{pw['not_judged']} of {pw['denominator_items']}"
               if pw else "-")  # fmt: skip
        vals = [name] + [f(s[k]) for _, k in cols[1:-1]] + [wlt]
        lines.append("  ".join(f"{v:>18}" if i == 0 else f"{v:>8}" for i, v in enumerate(vals)))
    print("\n".join(lines))
    print(
        "* heuristic.  Quality columns cover completed answers only (see coverage below). "
        "vsA all-items = this arm's stable wins/losses/ties, position-sensitive and not-judged "
        "pairs against the baseline over ALL preregistered items, each judged in both orders."
    )
    acc = report["accounting"]
    for a in acc["arms"].values():
        o, z = a["outcomes"], a["preregistered_items"]
        print(f"items {a['label']}: {o['completed']} clean + {o['completed_degraded']} degraded "
              f"completions, {o['fallback']} fallback, {o['failed']} failed, {o['interrupted']} "
              f"interrupted, {o['unverified']} unverified, {o['not_run']} not run, of {z} "
              "preregistered")  # fmt: skip
    for name, s in report["summary"].items():
        print(f"{name}: {s['quality_coverage']['unsupported_claim_rate']}")
    ci = report["pairwise_common_items"]
    print(f"common items (every core arm judgeable): {ci['items']} of {ci['preregistered_items']}")
    for key, p in report["pairwise_completed_only"]["pairs"].items():
        x, y = key.split("_vs_")
        print(f"completed-only (conditional) {key}: {p['wins'][x]}/{p['wins'][y]}/"
              f"{p['stable_ties']}/{p['position_sensitive']} over {p['coverage']}")  # fmt: skip
    for name, s in report["summary"].items():
        j = s["unsupported_judge"]
        if j["failed"] or j["partial"] or j["not_run"]:
            print(
                f"unsupported judge {name}: {j['completed']} completed, {j['partial']} partial, "
                f"{j['failed']} failed, {j['not_run']} not run (failures excluded, not counted as 0)"
            )
        if s.get("fallback_rate"):
            print(f"team {name}: fallback rate {s['fallback_rate']} (never judged as team answers)")
        if name == EQUAL and s.get("budget", {}).get("unmatched"):
            print(
                f"{equal_budget.LABEL}: {s['budget']['unmatched']} item(s) unmatched, by reason: "
                f"{s['budget']['unmatched_by_reason']}"
            )
    uu = report["unknown_usage"].get("token_budget_matched_baseline")
    if uu and (uu["stopped_because_usage_unknown"] or uu["not_run_because_team_usage_unknown"]):
        print(f"unknown usage: arm C stopped {uu['stopped_because_usage_unknown']}, unmatched "
              f"{uu['unmatched_because_usage_unknown']}, not run (team usage unknown) "
              f"{uu['not_run_because_team_usage_unknown']}")  # fmt: skip
    for name, d in report["disclosure"].items():
        if isinstance(d, dict) and "call_ratio_vs_baseline" in d:
            print(
                f"disclosure {name}: calls x{f(d['call_ratio_vs_baseline'])}, "
                f"tokens x{f(d['token_ratio_vs_baseline'])} vs baseline"
            )
    if report["metadata"]["mock"]:
        print("MOCK RUN: numbers are not evidence of quality.")
    print(f"results: {path}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="seed-chain-eval", description=__doc__)
    ap.add_argument("--prompts", default=str(DEFAULT_PROMPTS))
    ap.add_argument("--out", default="results")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--limit", type=int)
    ap.add_argument("--ids", help="comma-separated item ids")
    ap.add_argument("--ablations", help=f"comma-separated or 'all'; from {sorted(ABLATIONS)}")
    ap.add_argument("--provider", choices=["mock"], help="force every arm and the judge to mock")
    ap.add_argument("--resume", help="earlier result/checkpoint file to continue from")
    ap.add_argument(
        "--no-equal-budget",
        action="store_true",
        help="skip arm C, the token-budget-matched baseline (development runs only; a primary "
        "run needs all three arms)",
    )
    ap.add_argument(
        "--mode",
        choices=[DEVELOPMENT, PRIMARY],
        default=DEVELOPMENT,
        help="development (default): provider identity recorded, never enforced, never "
        "reported as preregistered. primary: requires a committed preregistration manifest and "
        "a verified provider/model for every application-model reply; stops on the first "
        "unverified reply",
    )
    ap.add_argument("--manifest", help="primary mode: preregistration manifest (JSON, committed)")
    ap.add_argument("--benchmark-version", help="primary mode: must equal the manifest's")
    ap.add_argument(
        "--selector-attempts",
        type=int,
        default=equal_budget.SELECTOR_MAX_ATTEMPTS,
        choices=range(1, 4),
        help="arm C: maximum logical selector calls (JSON re-asks + 1); all are reserved",
    )
    ap.add_argument(
        "--print-run-settings",
        action="store_true",
        help="print the result-affecting settings a manifest's run_settings must equal; no calls",
    )
    args = ap.parse_args(argv)
    try:
        report, path = asyncio.run(run(args))
    except al.LedgerWriteError as e:
        print(f"stopped: attempt ledger persistence failed ({e}); accounting incomplete",
              file=sys.stderr)  # fmt: skip
        return 4
    except RunStopped as e:
        print(f"stopped: {e}", file=sys.stderr)
        return 3
    print_table(report, path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
