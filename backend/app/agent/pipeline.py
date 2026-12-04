"""Events in, cards out: NewsLiquid frames, bootstrap stories and simulated events share one path."""
from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

from app.agent import workers
from app.db import db, eq
from app.hedera import publisher
from app.newsliquid.payload import event_fields, provider_strategy_id, stable_event_id
from app.store import notify, now_iso
from app.tasks import spawn

logger = logging.getLogger(__name__)

_llm_slots = asyncio.Semaphore(4)


async def ingest_newsliquid(params: dict[str, Any]) -> None:
    pid = provider_strategy_id(params)
    if not pid:
        return
    trigger = await db().one("triggers", [("provider_strategy_id", eq(pid))])
    if not trigger:
        logger.info("strategy.triggered for unknown strategy %s", pid)
        return
    if not trigger.get("enabled", True):
        return
    agent = await db().one("agents", [("id", eq(trigger["agent_id"]))], columns="id,status")
    if not agent or agent.get("status") == "paused":
        return
    fields = event_fields(params)
    event = {
        "id": stable_event_id(params),
        "user_id": trigger["user_id"],
        "agent_id": trigger["agent_id"],
        "trigger_id": trigger["id"],
        "source": "newsliquid",
        "raw": {k: params.get(k) for k in ("id", "text", "summary", "url", "link", "createdAt", "newsType", "engineType", "strategy")},
        **fields,
    }
    inserted = await db().insert("events", event, upsert=True, on_conflict="id", ignore_duplicates=True)
    if inserted:
        spawn(process_event(event["id"]), name=f"event-{event['id']}")


async def create_event(
    *,
    user_id: str,
    agent_id: str,
    trigger_id: str | None,
    source: str,
    headline: str,
    summary: str = "",
    url: str | None = None,
    news_source: str | None = None,
    raw: dict[str, Any] | None = None,
) -> dict[str, Any]:
    row = {
        "id": f"{source}-{uuid.uuid4().hex[:20]}",
        "user_id": user_id,
        "agent_id": agent_id,
        "trigger_id": trigger_id,
        "source": source,
        "headline": headline[:280],
        "summary": summary[:2000],
        "url": url,
        "news_source": news_source,
        "raw": raw or {},
    }
    return (await db().insert("events", row))[0]


async def process_event(event_id: str) -> list[dict[str, Any]]:
    event = await db().one("events", [("id", eq(event_id))])
    if not event or event.get("status") not in {"received", "failed"}:
        return []
    await db().update("events", {"status": "matching", "error": None}, [("id", eq(event_id))])
    try:
        async with _llm_slots:
            cards = await workers.news_wake(event)
    except Exception as exc:  # noqa: BLE001
        logger.exception("matching failed for %s", event_id)
        await db().update("events", {"status": "failed", "error": str(exc)[:400]}, [("id", eq(event_id))])
        return []
    await db().update(
        "events",
        {"status": "matched" if cards else "no_match", "matched_at": now_iso()},
        [("id", eq(event_id))],
    )
    for card in cards:
        publisher.enqueue(card["id"])
    if cards:
        await notify(
            event["user_id"],
            "event",
            (event.get("headline") or "New event")[:200],
            f"Your agent found {len(cards)} market{'s' if len(cards) != 1 else ''} to act on.",
            {"event_id": event_id},
        )
    return cards
