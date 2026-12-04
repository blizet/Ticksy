from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.agent import workers
from app.agent.memory import bump_for_trade
from app.auth import AuthedUser, current_user
from app.config import get_settings
from app.db import db, eq, in_
from app.polymarket import clob
from app.store import get_agent
from app.tasks import spawn
from app.trading import execution
from app.trading.quotes import Overrides, QuoteError, build_quote
from app.trading.wallets import get_wallet, provision_wallet, pusd_balance

router = APIRouter()


class QuoteIn(BaseModel):
    mode: str = Field(default="for_you", pattern="^(for_you|remix)$")
    entry_price: float | None = Field(default=None, gt=0, lt=1)
    target_price: float | None = Field(default=None, gt=0, lt=1)
    stop_loss: float | None = Field(default=None, gt=0, lt=1)
    time_limit_hours: int | None = Field(default=None, ge=1, le=720)
    stake_usd: float | None = Field(default=None, gt=0)


@router.post("/api/cards/{card_id}/quote")
async def quote(card_id: str, body: QuoteIn, user: AuthedUser = Depends(current_user)):
    s = get_settings()
    if s.trading_kill_switch:
        raise HTTPException(423, "Trading is paused by the operator (kill switch).")
    card = await db().one("cards", [("id", eq(card_id))])
    if not card:
        raise HTTPException(404, "Card not found.")
    if s.live_trading:
        wallet = await get_wallet(user.user_id)
        if not wallet or wallet.get("status") != "ready":
            raise HTTPException(409, "Your trading wallet is not ready yet. Open Wallet to finish setup.")
    held = await db().select(
        "positions",
        [("user_id", eq(user.user_id)), ("condition_id", eq(card["condition_id"])), ("outcome", eq(card["outcome"])),
         ("status", in_(["pending", "open", "closing"]))],
        columns="id",
    )
    if held:
        raise HTTPException(409, "You already hold this outcome.")
    agent = await get_agent(user.user_id)
    max_stake = min(float((agent or {}).get("max_stake_usd") or s.max_stake_usd), s.max_stake_usd)
    overrides = Overrides(
        entry_price=body.entry_price,
        target_price=body.target_price,
        stop_loss=body.stop_loss,
        time_limit_hours=body.time_limit_hours,
        stake_usd=body.stake_usd,
    )
    if body.mode == "remix":
        # Remix: enter at the current price with your own stake; keep the agent's exits.
        overrides.stake_usd = overrides.stake_usd or float((agent or {}).get("stake_usd") or s.default_stake_usd)
    book = await clob.book(card["token_id"], fresh=True)
    try:
        draft = build_quote(card=card, book=book, overrides=overrides, max_stake_usd=max_stake)
    except QuoteError as exc:
        return JSONResponse(status_code=422, content={"detail": exc.message, "code": exc.code, "field": exc.field})
    row = {
        "user_id": user.user_id,
        "card_id": card_id,
        "mode": body.mode,
        "trading_mode": s.trading_mode,
        "token_id": card["token_id"],
        "order_kind": draft.order_kind,
        "entry_price": draft.entry_price,
        "best_ask": draft.best_ask,
        "est_avg_price": draft.est_avg_price,
        "est_shares": draft.est_shares,
        "max_price": draft.max_price,
        "stake_usd": draft.stake_usd,
        "target_price": draft.target_price,
        "stop_loss": draft.stop_loss,
        "time_limit_hours": draft.time_limit_hours,
        "customized": draft.customized,
        "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=s.quote_ttl_s)).isoformat(),
    }
    saved = (await db().insert("quotes", row))[0]
    return {
        **draft.to_dict(),
        "id": saved["id"],
        "expires_at": saved["expires_at"],
        "ttl_s": s.quote_ttl_s,
        "trading_mode": s.trading_mode,
        "card_id": card_id,
        "title": card["title"],
        "outcome": card["outcome"],
    }


@router.post("/api/quotes/{quote_id}/confirm")
async def confirm(quote_id: str, user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    try:
        position = await execution.confirm_quote(user.user_id, quote_id)
    except execution.ExecutionError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    quote_row = await db().one("quotes", [("id", eq(quote_id))], columns="card_id,mode")
    card = await db().one("cards", [("id", eq(quote_row["card_id"]))]) if quote_row else None
    if card:
        await db().insert(
            "swipes",
            {
                "user_id": user.user_id,
                "card_id": card["id"],
                "direction": "right",
                "mode": quote_row.get("mode") or "for_you",
                "position_id": position["id"],
            },
            upsert=True,
            on_conflict="user_id,card_id",
        )
        # Right swipe: instant tag bump, then wake the research worker to refine memory.
        spawn(bump_for_trade(user.user_id, card), name="swipe-memory")
        workers.right_swipe(user.user_id, card["id"], position["id"])
    return {"position": position}


@router.post("/api/quotes/{quote_id}/cancel")
async def cancel(quote_id: str, user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    await db().update(
        "quotes", {"status": "cancelled"}, [("id", eq(quote_id)), ("user_id", eq(user.user_id)), ("status", "eq.open")]
    )
    return {"ok": True}


@router.get("/api/positions")
async def positions(
    status: str = Query(default="all", pattern="^(all|open|closed)$"),
    user: AuthedUser = Depends(current_user),
) -> dict[str, Any]:
    params = [("user_id", eq(user.user_id)), ("order", "created_at.desc"), ("limit", "200")]
    if status == "open":
        params.append(("status", in_(["pending", "open", "closing"])))
    elif status == "closed":
        params.append(("status", in_(["closed", "cancelled", "failed"])))
    rows = await db().select("positions", params)
    live = [r for r in rows if r["status"] in {"open", "closing", "pending"}]
    try:
        books = await clob.books([r["token_id"] for r in live])
    except Exception:  # noqa: BLE001
        books = {}
    realized = sum(float(r.get("realized_pnl") or 0) for r in rows if r["status"] == "closed")
    unrealized = 0.0
    for r in live:
        bid = books.get(r["token_id"]).best_bid if books.get(r["token_id"]) else None
        if bid is not None:
            r["last_price"] = bid
        if r["status"] == "open" and r.get("last_price") is not None:
            r["unrealized_pnl"] = round(float(r["shares"]) * float(r["last_price"]) - float(r["stake_usd"]), 2)
            unrealized += r["unrealized_pnl"]
    closed = [r for r in rows if r["status"] == "closed"]
    wins = sum(1 for r in closed if float(r.get("realized_pnl") or 0) > 0)
    return {
        "positions": rows,
        "summary": {
            "open": sum(1 for r in rows if r["status"] in {"open", "pending", "closing"}),
            "realized_pnl": round(realized, 2),
            "unrealized_pnl": round(unrealized, 2),
            "win_rate": round(wins / len(closed), 2) if closed else None,
            "trading_mode": get_settings().trading_mode,
        },
    }


@router.post("/api/positions/{position_id}/close")
async def close(position_id: str, user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    position = await db().one("positions", [("id", eq(position_id)), ("user_id", eq(user.user_id))])
    if not position:
        raise HTTPException(404, "Position not found.")
    if position["status"] == "pending":
        if position["trading_mode"] == "live" and position.get("entry_order_id"):
            from app.trading.runtime import runtime

            wallet = await get_wallet(user.user_id)
            try:
                await runtime.run(wallet, lambda c: c.cancel(position["entry_order_id"]))
            except Exception as exc:  # noqa: BLE001
                raise HTTPException(502, f"Could not cancel the entry order: {exc}") from exc
        rows = await db().update("positions", {"status": "cancelled", "exit_reason": "manual"}, [("id", eq(position_id))])
        return {"position": rows[0] if rows else position}
    if position["status"] not in {"open", "closing"}:
        raise HTTPException(409, f"Position is {position['status']}.")
    try:
        updated = await execution.close_position(position, "manual")
    except execution.ExecutionError as exc:
        raise HTTPException(exc.status, str(exc)) from exc
    return {"position": updated}


@router.get("/api/wallet")
async def wallet(user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    s = get_settings()
    row = await get_wallet(user.user_id) or {"status": "pending"}
    balance = await pusd_balance(row.get("deposit_wallet")) if row.get("deposit_wallet") else None
    return {
        "status": row.get("status"),
        "error": row.get("error"),
        "deposit_wallet": row.get("deposit_wallet"),
        "signer_address": row.get("signer_address"),
        "pusd_balance": balance,
        "network": "Polygon",
        "collateral": "pUSD",
        "trading_mode": s.trading_mode,
        "kill_switch": s.trading_kill_switch,
        "privy_configured": s.privy_ready,
        "builder_configured": s.builder_ready,
    }


@router.post("/api/wallet/setup")
async def wallet_setup(user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    spawn(provision_wallet(user.user_id), name=f"wallet-{user.user_id}")
    return {"status": "provisioning"}
