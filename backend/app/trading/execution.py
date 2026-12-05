"""Turning a confirmed quote into a position, and closing positions.

paper: fills are simulated against the live order book.
live:  real orders from the user's Privy-signed Deposit Wallet. Entry is a FAK
       market buy capped at the quote's max price, or a GTC limit buy when the
       user set an entry below the ask. Take profit rests as a GTC sell; stop
       loss and the time limit are enforced by the watcher with a FAK sell.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from app.config import get_settings
from app.db import db, eq
from app.polymarket import clob
from app.store import notify, now_iso
from app.trading.quotes import floor2

logger = logging.getLogger(__name__)


class ExecutionError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def _expires(hours: int, start: datetime | None = None) -> str:
    return ((start or datetime.now(timezone.utc)) + timedelta(hours=int(hours))).isoformat()


async def _ready_wallet(user_id: str) -> dict[str, Any]:
    from app.trading.wallets import get_wallet

    wallet = await get_wallet(user_id)
    if not wallet or wallet.get("status") != "ready":
        raise ExecutionError("Your trading wallet is not ready yet. Open Wallet to finish setup.", 409)
    return wallet


async def confirm_quote(user_id: str, quote_id: str) -> dict[str, Any]:
    s = get_settings()
    if s.trading_kill_switch:
        raise ExecutionError("Trading is paused by the operator (kill switch).", 423)
    quote = await db().one("quotes", [("id", eq(quote_id)), ("user_id", eq(user_id))])
    if not quote:
        raise ExecutionError("Quote not found.", 404)
    if quote["status"] != "open":
        raise ExecutionError(f"Quote is {quote['status']}.", 409)
    if datetime.fromisoformat(quote["expires_at"]) < datetime.now(timezone.utc):
        await db().update("quotes", {"status": "expired"}, [("id", eq(quote_id))])
        raise ExecutionError("Quote expired; swipe again for a fresh price.", 410)
    # Claim the quote atomically so a double tap cannot place two orders.
    claimed = await db().update("quotes", {"status": "confirmed"}, [("id", eq(quote_id)), ("status", "eq.open")])
    if not claimed:
        raise ExecutionError("Quote was already used.", 409)
    card = await db().one("cards", [("id", eq(quote["card_id"]))])
    if not card:
        raise ExecutionError("Card not found.", 404)

    mode = quote["trading_mode"]
    position_row = {
        "user_id": user_id,
        "card_id": card["id"],
        "quote_id": quote_id,
        "trading_mode": mode,
        "condition_id": card["condition_id"],
        "token_id": card["token_id"],
        "title": card["title"],
        "outcome": card["outcome"],
        "image": card.get("image"),
        "market_slug": card.get("market_slug"),
        "event_slug": card.get("event_slug"),
        "entry_order_kind": quote["order_kind"],
        "entry_price": quote["entry_price"],
        "stake_usd": quote["stake_usd"],
        "target_price": quote["target_price"],
        "stop_loss": quote["stop_loss"],
        "time_limit_hours": quote["time_limit_hours"],
        "status": "pending",
        "agent_id": card.get("agent_id"),
        # A worker-suggested card keeps the id its entry minted, so the book worker's
        # later exits and adjustments name this position.
        "worker_position_id": card.get("worker_position_id"),
        "entry_thesis": card.get("rationale"),
        "current_thesis": card.get("rationale"),
        "current_conviction": card.get("confidence"),
    }
    position = (await db().insert("positions", position_row))[0]
    try:
        if mode == "paper":
            position = await _paper_entry(position, quote)
        else:
            position = await _live_entry(position, quote, card)
    except ExecutionError as exc:
        await db().update("positions", {"status": "failed", "error": str(exc)[:400]}, [("id", eq(position["id"]))])
        await db().update("quotes", {"status": "failed", "error": str(exc)[:400]}, [("id", eq(quote_id))])
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("entry failed")
        await db().update("positions", {"status": "failed", "error": str(exc)[:400]}, [("id", eq(position["id"]))])
        await db().update("quotes", {"status": "failed", "error": str(exc)[:400]}, [("id", eq(quote_id))])
        raise ExecutionError(f"Order failed: {exc}", 502) from exc
    return position


async def _paper_entry(position: dict[str, Any], quote: dict[str, Any]) -> dict[str, Any]:
    if quote["order_kind"] == "limit":
        return position  # the watcher fills it when the ask reaches the limit
    book = await clob.book(quote["token_id"], fresh=True)
    est = clob.estimate_buy(book, float(quote["stake_usd"]), limit_price=float(quote["max_price"] or 0.99))
    if est is None or not est.complete:
        raise ExecutionError("The book moved and can no longer fill this stake within your price cap.", 409)
    return await mark_open(position, shares=floor2(est.shares), avg_price=est.avg_price)


async def _live_entry(position: dict[str, Any], quote: dict[str, Any], card: dict[str, Any]) -> dict[str, Any]:
    from app.trading.adapter import venue_refusal
    from app.trading.runtime import runtime
    from app.trading.wallets import pusd_balance

    wallet = await _ready_wallet(position["user_id"])
    balance = await pusd_balance(wallet.get("deposit_wallet"))
    if balance is not None and balance + 1e-6 < float(quote["stake_usd"]):
        raise ExecutionError(f"Wallet has ${balance:.2f} pUSD; this trade needs ${float(quote['stake_usd']):.2f}.", 402)
    tick = float(card.get("tick_size") or 0.01)
    try:
        if quote["order_kind"] == "market":
            result = await runtime.run(
                wallet,
                lambda c: c.buy_market(
                    token_id=quote["token_id"],
                    amount_usd=float(quote["stake_usd"]),
                    max_price=float(quote["max_price"]),
                    tick=tick,
                ),
            )
        else:
            result = await runtime.run(
                wallet,
                lambda c: c.buy_limit(
                    token_id=quote["token_id"],
                    price=float(quote["entry_price"]),
                    shares=floor2(float(quote["stake_usd"]) / float(quote["entry_price"])),
                    tick=tick,
                ),
            )
    except Exception as exc:  # noqa: BLE001
        reason = venue_refusal(exc)
        raise ExecutionError(f"Polymarket refused the order: {reason}" if reason else f"Order failed: {exc}", 502) from exc
    if not result.ok:
        raise ExecutionError(f"Polymarket rejected the order ({result.error_code}): {result.message}", 409)
    await db().update("positions", {"entry_order_id": result.order_id}, [("id", eq(position["id"]))])
    position["entry_order_id"] = result.order_id
    if result.filled_shares > 0:
        return await mark_open(position, shares=floor2(result.filled_shares), avg_price=result.avg_price or float(quote["entry_price"]))
    return position


async def mark_open(position: dict[str, Any], *, shares: float, avg_price: float) -> dict[str, Any]:
    opened = datetime.now(timezone.utc)
    values: dict[str, Any] = {
        "status": "open",
        "shares": shares,
        "avg_fill_price": round(avg_price, 6),
        "opened_at": opened.isoformat(),
        "expires_at": _expires(position["time_limit_hours"], opened),
        "last_price": round(avg_price, 6),
    }
    if position["trading_mode"] == "live":
        values["tp_order_id"] = await _place_take_profit(position, shares)
    rows = await db().update("positions", values, [("id", eq(position["id"]))])
    updated = rows[0] if rows else {**position, **values}
    await notify(
        position["user_id"],
        "fill",
        f"Entered {position.get('outcome')} · {position.get('title')}"[:200],
        f"{shares:g} shares at {avg_price * 100:.1f}¢ ({position['trading_mode']}). TP {float(position['target_price']) * 100:.0f}¢ · "
        f"SL {float(position['stop_loss']) * 100:.0f}¢ · {position['time_limit_hours']}h limit.",
        {"position_id": position["id"]},
    )
    _book_changed(updated)
    return updated


async def replace_take_profit(position: dict[str, Any]) -> dict[str, Any]:
    """Live only: move the resting take-profit sell to the position's (revised) target."""
    from app.trading.runtime import runtime

    if position.get("trading_mode") != "live" or position.get("status") != "open":
        return position
    if position.get("tp_order_id"):
        try:
            wallet = await _ready_wallet(position["user_id"])
            await runtime.run(wallet, lambda c: c.cancel(position["tp_order_id"]))
        except Exception:  # noqa: BLE001 - a stale TP order is still covered by the watcher
            logger.exception("could not cancel the old take-profit order")
    new_id = await _place_take_profit(position, float(position.get("shares") or 0)) if float(position["target_price"]) < 0.99 else None
    return await _set(position, {"tp_order_id": new_id})


async def _place_take_profit(position: dict[str, Any], shares: float) -> str | None:
    """Resting GTC sell at the target. If the size is under the market minimum the watcher handles TP."""
    from app.trading.runtime import runtime

    card = await db().one("cards", [("id", eq(position["card_id"]))], columns="tick_size,min_size") if position.get("card_id") else None
    tick = float((card or {}).get("tick_size") or 0.01)
    min_size = float((card or {}).get("min_size") or 5)
    if shares < min_size:
        return None
    try:
        wallet = await _ready_wallet(position["user_id"])
        result = await runtime.run(
            wallet,
            lambda c: c.sell_limit(token_id=position["token_id"], price=float(position["target_price"]), shares=shares, tick=tick),
        )
        return result.order_id if result.ok else None
    except Exception:  # noqa: BLE001
        logger.exception("take-profit order failed; the watcher will enforce TP")
        return None


async def close_position(position: dict[str, Any], reason: str, *, book: clob.Book | None = None) -> dict[str, Any]:
    """Exit at market (stop loss, time limit or manual)."""
    book = book or await clob.book(position["token_id"], fresh=True)
    shares = float(position.get("shares") or 0)
    if shares <= 0:
        rows = await db().update(
            "positions", {"status": "cancelled", "exit_reason": reason, "closed_at": now_iso()}, [("id", eq(position["id"]))]
        )
        return rows[0] if rows else position
    if position["trading_mode"] == "paper":
        est = clob.estimate_sell(book, shares)
        if est is None:
            return await _set(position, {"status": "closing", "error": "No bids to sell into; retrying."})
        return await finalize(position, exit_price=est.avg_price, reason=reason)

    from app.trading.runtime import runtime

    wallet = await _ready_wallet(position["user_id"])
    card = await db().one("cards", [("id", eq(position["card_id"]))], columns="tick_size") if position.get("card_id") else None
    tick = float((card or {}).get("tick_size") or 0.01)
    if position.get("tp_order_id"):
        try:
            await runtime.run(wallet, lambda c: c.cancel(position["tp_order_id"]))
        except Exception:  # noqa: BLE001
            logger.warning("cancel TP failed for %s", position["id"])
    try:
        result = await runtime.run(wallet, lambda c: c.sell_market(token_id=position["token_id"], shares=shares, tick=tick))
    except Exception as exc:  # noqa: BLE001
        return await _set(position, {"status": "closing", "error": f"Exit failed, retrying: {exc}"[:300]})
    if not result.ok or result.filled_shares <= 0:
        return await _set(position, {"status": "closing", "error": f"Exit not filled ({result.error_code}); retrying."})
    remaining = floor2(shares - result.filled_shares)
    if remaining >= 0.01:
        return await _set(position, {"status": "closing", "shares": remaining, "exit_order_id": result.order_id})
    return await finalize(position, exit_price=result.avg_price or 0.0, reason=reason, exit_order_id=result.order_id)


def _book_changed(position: dict[str, Any]) -> None:
    """The worker's copy of the book (agent_markets + dispatcher) follows every open and close."""
    from app.fleet import book

    book.changed(position["user_id"])


async def _set(position: dict[str, Any], values: dict[str, Any]) -> dict[str, Any]:
    rows = await db().update("positions", values, [("id", eq(position["id"]))])
    return rows[0] if rows else {**position, **values}


async def finalize(position: dict[str, Any], *, exit_price: float, reason: str, exit_order_id: str | None = None) -> dict[str, Any]:
    shares = float(position.get("shares") or 0)
    pnl = round(shares * exit_price - float(position["stake_usd"]), 2)
    values = {
        "status": "closed",
        "exit_price": round(exit_price, 6),
        "exit_reason": reason,
        "realized_pnl": pnl,
        "closed_at": now_iso(),
        "last_price": round(exit_price, 6),
        "error": None,
    }
    if exit_order_id:
        values["exit_order_id"] = exit_order_id
    updated = await _set(position, values)
    labels = {
        "take_profit": "Take profit hit",
        "stop_loss": "Stop loss hit",
        "time_limit": "Time limit reached",
        "resolved": "Market resolved",
        "manual": "Position closed",
        "agent_exit": "Your agent closed it",
    }
    await notify(
        position["user_id"],
        reason,
        f"{labels.get(reason, 'Closed')} · {position.get('title')}"[:200],
        f"Exited {shares:g} {position.get('outcome')} at {exit_price * 100:.1f}¢ · P&L {'+' if pnl >= 0 else '−'}${abs(pnl):.2f}.",
        {"position_id": position["id"]},
    )
    _book_changed(updated)
    return updated
