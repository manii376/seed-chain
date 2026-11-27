"""Baseline (arm A) vs team (arm B) evaluation harness, with optional ablation arms.

Every number written is computed from the runs made here. Mock runs are flagged and are not
evidence of quality.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import re
import subprocess  # noqa: S404 - only `git rev-parse HEAD`
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from seed_chain.config import ModelConfig, Settings, judge_from_env, load_settings, model_from_env
from seed_chain.contracts import LeakReport
from seed_chain.models import PairwiseVerdict
from seed_chain.pipeline import ABLATIONS, Pipeline
from seed_chain.prompts import wrap_data
from seed_chain.provider import CallHook, Provider, Runner, make_provider
from seed_chain.search import NullSearch, SearchTool, make_search

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_PROMPTS = ROOT / "benchmarks" / "prompts.jsonl"
BASELINE = "baseline"
TEAM = "team"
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


def team_answer_text(result: dict[str, Any]) -> str:
    """Team answer as plain prose (no claim-id citations, which would reveal the arm to a judge)."""
    fa = result.get("final_answer")
    if not fa:
        return result.get("final_text") or ""
    text = " ".join(s["sentence"] for s in fa["answer"])
    if fa["assumptions_section"]:
        text += "\n\nAssumptions:\n" + "\n".join(
            f"- {s['sentence']}" for s in fa["assumptions_section"]
        )
    return text


def team_sentences(result: dict[str, Any]) -> list[str]:
    fa = result.get("final_answer")
    if not fa:
        return split_sentences(result.get("final_text") or "")
    return [s["sentence"] for s in fa["answer"] + fa["assumptions_section"]]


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
        "open_gaps": len(result.get("open_gaps", [])),
        "stage_status": {k: v.get("status") for k, v in stages.items()},
        "degraded_stages": [
            k for k, v in stages.items() if v.get("status") in ("failed", "partial", "incomplete")
        ],
    }


def order_pair(rng: random.Random, baseline_arm: str, team_arm: str) -> dict[str, str]:
    """Randomise which arm is shown as answer A. Returns {"A": arm, "B": arm}."""
    if rng.random() < 0.5:
        return {"A": baseline_arm, "B": team_arm}
    return {"A": team_arm, "B": baseline_arm}


def map_winner(winner: str, positions: dict[str, str]) -> str:
    """Map a judge verdict ("A"/"B"/"tie") back to the arm name (or "tie")."""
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
    for k in ("seed", "prompts_file", "mock", "arms", "judge", "search", "git_commit"):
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
    return rows, partial


def _arm_ok(arm: Any, name: str) -> bool:
    return isinstance(arm, dict) and arm.get("arm") == name and "error" in arm


def _row_ok(row: Any, names: list[str]) -> bool:
    return (
        isinstance(row, dict)
        and isinstance(row.get("id"), str)
        and isinstance(row.get("arms"), dict)
        and list(row["arms"]) == names
        and all(_arm_ok(a, n) for n, a in row["arms"].items())
        and isinstance(row.get("pairwise"), list)
        and [p.get("team_arm") for p in row["pairwise"]] == names[1:]  # one RNG draw each
        and all(isinstance(p.get("positions"), dict) for p in row["pairwise"])
    )


# ---------------------------------------------------------------- run


class Arm:
    def __init__(self, name: str, cfg: ModelConfig, settings: Settings, ablations: set[str]):
        self.name = name
        self.cfg = cfg
        self.settings = settings.model_copy(update={"model": cfg})
        self.ablations = ablations
        self.provider: Provider = make_provider(cfg, settings.max_retries)

    def runner(self, on_call: CallHook | None = None) -> Runner:  # fresh per item: per-run usage
        s = self.settings
        return Runner(
            self.provider, self.cfg, s.max_calls_per_job, s.max_retries, s.concurrency, on_call
        )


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
        return out, judge_report(r)
    out["attempts"] = r.usage.calls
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
        "model_calls": u["calls"],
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


async def run_arm(
    arm: Arm,
    judge: Arm,
    item: dict[str, Any],
    search: SearchTool,
    *,
    on_call: CallHook | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {"arm": arm.name, "model": arm.cfg.model, "error": None}
    p = Pipeline(arm.runner(on_call), arm.settings, search, ablations=arm.ablations)
    t0 = time.perf_counter()
    try:
        if arm.name == BASELINE:
            res = await p.baseline(item["prompt"])
            text, sentences = res["answer"], split_sentences(res["answer"])
            row["trace"] = {
                "mode": "baseline",
                "stages": {"generalist_answer": {"status": "completed"}},
            }
        else:
            res = await p.solve(item["prompt"])
            text, sentences = team_answer_text(res), team_sentences(res)
            row["team"] = team_metrics(res)
            row["trace"] = {k: v for k, v in res.items() if k not in ("usage", "latency_s")}
        row.update(usage_row(res))
        row["answer"] = text
        row["key_point_coverage_heuristic"] = key_point_coverage(text, item.get("key_points", []))
        row["uncertainty_handled_heuristic"] = (
            handles_uncertainty(text) if item.get("missing_info") else None
        )
    except Exception as e:  # noqa: BLE001 - per-item errors are recorded, never fatal
        row["error"] = f"{type(e).__name__}: {e}"
        # the calls made before the failure were spent: keep their usage and what was recorded
        row.update(usage_row({"usage": p.usage_report(),
                              "latency_s": round(time.perf_counter() - t0, 3)}))  # fmt: skip
        row["trace"] = (
            {"mode": "baseline",
             "stages": {"generalist_answer": {"status": "failed", "error": row["error"]}}}
            if arm.name == BASELINE
            else p.partial_trace(row["error"])
        )  # fmt: skip
        row["unsupported"] = _not_run("arm failed")
        return row
    row["unsupported"], row["judge_usage"] = await judge_unsupported(
        judge, item, sentences, on_call
    )
    return row


async def pairwise(
    judge: Arm,
    item: dict[str, Any],
    base: dict[str, Any],
    team: dict[str, Any],
    rng: random.Random,
    *,
    on_call: CallHook | None = None,
) -> dict[str, Any]:
    """status: completed | failed (judge error: no winner, never a tie) | not_run (an arm failed)."""
    pos = order_pair(
        rng, base["arm"], team["arm"]
    )  # drawn even on error: keeps the RNG stream stable
    out: dict[str, Any] = {"baseline_arm": base["arm"], "team_arm": team["arm"], "positions": pos}
    if base.get("error") or team.get("error"):
        out.update(status="not_run", error="arm failed; not judged")
        return out
    answers = {base["arm"]: base["answer"], team["arm"]: team["answer"]}
    r = judge.runner(on_call)
    try:
        v = await r.json(
            "pairwise_judge",
            {
                "prompt": wrap_data(item["prompt"]),
                "answer_a": wrap_data(answers[pos["A"]]),
                "answer_b": wrap_data(answers[pos["B"]]),
                "reference": wrap_data(item.get("reference", "")),
            },
            PairwiseVerdict,
        )
    except Exception as e:  # noqa: BLE001
        out.update(status="failed", error=f"{type(e).__name__}: {e}", attempts=r.usage.calls,
                   judge_usage=judge_report(r))  # fmt: skip
        return out
    out.update(
        status="completed",
        winner_position=v.winner,
        winner_arm=map_winner(v.winner, pos),
        reason=v.reason,
        attempts=r.usage.calls,
        judge_usage=judge_report(r),
    )
    return out


def _mean(xs: list[Any]) -> float | None:
    vals = [x for x in xs if isinstance(x, int | float) and not isinstance(x, bool)]
    return round(mean(vals), 4) if vals else None


def _judgment_status(u: Any) -> str:
    """Status of an unsupported-claim judgment, inferring it for rows written before statuses."""
    if not isinstance(u, dict) or not u:
        return "not_run"
    return u.get("status") or ("failed" if "error" in u else "completed")


def _pairwise_status(p: dict[str, Any]) -> str:
    if "status" in p:
        return p["status"]
    if "winner_arm" in p:
        return "completed"
    return "not_run" if p.get("error") == "arm failed; not judged" else "failed"


def summarise(rows: list[dict[str, Any]], arm_names: list[str]) -> dict[str, Any]:
    """Over completed items only. Unavailable measurements (failed arm, failed judge, missing
    token usage) are excluded from means and totals and counted separately, never read as 0."""
    arms: dict[str, Any] = {}
    for name in arm_names:
        every = [r["arms"][name] for r in rows]
        ok = [a for a in every if not a.get("error")]
        failed_arms = [a for a in every if a.get("error")]
        tok = [a for a in ok if a.get("tokens_complete", True)]
        unc = [a["uncertainty_handled_heuristic"] for a in ok]
        unc = [u for u in unc if u is not None]
        judgments = [a.get("unsupported") for a in ok]
        jstatus = [_judgment_status(u) for u in judgments]
        measured = [
            u for u, s in zip(judgments, jstatus, strict=True) if s in ("completed", "partial")
        ]
        s: dict[str, Any] = {
            "items_ok": len(ok),
            "items_error": len(failed_arms),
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
            "mean_key_point_coverage_heuristic": _mean(
                [a.get("key_point_coverage_heuristic") for a in ok]
            ),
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
                "not_run": jstatus.count("not_run") + len(failed_arms),
            },
            "mean_unsupported_rate": _mean([u.get("unsupported_rate") for u in measured]),
            "total_unsupported_sentences": (
                sum(u["unsupported"] for u in measured) if measured else None
            ),
            "total_judged_sentences": (
                sum(u.get("judged", u.get("sentences", 0)) for u in measured) if measured else None
            ),
            "uncertainty_handled_heuristic": f"{sum(unc)}/{len(unc)}" if unc else None,
        }
        if name != BASELINE:
            tm = [a["team"] for a in ok]
            s.update(
                {
                    f"mean_{k}": _mean([t.get(k) for t in tm])
                    for k in (
                        "claim_support_coverage",
                        "contradictions_found",
                        "revision_effectiveness",
                        "baseline_claims_rejected",
                    )
                }
            )
            s["fallback_used"] = sum(t["fallback_used"] for t in tm)
            pw = [p for r in rows for p in r["pairwise"] if p["team_arm"] == name]
            pstatus = [_pairwise_status(p) for p in pw]
            judged = [p for p, st in zip(pw, pstatus, strict=True) if st == "completed"]
            s["pairwise_vs_baseline"] = {
                "wins": sum(p["winner_arm"] == name for p in judged),
                "losses": sum(p["winner_arm"] == BASELINE for p in judged),
                "ties": sum(p["winner_arm"] == "tie" for p in judged),
                "not_judged": len(pw) - len(judged),
                "judge_failed": pstatus.count("failed"),
                "arm_failed": pstatus.count("not_run"),
                "team_shown_as_A": sum(p["positions"]["A"] == name for p in pw),
            }
        arms[name] = s
    return arms


def disclosure(rows: list[dict[str, Any]], arm_names: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "note": "Team arms make many more model calls than the single-call baseline; compare "
        "quality metrics with this compute difference in mind. Judge calls are excluded.",
        "reported_cost": {
            "arms": cost_total([r["arms"][n] for r in rows for n in arm_names]),
            "judge": cost_total(
                [a["judge_usage"] for r in rows for a in r["arms"].values() if a.get("judge_usage")]
                + [p["judge_usage"] for r in rows for p in r["pairwise"] if p.get("judge_usage")]
            ),
            "note": "provider-reported USD; `usd` is null unless every call reported a charge "
            "(`known_usd` is then only a lower bound). Never mixed with estimated_cost_usd.",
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
            "note": "ratios over items where both arms succeeded (tokens: where every call of "
            "both arms reported usage)",
        }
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

    arms = [
        Arm(BASELINE, cfgs["baseline"], settings, set()),
        Arm(TEAM, cfgs["team"], settings, set()),
    ]
    arms += [Arm(f"{TEAM}-{a}", cfgs["team"], settings, {a}) for a in ablations]
    judge = Arm("judge", cfgs["judge"], settings, set())
    names = [a.name for a in arms]

    items = load_items(Path(args.prompts), args.ids.split(",") if args.ids else None, args.limit)
    rng = random.Random(args.seed)  # noqa: S311 - reproducible ordering, not crypto
    metadata: dict[str, Any] = {
        "timestamp": None,
        "git_commit": git_commit(),
        "seed": args.seed,
        "mock": mock,
        "prompts_file": str(args.prompts),
        "items": [i["id"] for i in items],
        "arms": {a.name: {**public_cfg(a.cfg), "ablations": sorted(a.ablations)} for a in arms},
        "judge": public_cfg(judge.cfg),
        "search": "none" if isinstance(search, NullSearch) else settings.search,
        "heuristics": "key_point_coverage_heuristic and uncertainty_handled_heuristic are "
        "case-insensitive substring/regex heuristics, not judgments of correctness.",
        "token_notes": USAGE_NOTES,
    }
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
            for p in row["pairwise"]:
                if order_pair(rng, p["baseline_arm"], p["team_arm"]) != p["positions"]:
                    raise SystemExit("resume: judge order mismatch; start a fresh run")

    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = reserve_path(Path(args.out), ts)
    metadata.update(
        timestamp=ts,
        evaluation_id=path.stem,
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

    def save(stage: str | None, *, final: bool = False) -> None:
        prog = metadata["progress"]
        if stage is not None:
            prog["last_stage"] = stage
        prog.update(updated_at=now_iso(), completed_items=len(rows))
        report["summary"] = summarise(rows, names)
        report["disclosure"] = disclosure(rows, names)
        try:
            write_atomic(path, report)
        except OSError as e:
            if final:
                raise
            print(f"warning: checkpoint write failed ({e}); continuing", file=sys.stderr)

    last_call_save = 0.0

    def track(item_id: str, label: str) -> CallHook:
        """Record each settled call of an arm/judge in progress.running_arm and checkpoint it."""
        live: dict[str, Any] = {"item": item_id, "arm": label, "started_at": now_iso(), "calls": []}
        metadata["progress"]["running_arm"] = live

        def on_call(rec: dict[str, Any]) -> None:
            nonlocal last_call_save
            live["calls"].append(rec)
            if time.monotonic() - last_call_save >= CALL_SAVE_INTERVAL_S:
                last_call_save = time.monotonic()
                save(None)

        return on_call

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
                    continue
                hook = track(item["id"], a.name)
                res[a.name] = await run_arm(a, judge, item, search, on_call=hook)
                res[a.name]["completed_at"] = now_iso()
                metadata["progress"]["running_arm"] = None
                save(f"{item['id']}:{a.name}")
            pw = []
            for n in names[1:]:
                hook = track(item["id"], f"pairwise:{n}")
                pw.append(await pairwise(judge, item, res[BASELINE], res[n], rng, on_call=hook))
            metadata["progress"]["running_arm"] = None
            rows.append(
                {
                    "id": item["id"],
                    "field": item.get("field"),
                    "missing_info": item.get("missing_info", False),
                    "arms": res,
                    "pairwise": pw,
                    "completed_at": now_iso(),
                }
            )
            metadata["progress"]["current_item"] = None
            save(f"{item['id']}:done")
    except BaseException as e:  # Ctrl-C and cancellation included; a hard kill cannot be caught
        metadata["status"] = FAILED if isinstance(e, Exception) else INTERRUPTED
        metadata["progress"]["error"] = f"{type(e).__name__}: {e}"
        metadata["finished_at"] = now_iso()
        save("aborted")
        raise
    metadata["status"] = COMPLETED
    metadata["finished_at"] = now_iso()
    save("finished", final=True)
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
        ("W/L/T", None),
    ]
    lines = ["  ".join(f"{c:>18}" if i == 0 else f"{c:>8}" for i, (c, _) in enumerate(cols))]
    for name, s in report["summary"].items():
        pw = s.get("pairwise_vs_baseline")
        wlt = f"{pw['wins']}/{pw['losses']}/{pw['ties']}" if pw else "-"
        vals = [name] + [f(s[k]) for _, k in cols[1:-1]] + [wlt]
        lines.append("  ".join(f"{v:>18}" if i == 0 else f"{v:>8}" for i, v in enumerate(vals)))
    print("\n".join(lines))
    print("* heuristic.  W/L/T = pairwise vs baseline (judge order randomised).")
    for name, s in report["summary"].items():
        j = s["unsupported_judge"]
        if j["failed"] or j["partial"] or j["not_run"]:
            print(
                f"unsupported judge {name}: {j['completed']} completed, {j['partial']} partial, "
                f"{j['failed']} failed, {j['not_run']} not run (failures excluded, not counted as 0)"
            )
        pw = s.get("pairwise_vs_baseline")
        if pw and pw["not_judged"]:
            print(
                f"pairwise {name}: {pw['not_judged']} not judged ({pw['judge_failed']} judge "
                f"failures, {pw['arm_failed']} arm failures); not counted as ties or losses"
            )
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
    args = ap.parse_args(argv)
    report, path = asyncio.run(run(args))
    print_table(report, path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
