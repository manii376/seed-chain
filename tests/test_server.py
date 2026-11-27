import asyncio

from conftest import make_settings
from mcp import Client

from seed_chain.mock import MockProvider, _unwrap
from seed_chain.server import JobService, build_server
from seed_chain.store import Store


def run_client(fn, provider=None, **kw):
    async def main():
        svc = JobService(make_settings(**kw), provider=provider, store=Store(":memory:"))
        async with Client(build_server(svc)) as c:
            return await fn(c)

    return asyncio.run(main())


async def call(c, tool, **args):
    return (await c.call_tool(tool, args)).structured_content


async def wait_done(c, job_id):
    for _ in range(300):
        t = await call(c, "trace", job_id=job_id)
        if t.get("done"):
            return t
        await asyncio.sleep(0.02)
    raise AssertionError("job did not finish")


def test_exactly_three_tools():
    async def fn(c):
        return {t.name for t in (await c.list_tools()).tools}

    assert run_client(fn) == {"solve", "baseline", "trace"}


def test_solve_then_trace_completes():
    async def fn(c):
        env = await call(c, "solve", prompt="Plan the batches.")
        return env, await wait_done(c, env["job_id"])

    env, t = run_client(fn, max_trace_bytes=0)  # reads events: no truncation
    assert env["status"] == "queued" and env["done"] is False and "poll" in env
    assert t["status"] == "completed"
    assert t["result"]["final_answer"]["answer"]
    assert {e["stage"] for e in t["events"]} >= {"plan", "extract", "decide", "write"}


def test_baseline_works():
    async def fn(c):
        env = await call(c, "baseline", prompt="hi")
        return await wait_done(c, env["job_id"])

    t = run_client(fn)
    assert t["status"] == "completed" and t["result"]["mode"] == "baseline"
    assert t["result"]["answer"]


def test_unknown_job_and_bad_prompts():
    async def fn(c):
        return (
            await call(c, "trace", job_id="does-not-exist-123"),
            await call(c, "trace", job_id="x"),
            await call(c, "solve", prompt="x" * 51),
            await call(c, "baseline", prompt="   "),
        )

    for out in run_client(fn, max_prompt_chars=50):
        assert "error" in out and "job_id" not in out


class Crash:
    async def complete(self, req):
        raise RuntimeError("db password hunter2 at /secret/path")


class Slow:
    async def complete(self, req):
        await asyncio.sleep(30)


def test_unexpected_exception_is_generic():
    async def fn(c):
        env = await call(c, "solve", prompt="p")
        return await wait_done(c, env["job_id"])

    t = run_client(fn, provider=Crash())
    assert t["status"] == "failed"
    assert t["error"] == "internal error (RuntimeError)"
    assert "hunter2" not in str(t)


def test_job_timeout():
    async def fn(c):
        env = await call(c, "solve", prompt="p")
        return await wait_done(c, env["job_id"])

    t = run_client(fn, provider=Slow(), job_timeout_s=0.2)
    assert t["status"] == "failed" and t["error"].startswith("timeout")


def test_jobs_are_isolated():
    echo = MockProvider({"generalist_answer": lambda v: "Answer about " + _unwrap(v["prompt"])})

    async def fn(c):
        a, b = await asyncio.gather(
            call(c, "solve", prompt="ALPHA question"), call(c, "solve", prompt="BRAVO question")
        )
        return await wait_done(c, a["job_id"]), await wait_done(c, b["job_id"])

    ta, tb = run_client(fn, provider=echo, max_trace_bytes=0)
    assert ta["job_id"] != tb["job_id"]
    for mine, other, t in [("ALPHA", "BRAVO", ta), ("BRAVO", "ALPHA", tb)]:
        assert t["status"] == "completed"
        assert mine in t["result"]["baseline_answer"]
        assert other not in str(t)
