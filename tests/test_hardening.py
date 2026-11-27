"""Fixes from the public-endpoint security review: arithmetic range, lone surrogates, the trace
view cache and worker survival when the store cannot be written."""

import asyncio
import json
import logging
import sqlite3
from types import SimpleNamespace

import httpx
import pytest
from conftest import make_settings

from seed_chain import arithmetic
from seed_chain import search as search_mod
from seed_chain.contracts import Claim
from seed_chain.mock import MockProvider, _claim
from seed_chain.pipeline import numeric_check
from seed_chain.provider import LLMRequest, ProviderError
from seed_chain.search import SearxngSearch
from seed_chain.server import JobService
from seed_chain.store import Store

HUGE = "2000**100"  # an int far beyond float range: math.isfinite() itself overflows


# ---------------------------------------------------------------- arithmetic


def test_huge_integer_is_out_of_range_not_an_overflow_crash():
    with pytest.raises(arithmetic.ArithmeticError_, match="value out of range"):
        arithmetic.evaluate(HUGE)
    c = Claim.model_validate(_claim("C1", "T1", "The factor is 7.", "number", "calculation", HUGE))
    assert numeric_check(c) == ("fail", "expression cannot be recomputed: value out of range")


def test_solve_job_with_a_huge_integer_expression_completes():
    def extractor(v):
        return {"claims": [_claim("C1", "T1", "The growth factor is 7.", "number", "calculation",
                                  HUGE)]}  # fmt: skip

    def revise(v):  # the default mock would evaluate the expression itself
        c = v["claim_json"]
        return {"claims": [{**c, "text": "Assumption: " + c["text"], "kind": "assumption",
                            "evidence": {"type": "assumption", "detail": "unrecomputable"}}]}  # fmt: skip

    async def run():
        svc = JobService(make_settings(solve_wait_s=10), store=Store(":memory:"),
                         provider=MockProvider({"claim_extractor": extractor,
                                                "revision_worker": revise}))  # fmt: skip
        env = await svc.start("solve", "How fast does it grow?")
        return svc.trace(env["job_id"])

    job = asyncio.run(run())
    assert job["status"] == "completed", job["error"]
    c1 = next(c for c in job["result"]["claim_trail"] if c["versions"][0]["evidence"]["expression"])
    verify = [e for e in c1["events"] if e["stage"] == "verify"]
    assert verify[0]["numeric"] == "fail" and "out of range" in verify[0]["numeric_detail"]


# ---------------------------------------------------------------- lone surrogates


def test_model_text_with_lone_surrogates_is_made_encodable(provider):
    body = json.dumps({"choices": [{"message": {"content": "a \ud800 b \udfff"}}]})
    assert "\\ud800" in body  # sent as a JSON escape, which json.loads turns into a lone surrogate
    p = provider(lambda r: httpx.Response(200, content=body))
    c = asyncio.run(p.complete(LLMRequest("generalist_answer", "s", "u", 0, 5)))
    assert c.text == "a ? b ?"
    c.text.encode("utf-8")


def test_search_results_with_lone_surrogates_are_made_encodable(monkeypatch):
    payload = json.dumps({"results": [{"title": "T\ud800", "content": "S\udc00",
                                       "url": "https://s.example.test/\ud800"}]})  # fmt: skip
    seen = []

    def handler(request):
        seen.append(request.url)
        return httpx.Response(200, content=payload)

    real = httpx.AsyncClient
    fake = SimpleNamespace(AsyncClient=lambda **kw: real(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(search_mod, "httpx", fake)  # only the search module's client is faked
    out = asyncio.run(SearxngSearch("http://searx.example.test").search("q"))
    assert [(r.title, r.snippet, r.url) for r in out] == [("T?", "S?", "https://s.example.test/?")]
    assert seen[0].params["format"] == "json"
    json.dumps([r.model_dump() for r in out], ensure_ascii=False).encode("utf-8")


# ---------------------------------------------------------------- trace view cache


def test_trace_caches_views_of_done_jobs_only():
    svc = JobService(make_settings(), provider=MockProvider(), store=Store(":memory:"))
    jid = svc.store.create("solve", "p")
    assert svc.trace(jid)["status"] == "queued"
    svc.store.start(jid)
    assert svc.trace(jid)["status"] == "running"  # never a stale cached view
    svc.store.event(jid, "plan", {})
    assert svc.trace(jid)["events"][-1]["stage"] == "plan" and not svc._views
    svc.store.finish(jid, {"answer": "ok"})
    done = svc.trace(jid)
    assert done["status"] == "completed" and svc.trace(jid) is done
    assert svc.trace(jid, "events", 1) is svc.trace(jid, "events", 1)
    assert svc.trace(jid, "events", 1) is not done
    assert svc.trace("no-such-job-000000") == {"error": svc.trace("no-such-job-000001")["error"]}
    assert len(svc._views) == 2  # unknown ids are not cached


def test_trace_cache_ignores_page_without_section_and_skips_errors():
    svc = JobService(make_settings(), provider=MockProvider(), store=Store(":memory:"))
    jid = svc.store.create("solve", "p")
    svc.store.finish(jid, {"answer": "ok"})
    whole = svc.trace(jid)
    assert all(svc.trace(jid, None, p) is whole for p in (2, 3, 999))
    assert "error" in svc.trace(jid, "no_such_section", 1)
    assert "error" in svc.trace(jid, "events", 99)
    assert list(svc._views) == [(jid, None, 1)]


def test_trace_cache_is_a_bounded_lru():
    svc = JobService(make_settings(), provider=MockProvider(), store=Store(":memory:"))
    ids = [svc.store.create("baseline", "p") for _ in range(66)]
    for jid in ids:
        svc.store.finish(jid, {"answer": jid})
    for jid in ids[:64]:
        svc.trace(jid)
    svc.trace(ids[0])  # a hit makes it most recently used
    svc.trace(ids[64])
    svc.trace(ids[65])
    cached = {k[0] for k in svc._views}
    assert len(svc._views) == 64
    assert ids[0] in cached and ids[1] not in cached and ids[2] not in cached
    assert svc.trace(ids[1])["result"] == {"answer": ids[1]}  # evicted views are rebuilt


# ---------------------------------------------------------------- store write failures


class BrokenFinish(Store):
    def finish(self, *args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")


def _down(v):
    raise ProviderError("generalist_answer: provider call failed (HTTP 503)")


@pytest.mark.parametrize("handlers", [{}, {"generalist_answer": _down}], ids=["ok", "failing"])
def test_worker_survives_when_the_final_status_cannot_be_written(tmp_path, caplog, handlers):
    path = str(tmp_path / "jobs.db")

    async def run():
        svc = JobService(make_settings(concurrency=1), provider=MockProvider(handlers),
                         store=BrokenFinish(path))  # fmt: skip
        envs = [await svc.start("baseline", "p") for _ in range(2)]
        tasks = list(svc._tasks)
        return envs, await asyncio.gather(*tasks, return_exceptions=True)

    with caplog.at_level(logging.ERROR, logger="seed_chain"):
        envs, outcomes = asyncio.run(run())
    assert outcomes == [None, None]  # both workers ended normally; the slot was released
    assert sum("could not record its final status" in r.getMessage() for r in caplog.records) == 2
    recovered = Store(path)  # what a restart does with the unrecorded jobs
    for env in envs:
        assert recovered.get(env["job_id"])["status"] == "interrupted"


def test_cancelled_worker_still_reraises_when_the_store_fails(caplog):
    class Hang(MockProvider):
        async def complete(self, req):
            await asyncio.sleep(30)

    async def run():
        svc = JobService(make_settings(), provider=Hang(), store=BrokenFinish(":memory:"))
        env = await svc.start("baseline", "p")
        task = next(iter(svc._tasks))
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return svc.store.get(env["job_id"]), task

    with caplog.at_level(logging.ERROR, logger="seed_chain"):
        job, task = asyncio.run(run())
    assert task.cancelled() and job["status"] == "running"
    assert any("could not record its final status" in r.getMessage() for r in caplog.records)
