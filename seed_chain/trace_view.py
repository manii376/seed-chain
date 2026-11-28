"""Size-bounded views of a stored job for MCP clients. Nothing is dropped silently: an oversized
section is replaced by a stub that names it, gives its size and says how to page through it."""

from __future__ import annotations

import json
from typing import Any

BODY_KEYS = ("result", "partial_result")
# Never omitted: what a judge needs first (status, the answer, its sources and errors).
CORE = {
    "mode", "status", "fallback", "outcome", "stopped", "final_answer", "final_text", "answer",
    "error",
    "source_retrieval", "job_id",
}  # fmt: skip


def _size(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), default=str).encode("utf-8"))


def _sections(job: dict[str, Any]) -> dict[str, Any]:
    """Every omittable section by public name: body keys, usage.<key>, and the job's events."""
    out: dict[str, Any] = {"events": job.get("events")}
    for body_key in BODY_KEYS:
        body = job.get(body_key)
        if not isinstance(body, dict):
            continue
        for k, v in body.items():
            if k == "usage" and isinstance(v, dict):
                out.update({f"usage.{u}": uv for u, uv in v.items() if isinstance(uv, list | dict)})
            elif k not in CORE:
                out[k] = v
    return out


def _stub(name: str, value: Any) -> dict[str, Any]:
    items = len(value) if isinstance(value, list | dict) else None
    return {
        "omitted": True,
        "bytes": _size(value),
        "items": items,
        "retrieve": f"trace(job_id, section={name!r}, page=1)",
    }


def bounded(job: dict[str, Any], limit: int) -> dict[str, Any]:
    """The whole job if it fits in `limit` bytes of compact JSON, else the job with its largest
    sections replaced by stubs (largest first) and a top-level `truncated` notice."""
    full = _size(job)
    if limit <= 0 or full <= limit:
        return job
    view = json.loads(json.dumps(job, default=str))  # deep copy; the stored job is never changed
    body = next((view[k] for k in BODY_KEYS if isinstance(view.get(k), dict)), {})
    omitted: list[str] = []

    def notice() -> dict[str, Any]:
        return {
            "reason": f"the full trace is {full} bytes, above this server's {limit}-byte "
            "response limit (SEED_MAX_TRACE_BYTES)",
            "omitted_sections": omitted,
            "how_to_retrieve": "call trace(job_id, section=<name>, page=1) for each omitted "
            "section; follow next_page until it is null. Nothing has been deleted.",
        }

    # Sizes are tracked arithmetically (each section measured once); compact JSON makes the
    # accounting exact. The notice itself counts toward the limit: ',"truncated":' + its body.
    total = full
    sizes = {name: _size(value) for name, value in _sections(job).items()}
    for name, value in sorted(_sections(job).items(), key=lambda kv: -sizes[kv[0]]):
        if total + len(',"truncated":') + _size(notice()) <= limit:
            break
        stub = _stub(name, value)
        if value in (None, [], {}, "") or _size(stub) >= sizes[name]:
            continue  # a stub would not make it smaller
        if name == "events":
            view["events"] = stub
        elif name.startswith("usage."):
            body["usage"][name[6:]] = stub
        else:
            body[name] = stub
        total -= sizes[name] - _size(stub)
        omitted.append(name)
    view["truncated"] = notice()
    return view


def section(job: dict[str, Any], name: str, page: int, limit: int) -> dict[str, Any]:
    """One section of a job; lists are paged so that each page fits in `limit` bytes."""
    sections = _sections(job)
    if name not in sections:
        return {
            "error": f"unknown section {name!r} for this job",
            "available_sections": sorted(sections),
        }
    value = sections[name]
    head = {"job_id": job["job_id"], "status": job["status"], "done": job["done"], "section": name}
    if not isinstance(value, list):
        return {**head, "page": 1, "pages": 1, "next_page": None, "value": value}
    pages: list[list[Any]] = [[]]
    used = 2  # bytes of the page's "[]"; each item is measured once
    for item in value:  # greedy: an item larger than the limit gets a page of its own
        n = _size(item) + 1
        if pages[-1] and limit > 0 and used + n > limit:
            pages.append([])
            used = 2
        pages[-1].append(item)
        used += n
    if not 1 <= page <= len(pages):
        return {**head, "error": f"page must be between 1 and {len(pages)}"}
    first = sum(len(p) for p in pages[: page - 1])
    return {
        **head,
        "page": page,
        "pages": len(pages),
        "next_page": page + 1 if page < len(pages) else None,
        "first_item": first,
        "items_total": len(value),
        "items": pages[page - 1],
    }
