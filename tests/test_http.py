"""Real MCP Streamable HTTP: the production app (create_http_app) served by uvicorn on 127.0.0.1,
driven by the official MCP client and raw httpx. Mock providers only; no network beyond localhost."""

import asyncio
import contextlib
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from conftest import make_settings
from mcp import Client

from seed_chain import search as search_mod
from seed_chain.mock import MockProvider
from seed_chain.provider import ProviderError
from seed_chain.search import SearxngSearch
from seed_chain.server import (
    BASELINE_DESCRIPTION,
    INTERRUPTED,
    POLL,
    SOLVE_DESCRIPTION,
    TRACE_DESCRIPTION,
    UNKNOWN_JOB,
    JobService,
    create_http_app,
)
from seed_chain.store import Store

ROOT = Path(__file__).resolve().parents[1]
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "pytest", "version": "0"}}}  # fmt: skip
LIST = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
TOOLS = {"solve", "baseline", "trace"}


class Gated(MockProvider):
    """MockProvider whose calls to `names` (all calls if None) wait until `gate` is set. It polls,
    so the server's event loop never blocks; it also reports prompt-cache hits."""

    def __init__(self, names=None, handlers=None, delay=0.0):
        super().__init__(handlers)
        self.names, self.delay, self.gate = names, delay, threading.Event()

    async def complete(self, req):
        if self.names is None or req.name in self.names:
            await asyncio.sleep(self.delay)
            while not self.gate.is_set():
                await asyncio.sleep(0.01)
        c = await super().complete(req)
        c.cached_tokens = 5
        return c


@contextlib.contextmanager
def serve(host="127.0.0.1", provider=None, db=":memory:", auth_errors_ok=False, search=None,
          **settings):  # fmt: skip
    """Serve create_http_app(...) with uvicorn in a thread on a free 127.0.0.1 port."""
    svc = JobService(make_settings(**settings), provider=provider or MockProvider(),
                     search=search, store=Store(db))  # fmt: skip
    app = create_http_app(svc, host)
    statuses = []

    async def spy(scope, receive, send):  # pass-through; only records response status codes
        async def record(message):
            if message["type"] == "http.response.start":
                statuses.append(message["status"])
            await send(message)

        await app(scope, receive, record)

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(spy, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "server did not start"
        time.sleep(0.01)
    try:
        yield SimpleNamespace(url=f"http://127.0.0.1:{port}/mcp", svc=svc, statuses=statuses)
    finally:
        server.should_exit = True  # uvicorn skips signal handlers off the main thread
        thread.join(15)
        sock.close()
        svc.store._db.close()  # as a process exit would
    assert not thread.is_alive(), "server did not stop"
    if not auth_errors_ok:
        assert not {401, 403} & set(statuses), statuses


def with_client(url, fn):
    async def main():
        async with Client(url) as c:
            return await fn(c)

    return asyncio.run(main())


async def call(c, tool, **args):
    r = await c.call_tool(tool, args)
    assert not r.is_error, r.content
    return r.structured_content


async def wait_for(c, job_id, pred=lambda t: t["done"], timeout=15):
    deadline = time.monotonic() + timeout
    while True:
        t = await call(c, "trace", job_id=job_id)
        if pred(t):
            return t
        assert time.monotonic() < deadline, f"job stuck in {t['status']}"
        await asyncio.sleep(0.02)


def raw():  # plain http to 127.0.0.1 only: skipping certificate loading saves ~0.4 s per client
    return httpx.Client(trust_env=False, timeout=10, verify=False)


def tools_list_ok(http, url):
    r = http.post(url, json=LIST, headers=HEADERS)
    assert r.status_code == 200, r.text
    return {t["name"] for t in r.json()["result"]["tools"]} == TOOLS


def job_count(svc):
    return svc.store._db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]


# ---------------------------------------------------------------- protocol and tools


def test_initialize_and_tools_list_over_http_without_auth():
    with serve() as srv, raw() as http:
        r = http.post(srv.url, json=INIT, headers=HEADERS)  # no Authorization header at all
        assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
        result = r.json()["result"]
        assert result["serverInfo"]["name"] == "seed-chain" and "tools" in result["capabilities"]
        assert tools_list_ok(http, srv.url)

        async def fn(c):
            return {t.name: t for t in (await c.list_tools()).tools}

        tools = with_client(srv.url, fn)
    assert set(tools) == TOOLS
    assert tools["solve"].description == SOLVE_DESCRIPTION
    assert tools["baseline"].description == BASELINE_DESCRIPTION
    assert tools["trace"].description == TRACE_DESCRIPTION
    for name, arg in [("solve", "prompt"), ("baseline", "prompt"), ("trace", "job_id")]:
        schema = tools[name].input_schema
        assert schema["required"] == [arg]
        assert schema["properties"][arg]["type"] == "string"
        assert schema["properties"][arg]["description"]
    assert "plain text" in tools["solve"].input_schema["properties"]["prompt"]["description"]


def test_solve_and_baseline_return_a_job_id_quickly_with_a_slow_model():
    slow = Gated(delay=2.0)  # every model call takes 2 s (then waits for the gate)

    async def fn(c):
        out = []
        for kind in ("solve", "baseline"):
            t0 = time.monotonic()
            env = await call(c, kind, prompt="Plan the batches.")
            out.append((time.monotonic() - t0, env))
        return out

    with serve(provider=slow) as srv:
        results = with_client(srv.url, fn)
    for took, env in results:
        assert took < 1.0, took
        assert isinstance(env["job_id"], str) and len(env["job_id"]) >= 20
        assert env["status"] in ("queued", "running") and env["done"] is False
        assert env["poll"] == POLL


def test_trace_reports_queued_running_and_completed():
    gated = Gated()

    async def fn(c):
        a = await call(c, "baseline", prompt="first")
        running = await wait_for(c, a["job_id"], lambda t: t["status"] == "running")
        b = await call(c, "solve", prompt="Plan the batches.")
        queued = await call(c, "trace", job_id=b["job_id"])
        gated.gate.set()
        return running, queued, await wait_for(c, a["job_id"]), await wait_for(c, b["job_id"])

    with serve(provider=gated, concurrency=1) as srv:
        running, queued, done_a, done_b = with_client(srv.url, fn)
    assert running["started_at"] and not running["done"] and running["finished_at"] is None
    assert [e["stage"] for e in running["events"]] == ["job_queued", "job_started"]
    assert queued["status"] == "queued" and queued["done"] is False
    assert queued["started_at"] is None and [e["stage"] for e in queued["events"]] == ["job_queued"]

    assert done_a["status"] == "completed" and done_a["result"]["answer"]
    assert done_b["status"] == "completed" and done_b["done"] and done_b["error"] is None
    assert done_b["started_at"] >= done_a["finished_at"]  # waited for the only worker slot
    res = done_b["result"]
    assert res["final_text"] and res["claim_trail"] and res["sources"] == []
    assert res["source_retrieval"]["search"] == "disabled"
    assert {e["stage"] for e in done_b["events"]} >= {"job_started", "plan", "write",
                                                      "job_completed"}  # fmt: skip
    for job in (done_a, done_b):
        assert all("cached_tokens" not in r for r in job["result"]["usage"]["call_log"])


def test_job_timeout_excludes_time_spent_queued():
    held = Gated(names={"lead_planner"})  # each solve holds the only slot until it times out

    async def fn(c):
        ahead = [await call(c, "solve", prompt=f"held {i}") for i in range(2)]
        t0 = time.monotonic()
        b = await call(c, "baseline", prompt="queued behind both")  # never gated
        b = await wait_for(c, b["job_id"])
        return [await call(c, "trace", job_id=a["job_id"]) for a in ahead], b, time.monotonic() - t0

    with serve(provider=held, concurrency=1, job_timeout_s=0.4) as srv:
        ahead, b, b_lifetime = with_client(srv.url, fn)
    assert [a["error"] for a in ahead] == ["timeout after 0.4s"] * 2
    assert b["status"] == "completed", b["error"]
    assert b_lifetime > 0.6  # queued ~0.8 s, longer than its timeout, yet it did not time out


def test_failed_job_keeps_completed_stages_in_partial_result():
    stuck = Gated(names={"specialist_worker"})  # never released: the job times out there

    async def fn(c):
        env = await call(c, "solve", prompt="Plan the batches.")
        return await wait_for(c, env["job_id"])

    # Phase A: the work deadline (below the 0.5 s job timeout) stops the team; nothing was
    # verified, so the job fails with the full trace as partial_result and no answer
    with serve(provider=stuck, job_timeout_s=0.5) as srv:
        t = with_client(srv.url, fn)
    assert t["status"] == "failed" and t["done"]
    assert t["error"].startswith("no verified answer: work deadline")
    assert t["result"] is None and t["events"][-1]["stage"] == "job_failed"
    p = t["partial_result"]
    assert p["mode"] == "solve" and p["error"] == t["error"] and p["final_answer"] is None
    assert p["plan"]["tasks"] and p["baseline_answer"] and p["stopped"]["kind"] == "deadline"
    assert p["baseline_answer"] not in p["final_text"]
    stages = p["stages"]
    assert {stages[s]["status"] for s in ("plan", "draft", "extract")} == {"completed"}
    assert stages["specialists"]["status"] == "failed"
    for s in ("verification", "consistency", "revision"):
        assert stages[s] == {"status": "not_executed"}
    for s in ("write", "number_check", "leak_check"):
        assert stages[s]["status"] == "skipped"
    assert p["claim_trail"] and {c["status"] for c in p["claim_trail"]} == {"pending"}
    assert p["usage"]["calls"] > 0 and p["usage"]["call_log"]
    assert all("cached_tokens" not in r for r in p["usage"]["call_log"])


def test_failed_baseline_partial_result_has_the_baseline_shape():
    def down(v):
        raise ProviderError("generalist_answer: provider call failed (HTTP 503)")

    async def fn(c):
        env = await call(c, "baseline", prompt="p")
        return await wait_for(c, env["job_id"])

    with serve(provider=MockProvider({"generalist_answer": down})) as srv:
        t = with_client(srv.url, fn)
    err = "generalist_answer: provider call failed (HTTP 503)"
    assert t["status"] == "failed" and t["error"] == err
    p = t["partial_result"]
    assert set(p) == {"mode", "answer", "stages", "usage", "error"}
    assert (p["mode"], p["answer"], p["error"]) == ("baseline", None, err)
    assert p["stages"] == {"generalist_answer": {"status": "failed", "error": err}}
    assert p["usage"]["calls"] == 1 and p["usage"]["failed_calls"] == 1


def test_unknown_job_id_is_a_clear_error():
    async def fn(c):
        return [await call(c, "trace", job_id=j) for j in ("does-not-exist-12345", "x", "' OR 1=1")]

    with serve() as srv:
        assert with_client(srv.url, fn) == [{"error": UNKNOWN_JOB}] * 3


# ---------------------------------------------------------------- statelessness and restart


def test_jobs_survive_new_sessions_and_a_restart(tmp_path):
    db = str(tmp_path / "jobs.db")
    stuck = Gated(names={"specialist_worker"})

    async def first(c):
        done = await call(c, "baseline", prompt="finish me")
        await wait_for(c, done["job_id"])
        running = await call(c, "solve", prompt="Plan the batches.")
        await wait_for(c, running["job_id"], lambda t: t["status"] == "running")
        queued = await call(c, "baseline", prompt="still queued")
        return done["job_id"], running["job_id"], queued["job_id"]

    with serve(provider=stuck, db=db, concurrency=1) as srv:
        done, running, queued = with_client(srv.url, first)

        async def second(c):  # a brand-new session sees the same jobs
            return await call(c, "trace", job_id=done)

        before = with_client(srv.url, second)
        with raw() as http:  # stateless: no initialize, no session id
            r = http.post(srv.url, headers=HEADERS, json={"jsonrpc": "2.0", "id": 3,
                          "method": "tools/call",
                          "params": {"name": "trace", "arguments": {"job_id": done}}})  # fmt: skip
        assert r.status_code == 200 and r.json()["result"]["structuredContent"] == before
    assert before["status"] == "completed"

    async def after(c):
        return [await call(c, "trace", job_id=j) for j in (done, running, queued)]

    with serve(db=db) as srv:  # restart on the same database file
        d, r, q = with_client(srv.url, after)
    assert d == before
    for t in (r, q):
        assert t["status"] == "interrupted" and t["done"] and t["error"] == INTERRUPTED
        assert t["events"][-1]["stage"] == "job_interrupted"
    p = r["partial_result"]
    assert p["mode"] == "solve" and p["error"] == INTERRUPTED
    assert p["stages"]["plan"]["status"] == "completed"
    assert p["stages"]["specialists"] == {"status": "failed", "error": INTERRUPTED}
    assert all("cached_tokens" not in x for x in p["usage"]["call_log"])
    assert q["partial_result"] is None and q["started_at"] is None  # never started


# ---------------------------------------------------------------- Host / Origin / GET


def test_localhost_app_rejects_foreign_host_and_origin():
    with serve(host="127.0.0.1", auth_errors_ok=True) as srv, raw() as http:
        assert http.post(srv.url, json=INIT, headers=HEADERS).status_code == 200
        r = http.post(srv.url, json=INIT, headers={**HEADERS, "Host": "judge.example.com"})
        assert (r.status_code, r.text) == (421, "Invalid Host header")
        r = http.post(
            srv.url, json=INIT, headers={**HEADERS, "Origin": "https://judge.example.com"}
        )
        assert (r.status_code, r.text) == (403, "Invalid Origin header")
        assert tools_list_ok(http, srv.url)


def test_all_interfaces_app_accepts_any_host_and_origin():
    """The deployed case (SEED_HOST=0.0.0.0 behind a proxy): no 421 and no 403."""
    with serve(host="0.0.0.0") as srv, raw() as http:  # noqa: S104 - app config, no bind
        for extra in ({"Host": "judge.example.com"}, {"Origin": "https://judge.example.com"},
                      {"Host": "judge.example.com", "Origin": "https://judge.example.com"}):  # fmt: skip
            r = http.post(srv.url, json=INIT, headers={**HEADERS, **extra})
            assert r.status_code == 200 and r.json()["result"]["serverInfo"]["name"] == "seed-chain"
            r = http.post(srv.url, json=LIST, headers={**HEADERS, **extra})
            assert {t["name"] for t in r.json()["result"]["tools"]} == TOOLS
        health = http.get(
            srv.url.removesuffix("/mcp") + "/healthz", headers={"Host": "lb.internal"}
        )
        assert (health.status_code, health.text) == (200, "ok")  # platform health checks
        assert not {401, 403, 421} & set(srv.statuses)


def test_get_endpoints_health_check_and_no_event_stream():
    with serve() as srv, raw() as http:
        base = srv.url.removesuffix("/mcp")
        for path in ("/mcp", "/mcp/"):  # answered at once, never an idle event stream
            r = http.get(base + path, headers={"Accept": "text/event-stream"}, timeout=5)
            assert (r.status_code, r.headers["allow"]) == (405, "POST")
        r = http.get(base + "/healthz")
        assert (r.status_code, r.text) == (200, "ok")
        assert http.get(base + "/").status_code == 404
        assert http.post(srv.url, json=INIT, headers=HEADERS).status_code == 200
        assert tools_list_ok(http, srv.url)


# ---------------------------------------------------------------- the real entry point


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def entry_point(tmp_path, **env):
    """`python -m seed_chain.server` configured only by environment, run in an empty cwd (so the
    repo .env is never read); yields the URL reachable through 127.0.0.1."""
    port = free_port()
    child = {k: v for k, v in os.environ.items() if not k.startswith("SEED_") and k != "PORT"}
    child.update(SEED_TRANSPORT="streamable-http", SEED_PROVIDER="mock", PORT=str(port),
                 SEED_DB_PATH=str(tmp_path / "jobs.db"), SEED_LOG_LEVEL="WARNING",
                 PYTHONPATH=str(ROOT), **env)  # fmt: skip
    log = tmp_path / "server.log"
    with open(log, "wb") as out:
        proc = subprocess.Popen([sys.executable, "-m", "seed_chain.server"], cwd=tmp_path,
                                env=child, stdout=out, stderr=subprocess.STDOUT)  # fmt: skip
    try:
        deadline = time.monotonic() + 30
        while True:
            assert proc.poll() is None, log.read_text(errors="replace")
            with contextlib.suppress(OSError), socket.create_connection(("127.0.0.1", port), 0.2):
                break
            assert time.monotonic() < deadline, "entry point did not listen"
            time.sleep(0.05)
        yield f"http://127.0.0.1:{port}/mcp"
    finally:
        proc.terminate()
        proc.wait(15)


def test_entry_point_serves_on_port_from_env(tmp_path):
    async def fn(c):
        names = {t.name for t in (await c.list_tools()).tools}
        env = await call(c, "baseline", prompt="p")
        return names, await wait_for(c, env["job_id"])

    with entry_point(tmp_path) as url:  # PORT from env, no --port; SEED_HOST unset
        names, job = with_client(url, fn)
        with raw() as http:  # default host 127.0.0.1 keeps DNS-rebinding protection on
            r = http.post(url, json=INIT, headers={**HEADERS, "Host": "judge.example.com"})
            assert r.status_code == 421
    assert names == TOOLS and job["status"] == "completed"
    assert (tmp_path / "jobs.db").is_file()


@pytest.mark.skipif(
    not (os.environ.get("CI") or os.environ.get("SEED_TEST_BIND_ALL")),
    reason="binds 0.0.0.0 (a desktop firewall prompt); runs when CI or SEED_TEST_BIND_ALL is set",
)
def test_entry_point_binds_all_interfaces(tmp_path):
    async def fn(c):
        return {t.name for t in (await c.list_tools()).tools}

    with entry_point(tmp_path, SEED_HOST="0.0.0.0") as url:  # noqa: S104
        assert with_client(url, fn) == TOOLS
        with raw() as http:
            r = http.post(url, json=INIT, headers={**HEADERS, "Host": "judge.example.com",
                                                   "Origin": "https://judge.example.com"})  # fmt: skip
            assert r.status_code == 200


# ---------------------------------------------------------------- malformed requests


def _tool(name, arguments, rid=10):
    return {"jsonrpc": "2.0", "id": rid, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}}  # fmt: skip


def _lone_surrogate_call():
    return (b'{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"solve",'
            b'"arguments":{"prompt":"a \\ud800 b"}}}')  # fmt: skip


def test_malformed_requests_get_clear_errors_and_the_server_keeps_serving():
    def chunks():  # no Content-Length: the limit must hold for streamed bodies too
        for _ in range(10):
            yield b"x" * 1000

    with serve(max_request_bytes=4096) as srv, raw() as http:
        url = srv.url
        post = http.post

        r = post(url, content=b"{not json", headers=HEADERS)
        assert r.status_code == 400 and r.json()["error"]["code"] == -32700
        assert tools_list_ok(http, url)

        r = post(url, content=b'{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}',
                 headers={**HEADERS, "Content-Type": "text/plain"})  # fmt: skip
        assert (r.status_code, r.text) == (400, "Invalid Content-Type header")
        assert tools_list_ok(http, url)

        r = post(url, json={"jsonrpc": "2.0", "id": 4, "method": "no/such/method"}, headers=HEADERS)
        assert r.status_code == 200 and r.json()["error"]["code"] == -32601
        assert tools_list_ok(http, url)

        for name, args, words in [
            ("solve", {"prompt": 5}, "valid string"),
            ("baseline", {}, "Field required"),
            ("trace", {"job_id": ["x"]}, "valid string"),
            ("trace", {"job_id": "abcdefghijkl", "page": "two"}, "page"),
        ]:
            r = post(url, json=_tool(name, args), headers=HEADERS)
            res = r.json()["result"]
            assert r.status_code == 200 and res["isError"] is True
            assert words in res["content"][0]["text"]
            assert tools_list_ok(http, url)

        for body in (_lone_surrogate_call(), b'{"jsonrpc":"2.0","id":1,"method":"x","p":"\xff"}'):
            r = post(url, content=body, headers=HEADERS)
            assert r.status_code == 400 and r.json()["error"]["code"] == -32700
            assert tools_list_ok(http, url)

        big = b'{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{"x":"' + b"a" * 5000
        for body in (big + b'"}}', chunks()):
            r = post(url, content=body, headers=HEADERS)
            assert (r.status_code, r.text) == (413, "Request body too large")
            assert tools_list_ok(http, url)

        async def fn(c):
            return {t.name for t in (await c.list_tools()).tools}

        assert with_client(url, fn) == TOOLS
        assert job_count(srv.svc) == 0  # no malformed request created a job


# ---------------------------------------------------------------- limits, bounded traces, text


def test_daily_limit_through_the_tools():
    async def fn(c):
        first = await call(c, "solve", prompt="one")
        for _ in range(5):  # polling never counts against the quota
            await call(c, "trace", job_id=first["job_id"])
        second = await call(c, "baseline", prompt="two")
        third = await call(c, "solve", prompt="three")
        fourth = await call(c, "baseline", prompt="four")
        still = await wait_for(c, first["job_id"])
        return first, second, third, fourth, still

    with serve(max_jobs_per_day=2) as srv:
        first, second, third, fourth, still = with_client(srv.url, fn)
        assert job_count(srv.svc) == 2
    assert "job_id" in first and "job_id" in second
    for out in (third, fourth):
        assert set(out) == {"error"} and out["error"].startswith("Daily job limit reached")
        assert "Try again after" in out["error"] and "T00:00:00+00:00" in out["error"]
    assert still["status"] == "completed"  # trace keeps working after the limit


def test_large_trace_is_bounded_and_pageable_over_http():
    async def fn(c):
        env = await call(c, "solve", prompt="Plan the batches.")
        view = await wait_for(c, env["job_id"])
        log, page = [], 1
        while page:
            p = await call(c, "trace", job_id=env["job_id"], section="usage.call_log", page=page)
            log += p["items"]
            page = p["next_page"]
        return env["job_id"], view, log

    with serve(max_trace_bytes=5000) as srv:
        job_id, view, log = with_client(srv.url, fn)
        full = srv.svc.store.get(job_id)
        with raw() as http:
            r = http.post(srv.url, json=_tool("trace", {"job_id": job_id}), headers=HEADERS)
    assert "usage.call_log" in view["truncated"]["omitted_sections"]
    assert view["result"]["usage"]["call_log"]["omitted"] is True
    assert view["result"]["final_text"] == full["result"]["final_text"]
    assert log == full["result"]["usage"]["call_log"]
    assert r.status_code == 200 and len(r.content) < 4 * 5000 < len(str(full))  # on the wire too


class Mixed(MockProvider):
    """The baseline draft comes from the real OpenAI-compatible adapter; the rest is mocked."""

    def __init__(self, adapter, handlers):
        super().__init__(handlers)
        self.adapter = adapter

    async def complete(self, req):
        if req.name == "generalist_answer":
            return await self.adapter.complete(req)
        return await super().complete(req)


def test_lone_surrogates_from_model_and_search_still_serialise_over_mcp(provider, monkeypatch):
    # JSON escapes for lone surrogates: valid JSON that decodes to unencodable Python strings
    searx_body = (b'{"results": [{"title": "Title \\ud800", "content": "Snippet \\udfff",'
                  b' "url": "https://s.example.test/p"}]}')  # fmt: skip
    model_body = b'{"choices": [{"message": {"content": "Draft \\ud800 answer."}}]}'
    real_client = httpx.AsyncClient
    searx = httpx.MockTransport(lambda r: httpx.Response(200, content=searx_body))
    monkeypatch.setattr(search_mod, "httpx", SimpleNamespace(
        AsyncClient=lambda **kw: real_client(transport=searx)))  # fmt: skip
    adapter = provider(lambda r: httpx.Response(200, content=model_body))

    def planner(v):
        return {"understanding": "u", "constraints": [], "parallelisable": False, "notes": "",
                "tasks": [{"id": "T1", "goal": "Look it up", "inputs": [], "output": "claims",
                           "depends_on": [], "tools": ["search"]}]}  # fmt: skip

    def specialist(v):
        return {"claims": [{"id": v["claim_ids"][0], "task_id": "T1", "text": "It is listed.",
                            "kind": "fact", "evidence": {"type": "source", "detail": "[S1]"}}],
                "gaps": [], "messages": []}  # fmt: skip

    model = Mixed(adapter, {"lead_planner": planner, "specialist_worker": specialist})

    async def fn(c):
        env = await call(c, "solve", prompt="Is it listed?")
        return await wait_for(c, env["job_id"])

    with serve(provider=model, search=SearxngSearch("http://searx.example.test")) as srv:
        t = with_client(srv.url, fn)
    assert t["status"] == "completed", t["error"]
    res = t["result"]
    assert res["baseline_answer"] == "Draft ? answer."
    assert (res["sources"][0]["title"], res["sources"][0]["snippet"]) == ("Title ?", "Snippet ?")
    assert "- [S1] Title ? - https://s.example.test/p" in res["final_text"]
