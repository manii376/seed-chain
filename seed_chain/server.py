"""MCP server exposing exactly three tools: solve, baseline, trace."""

# No `from __future__ import annotations`: the SDK evaluates tool signatures against module
# globals, so the per-server Annotated parameter types built in build_server must be real objects.

import argparse
import asyncio
import logging
import os
import sqlite3
from collections import OrderedDict
from typing import Annotated, Any

import uvicorn
from mcp.server.mcpserver import MCPServer
from pydantic import Field
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from seed_chain.config import Settings, load_settings
from seed_chain.pipeline import InputError, Pipeline, finalize_deadline, work_deadline
from seed_chain.provider import BudgetExceeded, Provider, ProviderError, Runner, make_provider
from seed_chain.search import SearchTool, make_search
from seed_chain.store import DailyLimitReached, Store
from seed_chain.trace_view import bounded, section

log = logging.getLogger("seed_chain")

TRANSPORTS = ("stdio", "streamable-http")
UNKNOWN_JOB = "unknown job_id: no job with this id exists on this server"
POLL = "Call trace(job_id) every 15-30 seconds until done is true."
INTERRUPTED = "interrupted: the server shut down before this job finished"

SOLVE_DESCRIPTION = (
    "Submit a task to the full multi-agent team (planner, specialists, independent verifiers, "
    "final writer). Returns a job_id immediately; the team usually needs several minutes. Call "
    "trace(job_id) every 15-30 seconds until done is true. The completed result contains "
    "final_text (the answer, each sentence tagged with the ids of the claims that support it; "
    "if the team ran out of time or budget, outcome.team is partial and only claims that "
    "passed verification are written, or unavailable with no answer), "
    "claim_trail (each claim with its evidence, verification and decision), sources (retrieved "
    "external sources, if search is enabled on this server) and a record of what each agent did."
)
BASELINE_DESCRIPTION = (
    "Run the same task with one generalist agent, without the specialist team or verification, "
    "for comparison with solve. Returns a job_id promptly; the answer can still take a minute or "
    "more. Get it with trace(job_id)."
)
TRACE_DESCRIPTION = (
    "Get the status and results of a solve or baseline job. status is queued, running, "
    "completed, failed or interrupted; done is true once the status will not change. A completed "
    "job includes result (the final answer and full trace). A failed or interrupted job includes "
    "error and, when anything was recorded, partial_result. events lists progress with "
    "timestamps. Poll every 15-30 seconds while done is false. An unknown job_id returns an error. "
    "If a trace is too large, its biggest sections are replaced by stubs listed in truncated; fetch "
    "each with trace(job_id, section=<name>, page=1) and follow next_page."
)


def _drop_cached_tokens(record: dict[str, Any] | None) -> dict[str, Any] | None:
    # Per-call prompt-cache hits are a cross-client side channel on a shared provider account.
    for call in ((record or {}).get("usage") or {}).get("call_log") or []:
        call.pop("cached_tokens", None)
    return record


class JobService:
    """Starts jobs in the background, persists every stage, and serves traces."""

    def __init__(
        self,
        settings: Settings,
        provider: Provider | None = None,
        search: SearchTool | None = None,
        store: Store | None = None,
        verifier: Provider | None = None,
    ) -> None:
        self.s = settings
        self._owned: list[Any] = []  # providers built here, closed by aclose()
        if provider is None:
            provider = make_provider(settings.model, settings.max_retries)
            self._owned.append(provider)
            # the blind verifier's own model, if configured (it shares the job's request
            # budget). Never built beside an injected provider: a caller injecting a mock team
            # must also inject the verifier, so no real endpoint is called unasked.
            if verifier is None and settings.verifier_model is not None:
                verifier = make_provider(settings.verifier_model, settings.max_retries)
                self._owned.append(verifier)
        if verifier is not None and settings.verifier_model is None:
            raise ValueError("an injected verifier needs settings.verifier_model (its config)")
        self.provider = provider
        self.verifier: Provider | None = verifier
        self.search = search or make_search(
            settings.search, settings.search_url, settings.search_api_key
        )
        self.store = store or Store(settings.db_path)
        self._tasks: set[asyncio.Task[None]] = set()
        # finished jobs never change, so their (possibly paged) views are cached: polling a large
        # completed job must not re-parse and re-serialise it on the event loop every time
        self._views: OrderedDict[tuple[str, str | None, int], dict[str, Any]] = OrderedDict()
        self._running = asyncio.Semaphore(
            max(1, settings.concurrency)
        )  # bounds concurrent jobs too

    async def aclose(self) -> None:
        """Close the HTTP clients of the providers this service built (injected ones belong to
        the caller). The server process keeps one per model for its lifetime."""
        for p in self._owned:
            if close := getattr(p, "aclose", None):
                await close()

    def _pipeline(self, job_id: str) -> Pipeline:
        runner = Runner(
            self.provider,
            self.s.model,
            max_calls=self.s.max_calls_per_job,
            max_retries=self.s.max_retries,
            concurrency=self.s.concurrency,
            overrides={"blind_verifier": (self.verifier, self.s.verifier_model)}
            if self.verifier is not None and self.s.verifier_model is not None
            else None,
        )
        return Pipeline(
            runner,
            self.s,
            self.search,
            on_event=lambda st, p: self.store.event(job_id, st, p),
            # stop launching work early enough that finalization fits inside job_timeout_s
            deadline_s=(work := work_deadline(self.s.job_timeout_s, self.s.model.timeout_s)),
            finalize_by_s=max(work, finalize_deadline(self.s.job_timeout_s)),
        )

    @staticmethod
    def _partial(pipe: Pipeline, error: str) -> dict[str, Any] | None:
        if pipe.mode is None:  # never started: nothing was recorded
            return None
        partial = {**pipe.partial_trace(error), "usage": pipe.usage_report(), "error": error}
        return _drop_cached_tokens(partial)

    def _fail(self, job_id: str, pipe: Pipeline, error: str, *, interrupted: bool = False) -> None:
        try:
            partial = self._partial(pipe, error)
            self.store.finish(job_id, None, error, partial=partial, interrupted=interrupted)
        except Exception:  # e.g. disk full: keep the worker alive; restart recovery marks it
            log.exception("job %s: could not record its final status", job_id)

    async def _run(self, job_id: str, kind: str, prompt: str) -> None:
        pipe = self._pipeline(job_id)
        try:
            async with self._running:
                self.store.start(job_id)  # queued -> running only once a worker slot is free
                coro = pipe.solve(prompt) if kind == "solve" else pipe.baseline(prompt)
                result = await asyncio.wait_for(coro, timeout=self.s.job_timeout_s)
            if (result.get("outcome") or {}).get("team") == "unavailable":
                # the team stopped with nothing verified: a failed job, never an answer
                error = f"no verified answer: {result['stopped']['reason']}"[:500]
                partial = _drop_cached_tokens({**result, "error": error})
                self.store.finish(job_id, None, error, partial=partial)
                return
            self.store.finish(job_id, _drop_cached_tokens({"job_id": job_id, **result}))
        except asyncio.CancelledError:  # server shutdown, while queued or running
            self._fail(job_id, pipe, INTERRUPTED, interrupted=True)
            raise
        except TimeoutError:
            self._fail(job_id, pipe, f"timeout after {self.s.job_timeout_s:g}s")
        except (ProviderError, BudgetExceeded, InputError) as e:
            self._fail(job_id, pipe, str(e)[:500])
        except Exception as e:  # never leak internals (or secrets) through error text
            log.exception("job %s crashed", job_id)
            self._fail(job_id, pipe, f"internal error ({type(e).__name__})")

    async def start(self, kind: str, prompt: str) -> dict[str, Any]:
        if not isinstance(prompt, str) or not prompt.strip():
            return {"error": "prompt must be a non-empty string"}
        try:
            prompt.encode("utf-8")  # lone surrogates decode from JSON but crash sqlite3
        except UnicodeEncodeError:
            return {"error": "prompt must be valid UTF-8 text"}
        if len(prompt) > self.s.max_prompt_chars:
            return {"error": f"prompt exceeds {self.s.max_prompt_chars} characters"}
        if len(self._tasks) >= 4 * max(1, self.s.concurrency):
            return {"error": "server busy: too many queued jobs, retry later"}
        try:
            job_id = self.store.create(kind, prompt, max_per_day=self.s.max_jobs_per_day)
        except DailyLimitReached as e:
            return {"error": str(e)}
        task = asyncio.create_task(self._run(job_id, kind, prompt))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        if self.s.solve_wait_s > 0:
            await asyncio.wait({task}, timeout=self.s.solve_wait_s)
        return self.envelope(job_id)

    def envelope(self, job_id: str) -> dict[str, Any]:
        job = self.store.get(job_id)
        if job is None:
            return {"error": UNKNOWN_JOB}
        out = {
            "job_id": job_id,
            "kind": job["kind"],
            "status": job["status"],
            "done": job["done"],
        }
        if job["status"] == "completed":
            view = bounded(job, self.s.max_trace_bytes)
            out["result"] = view["result"]
            team = ((view["result"] or {}).get("outcome") or {}).get("team")
            if team:  # "partial": stopped early, only verified claims were written
                out["outcome"] = team
            if "truncated" in view:
                out["truncated"] = view["truncated"]
        elif job["done"]:
            out["error"] = job["error"]
            out["note"] = "trace(job_id) returns partial_result when anything was recorded."
        else:
            out["poll"] = POLL
        return out

    def trace(self, job_id: str, section_name: str | None = None, page: int = 1) -> dict[str, Any]:
        if not isinstance(job_id, str) or not 10 <= len(job_id) <= 64:
            return {"error": UNKNOWN_JOB}
        section_name = section_name or None
        if section_name is None:
            page = 1  # page only applies to a section; otherwise page=2..N would all miss the cache
        key = (job_id, section_name, page)
        if (hit := self._views.get(key)) is not None:
            self._views.move_to_end(key)
            return hit
        job = self.store.get(job_id)
        if job is None:
            return {"error": UNKNOWN_JOB}
        if section_name:
            out = section(job, section_name, page, self.s.max_trace_bytes)
        else:
            out = bounded(job, self.s.max_trace_bytes)
        # bad section/page replies must not evict real views (a job's own "error" field is fine)
        if job["done"] and not (section_name and "error" in out):
            self._views[key] = out
            if len(self._views) > 64:
                self._views.popitem(last=False)
        return out


def build_server(service: JobService) -> MCPServer:
    mcp = MCPServer("seed-chain")
    prompt_type = Annotated[
        str,
        Field(
            description="The complete task or question in plain text "
            f"(at most {service.s.max_prompt_chars} characters)"
        ),
    ]
    job_id_type = Annotated[str, Field(description="The job_id returned by solve or baseline.")]
    section_type = Annotated[
        str | None,
        Field(
            description="Optional. One section to fetch in full, e.g. claim_trail or "
            "usage.call_log, as named in truncated.omitted_sections. Omit for the whole trace."
        ),
    ]
    page_type = Annotated[
        int, Field(ge=1, description="Optional page of that section (default 1); see next_page.")
    ]

    @mcp.tool(description=SOLVE_DESCRIPTION)
    async def solve(prompt: prompt_type) -> dict[str, Any]:
        return await service.start("solve", prompt)

    @mcp.tool(description=BASELINE_DESCRIPTION)
    async def baseline(prompt: prompt_type) -> dict[str, Any]:
        return await service.start("baseline", prompt)

    @mcp.tool(description=TRACE_DESCRIPTION)
    async def trace(
        job_id: job_id_type, section: section_type = None, page: page_type = 1
    ) -> dict[str, Any]:
        return service.trace(job_id, section, page)

    return mcp


class _NoGetStream:
    """With JSON responses the optional GET /mcp event stream is never needed; answering it with
    405 (allowed by the MCP spec) stops idle, pinged streams from piling up connections."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope["method"] == "GET"
            and scope["path"] in ("/mcp", "/mcp/")
        ):
            response = PlainTextResponse("Method Not Allowed", 405, headers={"Allow": "POST"})
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def create_http_app(service: JobService, host: str) -> Starlette:
    server = build_server(service)

    @server.custom_route("/healthz", methods=["GET"])
    async def healthz(request: Request) -> Response:  # for platform health checks; no MCP needed
        return PlainTextResponse("ok")

    # The SDK enables DNS-rebinding protection only for localhost hosts; on 0.0.0.0 it stays off.
    # Stateless + JSON: no session to expire, be lost on restart or exhaust max_sessions, and no
    # SSE buffering at proxies. The tools keep no per-session state (jobs live in the store).
    app = server.streamable_http_app(
        host=host,
        stateless_http=True,
        json_response=True,
        max_request_body_size=service.s.max_request_bytes,
    )
    app.add_middleware(_NoGetStream)
    return app


def main() -> None:
    env = os.environ
    parser = argparse.ArgumentParser(description="Seed Chain MCP server")
    parser.add_argument(
        "--transport", choices=TRANSPORTS, default=env.get("SEED_TRANSPORT") or "stdio"
    )
    parser.add_argument("--host", default=env.get("SEED_HOST") or "127.0.0.1")
    parser.add_argument("--port", type=int, help="default: $PORT or 8000")
    args = parser.parse_args()
    if args.transport not in TRANSPORTS:  # argparse does not check defaults against choices
        parser.error(f"SEED_TRANSPORT must be one of {', '.join(TRANSPORTS)}")
    if args.port is None:
        raw = env.get("PORT") or "8000"
        try:
            args.port = int(raw)
        except ValueError:
            parser.error(f"PORT must be an integer from 1 to 65535, got {raw!r}")
    if not 0 < args.port < 65536:
        parser.error(f"port must be an integer from 1 to 65535, got {args.port}")
    try:
        settings = load_settings()
    except ValueError as e:  # a bad SEED_* value, e.g. SEED_MAX_CALLS_PER_JOB above 120
        parser.error(str(e).splitlines()[0])
    logging.basicConfig(
        level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)  # request lines are noise
    try:
        service = JobService(settings)
    except (sqlite3.OperationalError, OSError) as e:
        log.error(
            "cannot open SEED_DB_PATH=%s (%s): mount a writable volume there "
            "(the container runs as UID 10001)",
            settings.db_path,
            e,
        )
        raise SystemExit(1) from None
    except ValueError as e:  # e.g. SEED_SEARCH=tavily without SEED_TAVILY_API_KEY
        log.error("invalid configuration: %s", e)
        raise SystemExit(1) from None
    if args.transport == "stdio":
        build_server(service).run()
        return
    app = create_http_app(service, args.host)
    config = uvicorn.Config(
        app,
        host=args.host,
        port=args.port,
        log_level=settings.log_level.lower(),
        timeout_graceful_shutdown=2,  # platforms SIGKILL ~5-10 s after SIGTERM
        limit_concurrency=64,  # caps open connections (each may buffer a request body); 503 above
    )
    uvicorn.Server(config).run()


if __name__ == "__main__":
    main()
