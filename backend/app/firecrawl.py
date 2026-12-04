"""Firecrawl v2 REST: news search with page content, for building agent memory."""
from __future__ import annotations

import logging
from typing import Any

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

API = "https://api.firecrawl.dev/v2"


class FirecrawlError(Exception):
    pass


def _headers() -> dict[str, str]:
    key = get_settings().firecrawl_api_key
    if not key:
        raise FirecrawlError("FIRECRAWL_API_KEY is not configured.")
    return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}


def _clip(text: Any, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


async def search_news(query: str, *, limit: int = 5, tbs: str = "qdr:w", scrape: bool = True) -> list[dict[str, Any]]:
    """Recent news (and web fallback) for ``query``; each hit carries a markdown excerpt."""
    body: dict[str, Any] = {
        "query": query[:200],
        "limit": max(1, min(limit, 10)),
        "sources": ["news", "web"],
        "tbs": tbs,
        "ignoreInvalidURLs": True,
    }
    if scrape:
        body["scrapeOptions"] = {"formats": ["markdown"], "onlyMainContent": True}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=10.0)) as client:
            resp = await client.post(f"{API}/search", headers=_headers(), json=body)
    except httpx.HTTPError as exc:
        raise FirecrawlError(f"Firecrawl search failed: {exc}") from exc
    if resp.status_code >= 400:
        raise FirecrawlError(f"Firecrawl search HTTP {resp.status_code}: {resp.text[:200]}")
    payload = resp.json() if resp.content else {}
    data = payload.get("data") if isinstance(payload, dict) else None
    hits: list[dict[str, Any]] = []
    if isinstance(data, dict):
        for bucket in ("news", "web"):
            for row in data.get(bucket) or []:
                if isinstance(row, dict):
                    hits.append({**row, "_bucket": bucket})
    elif isinstance(data, list):
        hits = [r for r in data if isinstance(r, dict)]
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in hits:
        url = str(row.get("url") or row.get("link") or (row.get("metadata") or {}).get("sourceURL") or "").strip()
        if not url or url in seen:
            continue
        seen.add(url)
        meta = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        out.append(
            {
                "url": url,
                "title": _clip(row.get("title") or meta.get("title") or url, 200),
                "snippet": _clip(row.get("snippet") or row.get("description") or meta.get("description") or "", 400),
                "date": row.get("date") or meta.get("publishedTime") or meta.get("article:published_time"),
                "source": row.get("source") or meta.get("ogSiteName") or "",
                "markdown": _clip(row.get("markdown") or "", 2500),
                "kind": row.get("_bucket") or "web",
            }
        )
        if len(out) >= limit:
            break
    return out
