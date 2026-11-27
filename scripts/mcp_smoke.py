"""End-to-end smoke test of a Seed Chain MCP endpoint over Streamable HTTP (no auth headers).

    python scripts/mcp_smoke.py http://127.0.0.1:8000/mcp [--solve] [--prompt TEXT]
                                [--poll SECONDS] [--timeout SECONDS]

Checks that tools/list is exactly {solve, baseline, trace}, starts baseline (and solve with
--solve), requires each to return a job_id within 5 s, polls trace(job_id) until done, and prints
status, elapsed time, final text length and number of events. Exits non-zero on any failure.

WARNING: against a server with a real model provider every job spends API credit (one solve makes
dozens of model calls). CI should target a server running SEED_PROVIDER=mock.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import time
from typing import Any

from mcp import Client

EXPECTED_TOOLS = {"solve", "baseline", "trace"}
START_LIMIT_S = 5.0
CALL_TIMEOUT_S = 30.0


class SmokeFailure(Exception):
    pass


async def call(c: Client, tool: str, args: dict[str, Any], timeout: float) -> dict[str, Any]:
    r = await c.call_tool(tool, args, read_timeout_seconds=timeout)
    if r.is_error or not isinstance(r.structured_content, dict):
        raise SmokeFailure(f"{tool}: tool error: {r.content}")
    return r.structured_content


async def start(c: Client, kind: str, prompt: str) -> tuple[str, str, float]:
    t0 = time.monotonic()
    env = await call(c, kind, {"prompt": prompt}, START_LIMIT_S)
    took = time.monotonic() - t0
    if not isinstance(env.get("job_id"), str):
        raise SmokeFailure(f"{kind}: no job_id in response: {env}")
    if took > START_LIMIT_S:
        raise SmokeFailure(f"{kind}: job_id took {took:.1f}s (limit {START_LIMIT_S:g}s)")
    print(f"{kind}: job_id returned in {took:.2f}s (status {env.get('status')})")
    return kind, env["job_id"], t0


async def finish(c: Client, kind: str, job_id: str, t0: float, poll: float, timeout: float) -> None:
    while True:
        job = await call(c, "trace", {"job_id": job_id}, CALL_TIMEOUT_S)
        if "status" not in job:
            raise SmokeFailure(f"{kind}: trace failed: {job}")
        if job.get("done"):
            break
        if time.monotonic() - t0 > timeout:
            raise SmokeFailure(f"{kind}: not done after {timeout:g}s (status {job['status']})")
        await asyncio.sleep(poll)
    result = job.get("result") or {}
    text = result.get("final_text") or result.get("answer") or ""
    print(
        f"{kind}: status={job['status']} elapsed={time.monotonic() - t0:.1f}s "
        f"final_text_chars={len(text)} events={len(job.get('events') or [])}"
    )
    if job["status"] != "completed":
        raise SmokeFailure(f"{kind}: ended {job['status']}: {job.get('error')}")
    if not text:
        raise SmokeFailure(f"{kind}: completed without any final text")


async def smoke(args: argparse.Namespace) -> None:
    async with Client(args.url, read_timeout_seconds=CALL_TIMEOUT_S) as c:
        names = {t.name for t in (await c.list_tools()).tools}
        if names != EXPECTED_TOOLS:
            raise SmokeFailure(
                f"tools/list returned {sorted(names)}, want {sorted(EXPECTED_TOOLS)}"
            )
        print(f"tools: {sorted(names)}")
        kinds = ["baseline", "solve"] if args.solve else ["baseline"]
        jobs = [await start(c, kind, args.prompt) for kind in kinds]
        await asyncio.gather(*(finish(c, *job, args.poll, args.timeout) for job in jobs))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("url", help="MCP endpoint, e.g. https://<host>/mcp")
    p.add_argument("--solve", action="store_true", help="also run solve (many model calls)")
    p.add_argument("--prompt", default="In two sentences: why is the sky blue?")
    p.add_argument("--poll", type=float, default=15.0, help="seconds between trace calls")
    p.add_argument("--timeout", type=float, default=1200.0, help="max seconds per job")
    args = p.parse_args()
    try:
        asyncio.run(smoke(args))
    except Exception as e:  # includes transport errors, often wrapped in exception groups
        while isinstance(e, BaseExceptionGroup) and len(e.exceptions) == 1:
            e = e.exceptions[0]
        print(f"FAIL: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)
    print("OK")


if __name__ == "__main__":
    main()
