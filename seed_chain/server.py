"""MCP server exposing exactly three tools: solve, baseline, trace."""

from __future__ import annotations

import argparse
import asyncio
import logging
from typing import Any

from mcp.server.mcpserver import MCPServer

from seed_chain.config import Settings, load_settings
from seed_chain.pipeline import InputError, Pipeline
from seed_chain.provider import BudgetExceeded, Provider, ProviderError, Runner, make_provider
from seed_chain.search import SearchTool, make_search
from seed_chain.store import Store

log = logging.getLogger("seed_chain")


class JobService:
    """Starts jobs in the background, persists every stage, and serves traces."""

    def __init__(
        self,
        settings: Settings,
        provider: Provider | None = None,
        search: SearchTool | None = None,
        store: Store | None = None,
    ) -> None:
        self.s = settings
        self.provider = provider or make_provider(settings.model, settings.max_retries)
        self.search = search or make_search(settings.search, settings.search_url)
        self.store = store or Store(settings.db_path)
        self._tasks: set[asyncio.Task[None]] = set()
        self._running = asyncio.Semaphore(
            max(1, settings.concurrency)
        )  # bounds concurrent jobs too

    def _pipeline(self, job_id: str) -> Pipeline:
        runner = Runner(
            self.provider,
            self.s.model,
            max_calls=self.s.max_calls_per_job,
            max_retries=self.s.max_retries,
            concurrency=self.s.concurrency,
        )
        return Pipeline(
            runner, self.s, self.search, on_event=lambda st, p: self.store.event(job_id, st, p)
        )

    async def _run(self, job_id: str, kind: str, prompt: str) -> None:
        pipe = self._pipeline(job_id)
        try:
            async with self._running:
                coro = pipe.solve(prompt) if kind == "solve" else pipe.baseline(prompt)
                result = await asyncio.wait_for(coro, timeout=self.s.job_timeout_s)
            self.store.finish(job_id, {"job_id": job_id, **result})
        except TimeoutError:
            self.store.finish(job_id, None, f"timeout after {self.s.job_timeout_s:g}s")
        except (ProviderError, BudgetExceeded, InputError) as e:
            self.store.finish(job_id, None, str(e)[:500])
        except Exception as e:  # never leak internals (or secrets) through error text
            log.exception("job %s crashed", job_id)
            self.store.finish(job_id, None, f"internal error ({type(e).__name__})")

    async def start(self, kind: str, prompt: str) -> dict[str, Any]:
        if not isinstance(prompt, str) or not prompt.strip():
            return {"error": "prompt must be a non-empty string"}
        if len(prompt) > self.s.max_prompt_chars:
            return {"error": f"prompt exceeds {self.s.max_prompt_chars} characters"}
        if len(self._tasks) >= 4 * max(1, self.s.concurrency):
            return {"error": "server busy: too many queued jobs, retry later"}
        job_id = self.store.create(kind, prompt)
        task = asyncio.create_task(self._run(job_id, kind, prompt))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        if self.s.solve_wait_s > 0:
            await asyncio.wait({task}, timeout=self.s.solve_wait_s)
        return self.envelope(job_id)

    def envelope(self, job_id: str) -> dict[str, Any]:
        job = self.store.get(job_id)
        if job is None:
            return {"error": "unknown job_id"}
        out = {"job_id": job_id, "kind": job["kind"], "status": job["status"]}
        if job["status"] == "completed":
            out["result"] = job["result"]
        elif job["status"] == "failed":
            out["error"] = job["error"]
        else:
            out["poll"] = "call trace(job_id) until status is completed or failed"
        return out

    def trace(self, job_id: str) -> dict[str, Any]:
        if not isinstance(job_id, str) or not 10 <= len(job_id) <= 64:
            return {"error": "unknown job_id"}
        job = self.store.get(job_id)
        return job if job is not None else {"error": "unknown job_id"}


def build_server(service: JobService) -> MCPServer:
    mcp = MCPServer("seed-chain")

    @mcp.tool()
    async def solve(prompt: str) -> dict[str, Any]:
        """Run the Chain of Command team on a prompt. Returns a job envelope; when status is
        'running', poll trace(job_id). The completed result holds final_answer (sentences with
        claim ids), claim_trail and rejected_baseline_claims."""
        return await service.start("solve", prompt)

    @mcp.tool()
    async def baseline(prompt: str) -> dict[str, Any]:
        """Run the strong single-agent baseline on a prompt. Returns a job envelope like solve."""
        return await service.start("baseline", prompt)

    @mcp.tool()
    async def trace(job_id: str) -> dict[str, Any]:
        """Return persisted status, stage events and (when finished) the full result of a job."""
        return service.trace(job_id)

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed Chain MCP server")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    settings = load_settings()
    logging.basicConfig(
        level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)  # request lines are noise
    mcp = build_server(JobService(settings))
    if args.transport == "stdio":
        mcp.run()
    else:
        mcp.run(transport="streamable-http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
