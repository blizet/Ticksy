"""Background loop that enforces each position's plan: entry fills, TP, SL, time limit, resolution."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from app.config import get_settings
from app.db import db, in_
from app.polymarket import clob, gamma
from app.trading import execution
from app.trading.quotes import floor2

logger = logging.getLogger(__name__)


def _dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def decide(position: dict[str, Any], book: clob.Book, now: datetime) -> str | None:
    """Pure exit rule for an open position: which exit fires now, if any."""
    bid = book.best_bid
    if bid is not None and bid >= float(position["target_price"]) - 1e-9 and not position.get("tp_order_id"):
        return "take_profit"
    if bid is not None and bid <= float(position["stop_loss"]) + 1e-9:
        return "stop_loss"
    expires = _dt(position.get("expires_at"))
    if expires and now >= expires:
        return "time_limit"
    return None


class Watcher:
    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._ticks = 0
        self.last_tick_at: datetime | None = None
        self.last_error: str | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="position-watcher")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None

    async def _run(self) -> None:
        interval = get_settings().watcher_interval_s
        while True:
            try:
                await self.tick()
                self.last_error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)[:200]
                logger.exception("watcher tick failed")
            await asyncio.sleep(interval)

    async def tick(self) -> None:
        self._ticks += 1
        self.last_tick_at = datetime.now(timezone.utc)
        rows = await db().select("positions", [("status", in_(["pending", "open", "closing"])), ("limit", "500")])
        if not rows:
            return
        books = await clob.books([r["token_id"] for r in rows])
        check_resolution = self._ticks % 6 == 1
        markets: dict[str, dict[str, Any]] = {}
        if check_resolution:
            try:
                markets = await gamma.markets_by_conditions([r["condition_id"] for r in rows])
            except Exception:  # noqa: BLE001
                markets = {}
        now = datetime.now(timezone.utc)
        for position in rows:
            try:
                await self._handle(position, books.get(position["token_id"]) or clob.Book(position["token_id"]), markets, now)
            except Exception:  # noqa: BLE001
                logger.exception("watcher failed on position %s", position["id"])

    async def _handle(self, p: dict[str, Any], book: clob.Book, markets: dict[str, dict[str, Any]], now: datetime) -> None:
        market = markets.get(p["condition_id"])
        if market and market.get("closed"):
            await self._resolve(p, market)
            return
        if p["status"] == "pending":
            await self._pending(p, book, now)
            return
        if p["status"] == "closing":
            await execution.close_position(p, p.get("exit_reason") or "stop_loss", book=book)
            return
        if book.best_bid is not None:
            await db().update("positions", {"last_price": book.best_bid}, [("id", f"eq.{p['id']}")])
        if p["trading_mode"] == "live" and p.get("tp_order_id"):
            if await self._tp_filled(p):
                return
        reason = decide(p, book, now)
        if reason == "take_profit" and p["trading_mode"] == "paper":
            await execution.finalize(p, exit_price=float(p["target_price"]), reason="take_profit")
        elif reason:
            await db().update("positions", {"exit_reason": reason}, [("id", f"eq.{p['id']}")])
            await execution.close_position({**p, "exit_reason": reason}, reason, book=book)

    async def _pending(self, p: dict[str, Any], book: clob.Book, now: datetime) -> None:
        created = _dt(p.get("created_at")) or now
        stale = (now - created).total_seconds() > int(p["time_limit_hours"]) * 3600
        if p["trading_mode"] == "paper":
            limit = float(p.get("entry_price") or 0)
            if book.best_ask is not None and book.best_ask <= limit + 1e-9:
                await execution.mark_open(p, shares=floor2(float(p["stake_usd"]) / limit), avg_price=limit)
            elif stale:
                await db().update("positions", {"status": "cancelled", "exit_reason": "time_limit"}, [("id", f"eq.{p['id']}")])
            return
        if not p.get("entry_order_id"):
            return
        from app.trading.runtime import runtime

        wallet = await execution._ready_wallet(p["user_id"])
        state = await runtime.run(wallet, lambda c: c.order(p["entry_order_id"]))
        matched = state["size_matched"]
        if matched > 0 and (matched >= state["original_size"] - 1e-6 or state["status"] in {"matched", "filled"}):
            await execution.mark_open(p, shares=floor2(matched), avg_price=state["price"] or float(p["entry_price"]))
        elif stale:
            try:
                await runtime.run(wallet, lambda c: c.cancel(p["entry_order_id"]))
            except Exception:  # noqa: BLE001
                pass
            if matched > 0:
                await execution.mark_open(p, shares=floor2(matched), avg_price=state["price"] or float(p["entry_price"]))
            else:
                await db().update("positions", {"status": "cancelled", "exit_reason": "time_limit"}, [("id", f"eq.{p['id']}")])

    async def _tp_filled(self, p: dict[str, Any]) -> bool:
        from app.trading.runtime import runtime

        wallet = await execution._ready_wallet(p["user_id"])
        state = await runtime.run(wallet, lambda c: c.order(p["tp_order_id"]))
        if state["size_matched"] >= float(p["shares"]) - 0.01:
            await execution.finalize(p, exit_price=float(p["target_price"]), reason="take_profit")
            return True
        return False

    async def _resolve(self, p: dict[str, Any], market: dict[str, Any]) -> None:
        outcomes = market.get("outcomes") or []
        prices = market.get("prices") or []
        payout = 0.0
        if p.get("outcome") in outcomes:
            price = prices[outcomes.index(p["outcome"])]
            payout = 1.0 if (price or 0) >= 0.99 else 0.0 if (price or 0) <= 0.01 else float(price or 0)
        if p["status"] == "pending":
            await db().update("positions", {"status": "cancelled", "exit_reason": "resolved"}, [("id", f"eq.{p['id']}")])
            return
        if p["trading_mode"] == "live" and payout > 0:
            from app.trading.runtime import runtime

            try:
                wallet = await execution._ready_wallet(p["user_id"])
                await runtime.run(wallet, lambda c: c.redeem(p["condition_id"]))
            except Exception:  # noqa: BLE001
                logger.exception("redeem failed for %s; leaving for manual redemption", p["id"])
        await execution.finalize(p, exit_price=payout, reason="resolved")


watcher = Watcher()
