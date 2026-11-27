"""Optional external search. Results are untrusted data and are always wrapped before use."""

from __future__ import annotations

from typing import Any, Protocol

import httpx
from pydantic import BaseModel, Field, SecretStr


class SearchResult(BaseModel):
    title: str
    snippet: str
    url: str = ""
    meta: dict[str, Any] = Field(default_factory=dict)  # provider metadata as returned


class SearchError(RuntimeError):
    """A search backend failed. The message names the cause, never the key or response body."""


class SearchRateLimited(SearchError):
    pass


class SearchTimeout(SearchError):
    pass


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


TAVILY_URL = "https://api.tavily.com/search"
TAVILY_REASONS = {
    400: "bad request",
    401: "authentication failed: check SEED_TAVILY_API_KEY",
    432: "the key's or plan's credit limit is exceeded",
    433: "the pay-as-you-go limit is exceeded",
}


class TavilySearch:
    """Tavily Search API: POST /search with a server-side Bearer key. Basic depth (1 credit per
    request), no LLM answer and no raw page content: only titles, URLs and snippets come back."""

    available = True

    def __init__(self, api_key: SecretStr, timeout_s: float = 15.0, url: str = TAVILY_URL) -> None:
        self._key = api_key
        self.url = url
        self.timeout_s = timeout_s

    async def search(self, query: str, limit: int = 5) -> list[SearchResult]:
        body = {
            "query": query[:400],
            "max_results": max(1, min(limit, 20)),
            "search_depth": "basic",
            "topic": "general",
            "include_answer": False,
            "include_raw_content": False,
            "include_images": False,
        }
        headers = {"Authorization": f"Bearer {self._key.get_secret_value()}"}
        try:
            async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                r = await client.post(self.url, json=body, headers=headers)
        except httpx.TimeoutException:
            raise SearchTimeout(f"tavily: no response within {self.timeout_s:g}s") from None
        except httpx.HTTPError as e:
            raise SearchError(f"tavily: request failed ({type(e).__name__})") from None
        if r.status_code == 429:
            raise SearchRateLimited("tavily: HTTP 429 rate limited")
        if r.status_code != 200:
            reason = TAVILY_REASONS.get(r.status_code, "")
            raise SearchError(f"tavily: HTTP {r.status_code}" + (f": {reason}" if reason else ""))
        try:
            items = r.json()["results"]
            if not isinstance(items, list):
                raise TypeError
        except (ValueError, KeyError, TypeError):
            raise SearchError("tavily: malformed response") from None
        out = []
        for i in items[:limit]:
            if not isinstance(i, dict) or not isinstance(i.get("url"), str) or not i["url"]:
                continue  # never invent a URL or a result
            meta: dict[str, Any] = {"provider": "tavily"}
            score = i.get("score")
            if isinstance(score, int | float) and not isinstance(score, bool):
                meta["score"] = float(score)
            if isinstance(i.get("published_date"), str):
                meta["published_date"] = _text(i["published_date"])[:40]
            out.append(
                SearchResult(
                    title=_text(i.get("title"))[:200],
                    snippet=_text(i.get("content"))[:800],
                    url=_text(i["url"])[:500],
                    meta=meta,
                )
            )
        return out


def make_search(kind: str, url: str, api_key: SecretStr | None = None) -> SearchTool:
    if kind == "tavily":
        if api_key is None or not api_key.get_secret_value():
            raise ValueError("SEED_SEARCH=tavily needs SEED_TAVILY_API_KEY")
        return TavilySearch(api_key)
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
