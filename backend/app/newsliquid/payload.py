"""NewsLiquid strategy payloads and event identity (ported from Conduence, news-only)."""
from __future__ import annotations

import hashlib
import re
import uuid
from typing import Any

#: Live-verified NewsLiquid news engine source codes (GET /open/news_type).
NEWS_SOURCES: tuple[str, ...] = (
    "6551News", "6551Tradfi", "BWEnews", "Bloomberg", "Reuters", "jin10", "A16Z", "AGGRNEWS",
    "Velo", "BBC", "Binance", "Blockworks", "Business Insider", "Chainwire", "CNBC", "CNN",
    "Coindesk", "Cointelegraph", "Crypto Narratives", "Decrypt", "DlNews", "FT", "Interfax",
    "Medium", "MS NOW", "Politico", "PRNewswire", "Techcrunch", "Techinasia", "Telegram",
    "Telegraph", "The Big Whale", "The Block", "The Verge", "Token Relations", "Treasury",
    "Truth Social", "Twitter", "Twitter Profile", "USTR", "Weibo", "Wired", "Coinbase",
    "GlobeNewswire", "Business Wire", "Crypto in America", "Fox Business", "TASS", "Welt",
    "Handelsblatt", "Ambrey", "ECB", "Adweek", "Puck", "Washington Examiner", "The Sun",
    "Dailywire", "Breitbart", "LBC", "Google", "MMSnews", "mlmonchain", "farsna",
)
_SOURCE_BY_LOWER = {s.lower(): s for s in NEWS_SOURCES}


class PayloadError(ValueError):
    pass


def _split(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    text = str(value or "").strip()
    return [p.strip() for p in re.split(r"[,;\n]+", text) if p.strip()] if text else []


def clean_sources(values: Any) -> list[str]:
    """Only sources NewsLiquid knows, in their canonical spelling, deduped."""
    out: list[str] = []
    for value in _split(values):
        canonical = _SOURCE_BY_LOWER.get(value.lower())
        if canonical and canonical not in out:
            out.append(canonical)
    return out


def _normalize_item(raw: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("type") or "").strip().lower()
    if kind == "keyword":
        keywords = [k[:60] for k in _split(raw.get("keywords"))][:30]
        if not keywords:
            return None
        match_type = str(raw.get("matchType") or "contains").lower()
        return {
            "type": "keyword",
            "operator": str(raw.get("operator") or "hit"),
            "matchType": match_type if match_type in {"contains", "exact"} else "contains",
            "keywords": keywords,
        }
    if kind == "metric":
        metric = str(raw.get("metric") or "").strip()
        if not metric:
            return None
        try:
            value = int(float(raw.get("value", 0)))
        except (TypeError, ValueError):
            value = 0
        if metric == "news_score":
            value = max(0, min(100, value))
        return {"type": "metric", "metric": metric, "operator": str(raw.get("operator") or ">="), "value": value}
    return None


def normalize_groups(raw_groups: Any) -> list[dict[str, Any]]:
    groups: list[dict[str, Any]] = []
    for raw in raw_groups if isinstance(raw_groups, list) else []:
        if not isinstance(raw, dict):
            continue
        items = [i for i in (_normalize_item(x) for x in raw.get("items") or []) if i]
        if not any(i["type"] == "keyword" for i in items):
            continue  # a group with no keywords would match every story
        groups.append(
            {
                "id": str(raw.get("id") or f"g-{uuid.uuid4().hex[:8]}")[:40],
                "logic": "and" if str(raw.get("logic") or "and").lower() != "or" else "or",
                "items": items,
            }
        )
    return groups[:6]


def build_strategy_payload(*, name: str, description: str, form: dict[str, Any]) -> dict[str, Any]:
    """The body for POST /news-platform/v2/strategies (news source type)."""
    name = name.strip()[:80]
    if not name:
        raise PayloadError("Trigger name is required.")
    groups = normalize_groups(form.get("condition_groups"))
    if not groups:
        raise PayloadError("Add at least one condition group with keywords.")
    sources = clean_sources(form.get("news_types"))
    scope: dict[str, Any] = {"logic": "and"}
    if sources:
        scope["items"] = [{"type": "news_type", "mode": "include", "values": sources}]
    try:
        interval = int(form.get("intervalSeconds") or 60)
    except (TypeError, ValueError):
        interval = 60
    return {
        "name": name,
        "nameEn": name,
        "description": description.strip()[:500],
        "sourceType": "news",
        "visibility": "private",
        "enabled": True,
        "scope": scope,
        "intervalSeconds": max(30, interval),
        "conditions": {"logic": "or", "groups": groups},
        "notifyConfig": {"soundId": 0, "cooldownSeconds": 0, "bgColor": "#3b82f6"},
    }


# -- events ----------------------------------------------------------------

def provider_strategy_id(params: dict[str, Any]) -> str:
    strategy = params.get("strategy") if isinstance(params.get("strategy"), dict) else {}
    trigger = params.get("trigger") if isinstance(params.get("trigger"), dict) else {}
    for value in (
        params.get("strategy_id"),
        params.get("strategyId"),
        strategy.get("id"),
        params.get("trigger_id"),
        trigger.get("id"),
    ):
        text = str(value or "").strip()
        if text:
            return text
    return ""


def stable_event_id(params: dict[str, Any]) -> str:
    """Same story + same strategy -> same id, so a redelivered frame is a no-op."""
    pid = provider_strategy_id(params) or "unknown"
    raw_id = str(params.get("id") or params.get("newsId") or "").strip()
    basis = raw_id or f"{pid}:{params.get('createdAt') or params.get('ts') or ''}:{params.get('text') or ''}"
    return f"nl-{pid}-{hashlib.sha256(basis.encode('utf-8')).hexdigest()[:24]}"


def event_fields(params: dict[str, Any]) -> dict[str, Any]:
    """Headline, summary, url and source out of a strategy.triggered frame."""
    text = str(params.get("text") or params.get("title") or "").strip()
    summary = str(params.get("summary") or params.get("aiSummary") or params.get("description") or "").strip()
    ai = params.get("aiRating") if isinstance(params.get("aiRating"), dict) else {}
    if not summary and isinstance(ai, dict):
        summary = str(ai.get("summary") or ai.get("enSummary") or "").strip()
    url = str(params.get("url") or params.get("link") or "").strip()
    source = str(params.get("newsType") or params.get("engineType") or params.get("source") or "").strip()
    headline = text.split("\n", 1)[0][:280] if text else summary[:280]
    return {
        "headline": headline or "News event",
        "summary": (summary or text)[:2000],
        "url": url or None,
        "news_source": source or None,
    }
