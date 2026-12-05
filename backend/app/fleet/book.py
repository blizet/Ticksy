"""Mirror each user's positions into ``agent_markets`` and push the book to the dispatcher.

``positions`` stays the user-facing ledger (quotes, paper/live fills, the CLI).
``agent_markets`` is the worker's view of the same book, in main's conventions:
  side          "yes" | "no"
  entry_price   YES terms (a NO held at 30c is entry_price 0.70)
  exit_plan     [{"type": "take_profit"|"stop_loss", "threshold": <held-side price>}]
The dispatcher hydrates open rows into every wake envelope (book wakes are skipped
for an empty book), and we push the book on every change so the next wake sees it.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

from app.config import get_settings
from app.db import db, eq, in_
from app.fleet import dispatcher
from app.polymarket import gamma
from app.tasks import spawn

logger = logging.getLogger(__name__)

OPEN = ("open", "closing")
_locks: dict[str, asyncio.Lock] = {}


def side_of(position: dict[str, Any], card: dict[str, Any] | None = None) -> str:
    outcome = str(position.get("outcome") or "").strip().lower()
    if outcome in {"yes", "no"}:
        return outcome
    index = (card or {}).get("outcome_index")
    return "no" if index == 1 else "yes"


def yes_price(held_price: float | None, side: str) -> float | None:
    if held_price is None:
        return None
    p = float(held_price)
    return round(1.0 - p, 6) if side == "no" else round(p, 6)


def exit_plan(position: dict[str, Any]) -> list[dict[str, Any]]:
    plan = []
    if position.get("target_price") is not None:
        plan.append({"type": "take_profit", "threshold": round(float(position["target_price"]), 4)})
    if position.get("stop_loss") is not None:
        plan.append({"type": "stop_loss", "threshold": round(float(position["stop_loss"]), 4)})
    return plan


def _ms(iso: Any) -> int | None:
    if not iso:
        return None
    try:
        return int(datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp() * 1000)
    except ValueError:
        return None


def worker_id(position: dict[str, Any]) -> str:
    return str(position.get("worker_position_id") or f"pos-{position['id']}")


def row_for(position: dict[str, Any], agent_id: str, card: dict[str, Any] | None) -> dict[str, Any]:
    side = side_of(position, card)
    held_entry = position.get("avg_fill_price") or position.get("entry_price")
    pid = worker_id(position)
    closed = position["status"] not in OPEN
    thesis = str(position.get("entry_thesis") or (card or {}).get("rationale") or "")
    return {
        "market_id": pid,
        "position_id": pid,
        "slim_position_id": position["id"],
        "agent_id": agent_id,
        "user_id": str(position["user_id"]),
        "condition_id": str(position["condition_id"]).lower(),
        "token_id": position.get("token_id") or "",
        "title": position.get("title") or "",
        "slug": position.get("market_slug") or "",
        "market_url": gamma.market_url((card or {}).get("event_slug") or position.get("event_slug"),
                                       (card or {}).get("market_slug") or position.get("market_slug")),
        "side": side,
        "trading_mode": "paper",
        "polymarket_status": "entered",
        "status": "closed" if closed else "open",
        "stake_usd": float(position["stake_usd"]),
        "shares": float(position.get("shares") or 0),
        "entry_price": yes_price(held_entry, side),
        "opened_at": position.get("opened_at"),
        "entry_at": _ms(position.get("opened_at") or position.get("created_at")),
        "added_at": _ms(position.get("opened_at") or position.get("created_at")) or 0,
        "entry_thesis": thesis,
        "current_thesis": str(position.get("current_thesis") or thesis),
        "current_conviction": position.get("current_conviction"),
        "conviction_updated_at": str(position.get("conviction_updated_at") or ""),
        "conviction_run_id": str(position.get("conviction_run_id") or ""),
        "entry_event_headline": str(((card or {}).get("reasoning") or {}).get("event", {}).get("headline") or ""),
        "entry_confidence": (card or {}).get("confidence"),
        "entry_estimated_probability": (card or {}).get("estimated_probability"),
        "exit_plan": exit_plan(position),
        "tags": list((card or {}).get("tags") or []),
        "last_price": yes_price(position.get("last_price"), side),
        "exit_price": yes_price(position.get("exit_price"), side) if closed else None,
        "exit_reason": str(position.get("exit_reason") or "") if closed else "",
        "exit_at": _ms(position.get("closed_at")) if closed else None,
        "realized_pnl_usd": float(position["realized_pnl"]) if closed and position.get("realized_pnl") is not None else None,
    }


def wire(row: dict[str, Any]) -> dict[str, Any]:
    """A SimulatedPosition dict for /internal/positions (what main's lifecycle pushes)."""
    keys = ("position_id", "user_id", "agent_id", "condition_id", "title", "slug", "market_url", "side", "stake_usd",
            "status", "entry_price", "entry_at", "entry_thesis", "entry_event_headline", "exit_plan", "current_thesis",
            "current_conviction", "conviction_updated_at", "conviction_run_id", "entry_confidence",
            "entry_estimated_probability", "tags", "token_id", "shares")
    out = {k: row.get(k) for k in keys}
    out["last_mark_price"] = row.get("last_price")
    out["platform"] = "Polymarket"
    return out


async def _sync(user_id: str) -> int:
    agent = await db().one("agents", [("user_id", eq(user_id))], columns="id,fleet_status")
    if not agent:
        return 0
    agent_id = str(agent["id"])
    positions = await db().select(
        "positions", [("user_id", eq(user_id)), ("status", in_(["open", "closing", "closed", "cancelled", "failed"])),
                      ("order", "created_at.desc"), ("limit", "200")]
    )
    mirrored = await db().select("agent_markets", [("agent_id", eq(agent_id)), ("status", "eq.open")],
                                 columns="slim_position_id")
    still_open = {str(r["slim_position_id"]) for r in mirrored if r.get("slim_position_id")}
    wanted = [p for p in positions if p["status"] in OPEN or str(p["id"]) in still_open]
    card_ids = [p["card_id"] for p in wanted if p.get("card_id")]
    cards = {c["id"]: c for c in await db().select("cards", [("id", in_(card_ids))])} if card_ids else {}
    rows = [row_for(p, agent_id, cards.get(p.get("card_id"))) for p in wanted]
    if rows:
        await db().insert("agent_markets", rows, upsert=True, on_conflict="market_id")
    book = [wire(r) for r in rows if r["status"] == "open"]
    if get_settings().fleet_mode and agent.get("fleet_status") == "provisioned":
        await dispatcher.push_positions(agent_id, user_id, book)
    return len(book)


async def sync(user_id: str) -> int:
    """Mirror and push now (serialised per user). Returns the open-book size."""
    async with _locks.setdefault(str(user_id), asyncio.Lock()):
        try:
            return await _sync(str(user_id))
        except Exception:  # noqa: BLE001 - the dispatcher also re-hydrates from Supabase every 60 s
            logger.exception("book sync failed for %s", user_id)
            return -1


def changed(user_id: str) -> None:
    """Fire-and-forget hook for trading code: a position opened, closed or was revised."""
    spawn(sync(str(user_id)), name=f"book-sync-{user_id}")
