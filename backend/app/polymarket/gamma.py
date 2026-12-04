"""Polymarket Gamma API: events, markets, search. Public, no auth."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from app import http

GAMMA = "https://gamma-api.polymarket.com"

_events_cache = http.TTLCache(ttl_s=300)
_search_cache = http.TTLCache(ttl_s=120)
_market_cache = http.TTLCache(ttl_s=30)


def _loads(value: Any) -> list:
    if isinstance(value, list):
        return value
    if isinstance(value, str) and value.strip().startswith("["):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except json.JSONDecodeError:
            return []
    return []


def _num(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _date(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def market_url(event_slug: str | None, market_slug: str | None) -> str:
    if event_slug and market_slug and event_slug != market_slug:
        return f"https://polymarket.com/event/{event_slug}/{market_slug}"
    if event_slug or market_slug:
        return f"https://polymarket.com/event/{event_slug or market_slug}"
    return "https://polymarket.com"


def normalize_market(m: dict[str, Any], event: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """Flatten a Gamma market into what the agent and the cards use."""
    cid = str(m.get("conditionId") or "").strip()
    tokens = [str(t) for t in _loads(m.get("clobTokenIds"))]
    outcomes = [str(o) for o in _loads(m.get("outcomes"))]
    prices = [_num(p) for p in _loads(m.get("outcomePrices"))]
    if not cid or len(tokens) < 2 or len(outcomes) != len(tokens):
        return None
    event = event or {}
    events = m.get("events") if isinstance(m.get("events"), list) else []
    if not event and events:
        event = events[0] or {}
    tags = [str(t.get("label") or "") for t in (event.get("tags") or []) if isinstance(t, dict)]
    question = str(m.get("question") or "").strip()
    return {
        "condition_id": cid,
        "market_id": str(m.get("id") or ""),
        "slug": m.get("slug"),
        "event_slug": event.get("slug"),
        "event_title": event.get("title"),
        "question": question,
        "group_title": m.get("groupItemTitle") or None,
        "outcomes": outcomes,
        "token_ids": tokens,
        "prices": prices,
        "best_bid": _num(m.get("bestBid")),
        "best_ask": _num(m.get("bestAsk")),
        "last_trade": _num(m.get("lastTradePrice")),
        "spread": _num(m.get("spread")),
        "change_1h": _num(m.get("oneHourPriceChange")),
        "change_1d": _num(m.get("oneDayPriceChange")),
        "change_1w": _num(m.get("oneWeekPriceChange")),
        "volume_24h": _num(m.get("volume24hr")) or 0.0,
        "liquidity": _num(m.get("liquidityNum") or m.get("liquidity")) or 0.0,
        "end_date": m.get("endDate"),
        "tick_size": _num(m.get("orderPriceMinTickSize")) or 0.01,
        "min_size": _num(m.get("orderMinSize")) or 5.0,
        "neg_risk": bool(m.get("negRisk")),
        "accepting_orders": bool(m.get("acceptingOrders", True)),
        "active": bool(m.get("active", True)),
        "closed": bool(m.get("closed", False)),
        "order_book": bool(m.get("enableOrderBook", True)),
        "image": m.get("image") or m.get("icon") or event.get("image"),
        "tags": [t for t in tags if t],
        "description": str(m.get("description") or "")[:600],
    }


def tradable(market: dict[str, Any], *, min_liquidity: float = 500.0) -> bool:
    if market.get("closed") or not market.get("active") or not market.get("accepting_orders"):
        return False
    if not market.get("order_book"):
        return False
    if (market.get("liquidity") or 0) < min_liquidity:
        return False
    prices = [p for p in market.get("prices") or [] if p is not None]
    if prices and (max(prices) >= 0.985 or min(prices) <= 0.015):
        return False  # effectively resolved
    end = _date(market.get("end_date"))
    if end and end < datetime.now(timezone.utc) and (market.get("volume_24h") or 0) < 100:
        return False
    return True


async def list_events(
    *,
    tag_slug: str | None = None,
    limit: int = 100,
    order: str = "volume24hr",
    ascending: bool = False,
) -> list[dict[str, Any]]:
    """Open events, busiest first. Cached 5 minutes."""
    key = f"events:{tag_slug}:{limit}:{order}:{ascending}"

    async def fetch() -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "closed": "false",
            "active": "true",
            "archived": "false",
            "order": order,
            "ascending": str(ascending).lower(),
            "limit": limit,
        }
        if tag_slug:
            params["tag_slug"] = tag_slug
        data = await http.get_json(f"{GAMMA}/events", params=params)
        return data if isinstance(data, list) else []

    return await _events_cache.get(key, fetch)


async def search_events(query: str, *, limit: int = 8) -> list[dict[str, Any]]:
    query = " ".join(str(query or "").split())[:120]
    if not query:
        return []

    async def fetch() -> list[dict[str, Any]]:
        data = await http.get_json(
            f"{GAMMA}/public-search",
            params={"q": query, "limit_per_type": limit, "events_status": "active", "keep_closed_markets": 0},
        )
        events = data.get("events") if isinstance(data, dict) else None
        return events if isinstance(events, list) else []

    return await _search_cache.get(f"search:{query.lower()}:{limit}", fetch)


async def event_by_slug(slug: str) -> dict[str, Any] | None:
    async def fetch() -> dict[str, Any] | None:
        data = await http.get_json(f"{GAMMA}/events", params={"slug": slug})
        rows = data if isinstance(data, list) else []
        return rows[0] if rows else None

    return await _events_cache.get(f"slug:{slug}", fetch)


def markets_of(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for event in events:
        for raw in event.get("markets") or []:
            market = normalize_market(raw, event)
            if market:
                out.append(market)
    return out


async def market_by_condition(condition_id: str, *, fresh: bool = False) -> dict[str, Any] | None:
    async def fetch() -> dict[str, Any] | None:
        data = await http.get_json(f"{GAMMA}/markets", params={"condition_ids": condition_id})
        rows = data if isinstance(data, list) else []
        return normalize_market(rows[0]) if rows else None

    if fresh:
        value = await fetch()
        _market_cache.put(condition_id, value)
        return value
    return await _market_cache.get(condition_id, fetch)


async def markets_by_conditions(condition_ids: list[str]) -> dict[str, dict[str, Any]]:
    ids = [c for c in dict.fromkeys(condition_ids) if c]
    out: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), 20):
        chunk = ids[start : start + 20]
        params = [("condition_ids", cid) for cid in chunk] + [("limit", str(len(chunk)))]
        data = await http.get_json(f"{GAMMA}/markets", params=params)
        for raw in data if isinstance(data, list) else []:
            market = normalize_market(raw)
            if market:
                out[market["condition_id"]] = market
                _market_cache.put(market["condition_id"], market)
    return out
