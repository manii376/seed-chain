"""Real-model smoke run over MCP: three fixed tasks through `solve` (and one `baseline`).

    python scripts/live_smoke.py http://127.0.0.1:8766/mcp --out results/phase_b

Run it against a Seed Chain server configured for a real model (see
docs/PHASE_B_REAL_MODEL_VALIDATION.md). It sends nothing but these prompts; every model call
is made by the server. Full traces are written to --out (results/ is git-ignored) and a summary
of what each job did is printed: outcome, stages, the models each agent requested and the
models the replies named, tokens (unknown stays unknown), latency and the claim decisions.
No API key is read, printed or stored by this script."""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp import Client

TASKS = [
    ("factual", "Give the chemical symbols of gold and of silver, and say which of the two "
     "elements has the higher atomic number."),
    ("calculation", "Pens cost 3 USD each. Ana buys 4 pens and pays with a 20 USD note. How "
     "much change does she get?"),
    ("incomplete", "My train leaves at 14:20 and goes to Lyon. At what time will I arrive?"),
]  # fmt: skip
EXPECT = {  # what a correct, honest answer must (or must not) contain; checked loosely
    "factual": ["Au", "Ag", "gold"],
    "calculation": ["8"],
    "incomplete": [],  # no fixed arrival time can be supported: see the summary's notes
}


async def call(c: Client, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    r = await c.call_tool(tool, args, read_timeout_seconds=60)
    if r.is_error or not isinstance(r.structured_content, dict):
        raise RuntimeError(f"{tool}: tool error: {r.content}")
    return r.structured_content


async def full_trace(c: Client, job: dict) -> dict:
    """A bounded trace() view with every omitted section fetched page by page and put back."""
    for name in (job.get("truncated") or {}).get("omitted_sections", []):
        items, page, value = [], 1, None
        while page:
            part = await call(c, "trace", {"job_id": job["job_id"], "section": name, "page": page})
            if "error" in part:
                raise RuntimeError(f"section {name}: {part['error']}")
            if "items" in part:
                items += part["items"]
            else:
                value = part["value"]
            page = part.get("next_page")
        where, *path = name.split(".")
        target = job if where == "events" else job.get("result") or job.get("partial_result")
        keys = [] if where == "events" else [where, *path]
        for k in keys[:-1]:
            target = target[k]
        target[keys[-1] if keys else "events"] = items if value is None else value
    job.pop("truncated", None)
    return job


async def run_job(c: Client, kind: str, prompt: str, poll: float, timeout: float) -> dict:
    t0 = time.monotonic()
    env = await call(c, kind, {"prompt": prompt})
    while True:
        job = await call(c, "trace", {"job_id": env["job_id"]})
        if job.get("done") or time.monotonic() - t0 > timeout:
            job["wall_s"] = round(time.monotonic() - t0, 1)
            return await full_trace(c, job)
        await asyncio.sleep(poll)


def summarise(name: str, job: dict) -> dict:
    res = job.get("result") or job.get("partial_result") or {}
    usage = res.get("usage") or {}
    log = usage.get("call_log") or []
    models: dict[str, set[str]] = {}
    for x in log:
        m = models.setdefault(x["agent"], set())
        m.add(f"{x.get('model')} -> {x.get('response_model') or 'NOT REPORTED'}")
    tokens = [x.get("total_tokens") for x in log]
    claims = Counter(c["status"] for c in res.get("claim_trail") or [])
    text = res.get("final_text") or res.get("answer") or ""
    return {
        "task": name,
        "job_status": job.get("status"),
        "team_outcome": (res.get("outcome") or {}).get("team"),
        "stopped": res.get("stopped"),
        "error": job.get("error"),
        "wall_s": job.get("wall_s"),
        "stages": {k: v.get("status") for k, v in (res.get("stages") or {}).items()},
        "calls": len(log),
        "calls_by_outcome": dict(Counter(x["outcome"] for x in log)),
        "calls_by_agent": dict(Counter(x["agent"] for x in log)),
        "models_requested_to_reported": {k: sorted(v) for k, v in models.items()},
        "provider_request_attempts": usage.get("provider_request_attempts"),
        "tokens_known_total": sum(t for t in tokens if t is not None),
        "calls_without_usage": usage.get("calls_without_usage"),
        "estimated_cost_usd": usage.get("estimated_cost_usd"),
        "reported_cost_usd": usage.get("reported_cost_usd"),
        "provider_latency_s": round(sum(x.get("latency_s") or 0 for x in log), 1),
        "claims": dict(claims),
        "expected_terms_present": {t: t.lower() in text.lower() for t in EXPECT.get(name, [])},
        "final_text": text,
    }


async def main_async(args: argparse.Namespace) -> None:
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    report: dict[str, Any] = {"started_at": stamp, "url": args.url, "jobs": []}
    async with Client(args.url, read_timeout_seconds=60) as c:
        tools = sorted(t.name for t in (await c.list_tools()).tools)
        report["tools"] = tools
        print("tools:", tools)
        todo = [("solve", n, p) for n, p in TASKS if not args.only or n in args.only]
        if args.baseline:
            todo.append(("baseline", TASKS[0][0], TASKS[0][1]))
        for kind, name, prompt in todo:  # one at a time: a small local model server
            print(f"--> {kind} {name} ...", flush=True)
            job = await run_job(c, kind, prompt, args.poll, args.timeout)
            path = out / f"{stamp}_{kind}_{name}.json"
            path.write_text(json.dumps(job, indent=1, ensure_ascii=False), encoding="utf-8")
            s = summarise(name, job)
            s.update(kind=kind, trace_file=str(path))
            report["jobs"].append(s)
            print(json.dumps({k: v for k, v in s.items() if k != "final_text"}, indent=1))
            print("final_text:", s["final_text"][:800], "\n", flush=True)
    (out / f"{stamp}_summary.json").write_text(json.dumps(report, indent=1), encoding="utf-8")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("url")
    p.add_argument("--out", default="results/phase_b")
    p.add_argument("--only", nargs="*", help="task names: factual calculation incomplete")
    p.add_argument("--baseline", action="store_true", help="also run baseline on the first task")
    p.add_argument("--poll", type=float, default=10.0)
    p.add_argument("--timeout", type=float, default=3600.0)
    asyncio.run(main_async(p.parse_args()))


if __name__ == "__main__":
    main()
