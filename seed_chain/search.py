"""Optional external search. Results are untrusted data and are always wrapped before use."""

from __future__ import annotations

from typing import Protocol

import httpx
from pydantic import BaseModel


class SearchResult(BaseModel):
    title: str
    snippet: str
    url: str = ""


class SearchTool(Protocol):
    available: bool

    async def search(self, query: str, limit: int = 5) -> list[SearchResult]: ...


class NullSearch:
    available = False

    async def search(self, query: str, limit: int = 5) -> list[SearchResult]:
        return []


class SearxngSearch:
    """Self-hosted SearXNG (free) JSON API: GET {url}/search?q=...&format=json."""

    available = True

    def __init__(self, url: str, timeout_s: float = 15.0) -> None:
        self.url = url.rstrip("/")
        self.timeout_s = timeout_s

    async def search(self, query: str, limit: int = 5) -> list[SearchResult]:
        async with httpx.AsyncClient(timeout=self.timeout_s) as client:
            r = await client.get(f"{self.url}/search", params={"q": query[:300], "format": "json"})
            r.raise_for_status()
            items = r.json().get("results", [])[:limit]
        return [
            SearchResult(
                title=_text(i.get("title"))[:200],
                snippet=_text(i.get("content"))[:800],
                url=_text(i.get("url"))[:500],
            )
            for i in items
        ]


def _text(value: object) -> str:
    """Untrusted field as valid UTF-8 text (lone surrogates replaced)."""
    return str(value or "").encode("utf-8", "replace").decode("utf-8")


def make_search(kind: str, url: str) -> SearchTool:
    if kind == "searxng" and url:
        return SearxngSearch(url)
    return NullSearch()


def format_results(results: list[SearchResult], ids: list[str] | None = None) -> str:
    """One line per result; with `ids`, each line starts with its source id ([S1]) to cite."""
    if not results:
        return "(no tool results)"
    tags = [f"[{i}] " for i in ids] if ids else [""] * len(results)
    return "\n".join(
        f"- {t}{r.title}: {r.snippet} ({r.url or 'no URL returned'})"
        for t, r in zip(tags, results, strict=True)
    )
