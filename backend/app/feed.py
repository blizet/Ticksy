"""The swipe stack.

For You (LIFO): cards are grouped by the event that produced them. The newest
event's group goes on top, except that a group the user is part-way through
(some cards swiped, or the card on screen) is finished first. Within a group,
the agent's rank order. Remix: the same, built from the agents of people the
user follows (or featured agents when they follow nobody), deduped by market.
"""
from __future__ import annotations

from collections import OrderedDict
from datetime import datetime
from typing import Any

from app.db import db, eq, in_
from app.polymarket import clob, gamma

CARD_COLUMNS = (
    "id,event_id,user_id,agent_id,rank,condition_id,market_slug,event_slug,title,outcome,token_id,outcome_index,image,"
    "end_date,tick_size,min_size,agent_entry,price_at_suggest,target_price,stop_loss,time_limit_hours,stake_usd,"
    "confidence,relevance,quote,rationale,tags,smart_money,hcs_status,hcs_topic_id,hcs_sequence_numbers,"
    "reasoning_sha256,created_at,events(id,headline,summary,url,news_source,source,received_at,triggers(name))"
)


def _received(card: dict[str, Any]) -> float:
    event = card.get("events") or {}
    raw = str(event.get("received_at") or card.get("created_at") or "")
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def order_lifo(
    cards: list[dict[str, Any]],
    swiped: set[str],
    focus_event_id: str | None = None,
) -> list[dict[str, Any]]:
    """Pure LIFO ordering with in-progress groups first. Annotates each card with its group position."""
    groups: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
    for card in cards:
        groups.setdefault(str(card["event_id"]), []).append(card)
    in_progress: set[str] = set()
    remaining: dict[str, list[dict[str, Any]]] = {}
    for event_id, members in groups.items():
        left = [c for c in members if c["id"] not in swiped]
        remaining[event_id] = left
        if left and len(left) < len(members):
            in_progress.add(event_id)
    if focus_event_id and remaining.get(focus_event_id):
        in_progress.add(focus_event_id)
    newest = {eid: max(_received(c) for c in members) for eid, members in groups.items()}
    ordered_ids = sorted(
        (eid for eid in groups if remaining[eid]),
        key=lambda eid: (0 if eid in in_progress else 1, -newest[eid]),
    )
    out: list[dict[str, Any]] = []
    for group_index, event_id in enumerate(ordered_ids):
        members = sorted(groups[event_id], key=lambda c: (c.get("rank") or 0, str(c["id"])))
        total = len(members)
        for card in sorted(remaining[event_id], key=lambda c: (c.get("rank") or 0, str(c["id"]))):
            out.append(
                {
                    **card,
                    "_group": {
                        "index": group_index,
                        "event_id": event_id,
                        "size": total,
                        "position": members.index(card),
                        "in_progress": event_id in in_progress,
                    },
                }
            )
    return out


def dedupe_markets(cards: list[dict[str, Any]], exclude: set[tuple[str, str]]) -> list[dict[str, Any]]:
    seen: set[tuple[str, str]] = set(exclude)
    out = []
    for card in sorted(cards, key=lambda c: c.get("created_at") or "", reverse=True):
        key = (card["condition_id"], card["outcome"])
        if key in seen:
            continue
        seen.add(key)
        out.append(card)
    return out


def serialize(
    card: dict[str, Any],
    *,
    book: clob.Book | None,
    saved: bool,
    suggested_by: dict[str, Any] | None = None,
) -> dict[str, Any]:
    event = card.get("events") or {}
    current = book.best_ask if book and book.best_ask is not None else card.get("price_at_suggest")
    return {
        "id": card["id"],
        "owner_id": card.get("user_id"),
        "event": {
            "id": card["event_id"],
            "headline": event.get("headline"),
            "summary": event.get("summary"),
            "url": event.get("url"),
            "source": event.get("news_source"),
            "kind": event.get("source"),
            "trigger": ((event.get("triggers") or {}).get("name")) or None,
            "received_at": event.get("received_at"),
        },
        "group": card.get("_group"),
        "market": {
            "condition_id": card["condition_id"],
            "title": card["title"],
            "outcome": card["outcome"],
            "token_id": card["token_id"],
            "image": card.get("image"),
            "end_date": card.get("end_date"),
            "tick_size": card.get("tick_size"),
            "min_size": card.get("min_size"),
            "url": gamma.market_url(card.get("event_slug"), card.get("market_slug")),
        },
        "prices": {
            "agent_entry": _f(card.get("agent_entry")),
            "current": _f(current),
            "best_bid": book.best_bid if book else None,
            "target": _f(card.get("target_price")),
            "stop_loss": _f(card.get("stop_loss")),
        },
        "time_limit_hours": card.get("time_limit_hours"),
        "stake_usd": _f(card.get("stake_usd")),
        "confidence": _f(card.get("confidence")),
        "relevance": _f(card.get("relevance")),
        "quote": card.get("quote"),
        "rationale": card.get("rationale"),
        "tags": card.get("tags") or [],
        "smart_money": card.get("smart_money"),
        "hedera": {
            "status": card.get("hcs_status"),
            "topic_id": card.get("hcs_topic_id"),
            "sequence_numbers": card.get("hcs_sequence_numbers") or [],
            "sha256": card.get("reasoning_sha256"),
        },
        "saved": saved,
        "suggested_by": suggested_by,
        "created_at": card.get("created_at"),
    }


def _f(value: Any) -> float | None:
    try:
        return None if value is None else round(float(value), 6)
    except (TypeError, ValueError):
        return None


async def _swiped_ids(user_id: str, card_ids: list[str]) -> set[str]:
    if not card_ids:
        return set()
    rows: list[dict[str, Any]] = []
    for start in range(0, len(card_ids), 150):
        rows += await db().select(
            "swipes", [("user_id", eq(user_id)), ("card_id", in_(card_ids[start : start + 150]))], columns="card_id"
        )
    return {r["card_id"] for r in rows}


async def _saved_ids(user_id: str) -> set[str]:
    rows = await db().select("saved_cards", [("user_id", eq(user_id)), ("limit", "500")], columns="card_id")
    return {r["card_id"] for r in rows}


async def _books_for(cards: list[dict[str, Any]], limit: int = 12) -> dict[str, clob.Book]:
    tokens = [c["token_id"] for c in cards[:limit]]
    try:
        return await clob.books(tokens)
    except Exception:  # noqa: BLE001
        return {}


async def for_you(user_id: str, *, focus_event_id: str | None = None, limit: int = 30) -> dict[str, Any]:
    cards = await db().select(
        "cards", [("user_id", eq(user_id)), ("order", "created_at.desc"), ("limit", "300")], columns=CARD_COLUMNS
    )
    swiped = await _swiped_ids(user_id, [c["id"] for c in cards])
    ordered = order_lifo(cards, swiped, focus_event_id)[:limit]
    books, saved = await _books_for(ordered), await _saved_ids(user_id)
    pending = await db().select(
        "events",
        [("user_id", eq(user_id)), ("status", in_(["received", "matching"])), ("order", "received_at.desc"), ("limit", "3")],
        columns="id,headline,received_at,status",
    )
    return {
        "mode": "for_you",
        "cards": [serialize(c, book=books.get(c["token_id"]), saved=c["id"] in saved) for c in ordered],
        "pending_events": pending,
        "latest_event_id": ordered[0]["event_id"] if ordered else None,
    }


async def remix(user_id: str, *, limit: int = 30) -> dict[str, Any]:
    follows = await db().select("follows", [("follower_id", eq(user_id))], columns="followee_id")
    source_ids = [f["followee_id"] for f in follows]
    featured = not source_ids
    if featured:
        demo = await db().select("profiles", [("is_demo", "eq.true"), ("limit", "12")], columns="user_id")
        source_ids = [d["user_id"] for d in demo if d["user_id"] != user_id]
    if not source_ids:
        return {"mode": "remix", "cards": [], "featured": featured, "following": 0}
    cards = await db().select(
        "cards",
        [("user_id", in_(source_ids)), ("order", "created_at.desc"), ("limit", "300")],
        columns=CARD_COLUMNS,
    )
    profiles = await db().select(
        "profiles", [("user_id", in_(source_ids))], columns="user_id,display_name,handle,avatar_url"
    )
    by_user = {p["user_id"]: p for p in profiles}
    swiped = await _swiped_ids(user_id, [c["id"] for c in cards])
    mine = await db().select(
        "swipes", [("user_id", eq(user_id)), ("order", "created_at.desc"), ("limit", "400")], columns="cards(condition_id,outcome)"
    )
    held = await db().select(
        "positions", [("user_id", eq(user_id)), ("status", in_(["pending", "open", "closing"]))], columns="condition_id,outcome"
    )
    exclude = {((s.get("cards") or {}).get("condition_id"), (s.get("cards") or {}).get("outcome")) for s in mine}
    exclude |= {(p["condition_id"], p["outcome"]) for p in held}
    fresh = [c for c in cards if c["id"] not in swiped]
    ordered = order_lifo(dedupe_markets(fresh, exclude), set())[:limit]
    books, saved = await _books_for(ordered), await _saved_ids(user_id)
    return {
        "mode": "remix",
        "featured": featured,
        "following": len(follows),
        "cards": [
            serialize(
                c,
                book=books.get(c["token_id"]),
                saved=c["id"] in saved,
                suggested_by={
                    "user_id": c["user_id"],
                    "display_name": (by_user.get(c["user_id"]) or {}).get("display_name"),
                    "handle": (by_user.get(c["user_id"]) or {}).get("handle"),
                    "avatar_url": (by_user.get(c["user_id"]) or {}).get("avatar_url"),
                },
            )
            for c in ordered
        ],
    }
