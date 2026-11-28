"""Size-bounded trace views (seed_chain/trace_view.py) and trace(job_id, section, page)."""

import asyncio
import copy
import json

import pytest
from conftest import make_settings
from mcp import Client

from seed_chain.mock import MockProvider
from seed_chain.server import JobService, build_server
from seed_chain.store import Store
from seed_chain.trace_view import CORE, bounded, section


def size(v):
    return len(json.dumps(v, separators=(",", ":"), default=str).encode("utf-8"))


def finished(kind="solve", **kw):
    """A JobService and the envelope of one job that completed before start() returned."""

    async def run():
        svc = JobService(make_settings(solve_wait_s=10, **kw), provider=MockProvider(),
                         store=Store(":memory:"))  # fmt: skip
        return svc, await svc.start(kind, "Plan the batches.")

    return asyncio.run(run())


def locate(job, name):
    """The value of a public section name in a job (or view)."""
    body = job["result"] or job["partial_result"]
    if name == "events":
        return job["events"]
    if name.startswith("usage."):
        return body["usage"][name[6:]]
    return body[name]


def collect(svc, job_id, name):
    """Reassemble one section through trace(job_id, section=name, page=...)."""
    items, page = [], 1
    while page:
        p = svc.trace(job_id, name, page)
        assert p["section"] == name and p["page"] == page and p["done"] is True
        if "value" in p:  # not a list: returned whole
            return p["value"]
        assert p["first_item"] == len(items) and len(p["items"]) >= 1
        assert size(p["items"]) <= svc.s.max_trace_bytes or len(p["items"]) == 1
        items += p["items"]
        page = p["next_page"]
    return items


def test_small_job_is_returned_unchanged():
    # Phase B: per-call start times and verifier identity put the standard mock job just over
    # the 40 KB default, so the "fits the limit" property is checked with an explicit limit
    svc, env = finished(max_trace_bytes=60_000)
    job = svc.store.get(env["job_id"])
    assert size(job) < 60_000
    assert bounded(job, 60_000) is job and bounded(job, 0) is job
    assert svc.trace(env["job_id"]) == job and "truncated" not in env


@pytest.mark.parametrize("limit", [5000, 1500])
def test_big_job_is_truncated_and_every_section_reassembles(limit):
    svc, env = finished(max_trace_bytes=limit)
    jid = env["job_id"]
    full = svc.store.get(jid)
    view = svc.trace(jid)
    assert size(full) > limit and size(view) < size(full)
    t = view["truncated"]
    assert str(limit) in t["reason"] and "SEED_MAX_TRACE_BYTES" in t["reason"]
    assert "next_page" in t["how_to_retrieve"] and t["omitted_sections"]
    assert {"usage.call_log", "claim_trail", "events"} <= set(t["omitted_sections"])

    for k in ("job_id", "kind", "status", "done", "created_at", "started_at", "finished_at",
              "error", "partial_result"):  # fmt: skip
        assert view[k] == full[k]
    kept = CORE & set(full["result"])
    assert kept >= {"mode", "status", "final_answer", "final_text", "source_retrieval", "job_id"}
    for k in kept:
        assert view["result"][k] == full["result"][k]

    for name in t["omitted_sections"]:
        stub, value = locate(view, name), locate(full, name)
        assert stub == {
            "omitted": True,
            "bytes": size(value),
            "items": len(value) if isinstance(value, list | dict) else None,
            "retrieve": f"trace(job_id, section='{name}', page=1)",
        }
        assert collect(svc, jid, name) == value  # nothing is lost
    assert svc.store.get(jid) == full


def test_truncated_view_fits_the_limit_when_core_fits():
    svc, env = finished(max_trace_bytes=5000)
    view = svc.trace(env["job_id"])
    core = {k: v for k, v in view["result"].items() if k in CORE}
    assert size(core) < 3000  # the budget is achievable
    assert size(view) <= 5000, size(view)


def test_envelope_of_a_completed_big_job_is_bounded_too():
    svc, env = finished(max_trace_bytes=5000)
    assert env["status"] == "completed" and env["done"] is True
    assert env["truncated"]["omitted_sections"] and env["result"]["claim_trail"]["omitted"]
    assert env["result"]["final_text"] == svc.store.get(env["job_id"])["result"]["final_text"]


def test_non_list_section_paging_and_errors():
    svc, env = finished(max_trace_bytes=1500)
    jid = env["job_id"]
    full = svc.store.get(jid)
    plan = svc.trace(jid, "plan")
    assert (plan["value"], plan["pages"], plan["next_page"]) == (full["result"]["plan"], 1, None)

    unknown = svc.trace(jid, "secrets")
    assert unknown["error"] == "unknown section 'secrets' for this job"
    assert "claim_trail" in unknown["available_sections"]
    assert {"usage.call_log", "usage.per_agent", "events"} <= set(unknown["available_sections"])
    assert not set(unknown["available_sections"]) & (CORE - {"usage"})
    assert unknown["available_sections"] == sorted(unknown["available_sections"])

    pages = svc.trace(jid, "claim_trail")["pages"]
    assert pages > 1
    for bad in (0, pages + 1):
        out = svc.trace(jid, "claim_trail", bad)
        assert out["error"] == f"page must be between 1 and {pages}" and "items" not in out
    assert svc.trace("no-such-job-id-123", "claim_trail")["error"].startswith("unknown job_id")


def test_oversize_items_get_a_page_each():
    svc, env = finished()
    job = svc.store.get(env["job_id"])
    trail = job["result"]["claim_trail"]
    first = section(job, "claim_trail", 1, 10)
    assert first["pages"] == first["items_total"] == len(trail) and first["items"] == trail[:1]
    assert section(job, "claim_trail", 1, 0)["items"] == trail  # 0 = unlimited: one page


def test_failed_job_partial_result_is_bounded():
    s = Store(":memory:")
    jid = s.create("solve", "p")
    trail = [{"id": f"C{i}", "text": "x" * 200} for i in range(40)]
    partial = {"mode": "solve", "claim_trail": trail, "error": "timeout after 1s",
               "usage": {"calls": 3, "call_log": [{"seq": i} for i in range(200)]}}  # fmt: skip
    s.finish(jid, None, "timeout after 1s", partial=partial)
    job = s.get(jid)
    view = bounded(job, 3000)
    body = view["partial_result"]
    assert body["claim_trail"]["omitted"] and body["claim_trail"]["items"] == 40
    assert body["error"] == "timeout after 1s" and body["mode"] == "solve"
    assert body["usage"]["calls"] == 3 and view["error"] == "timeout after 1s"
    pages, items, page = [], [], 1
    while page:
        p = section(job, "claim_trail", page, 3000)
        items += p["items"]
        page = p["next_page"]
        pages.append(p)
    assert items == trail and len(pages) > 1


def test_views_never_modify_the_stored_job():
    svc, env = finished(max_trace_bytes=1500)
    jid = env["job_id"]
    raw = "SELECT result, partial_result, error, status FROM jobs WHERE id=?"
    before_row = svc.store._db.execute(raw, (jid,)).fetchone()
    job = svc.store.get(jid)
    before = copy.deepcopy(job)
    bounded(job, 1500)
    section(job, "usage.call_log", 1, 1500)
    for name in svc.trace(jid)["truncated"]["omitted_sections"]:
        collect(svc, jid, name)
    assert job == before  # the input dict is not mutated either
    assert svc.store._db.execute(raw, (jid,)).fetchone() == before_row
    assert svc.store.get(jid) == before


def test_trace_tool_schema_and_section_arguments():
    svc, env = finished(max_trace_bytes=1500)

    async def fn():
        async with Client(build_server(svc)) as c:
            tools = {t.name: t for t in (await c.list_tools()).tools}
            paged = await c.call_tool("trace", {"job_id": env["job_id"], "section": "events",
                                                "page": 2})  # fmt: skip
            bad = await c.call_tool("trace", {"job_id": env["job_id"], "page": 0})
            return tools["trace"].input_schema, paged, bad

    schema, paged, bad = asyncio.run(fn())
    assert schema["required"] == ["job_id"]
    props = schema["properties"]
    assert set(props) == {"job_id", "section", "page"}
    assert props["page"]["type"] == "integer" and props["page"]["minimum"] == 1
    assert props["page"]["default"] == 1 and props["section"]["default"] is None
    assert all(props[k]["description"] for k in props)
    assert not paged.is_error and paged.structured_content["page"] == 2
    assert bad.is_error  # page must be >= 1
