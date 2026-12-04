from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app import feed, hedera
from app.auth import AuthedUser, current_user
from app.db import db, eq, in_
from app.polymarket import clob
from app.store import ensure_profile

router = APIRouter()


class SwipeIn(BaseModel):
    direction: str = Field(pattern="^(left|right)$")
    mode: str = Field(default="for_you", pattern="^(for_you|remix)$")


class SaveIn(BaseModel):
    saved: bool = True


async def load_card(card_id: str) -> dict[str, Any]:
    card = await db().one("cards", [("id", eq(card_id))], columns=feed.CARD_COLUMNS)
    if not card:
        raise HTTPException(404, "Card not found.")
    return card


@router.get("/api/feed")
async def get_feed(
    mode: str = Query(default="for_you", pattern="^(for_you|remix)$"),
    focus_event_id: str | None = None,
    user: AuthedUser = Depends(current_user),
) -> dict[str, Any]:
    await ensure_profile(user.user_id, display_name=user.display_name, email=user.email)
    if mode == "remix":
        return await feed.remix(user.user_id)
    return await feed.for_you(user.user_id, focus_event_id=focus_event_id)


@router.get("/api/cards/{card_id}")
async def get_card(card_id: str, user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    card = await load_card(card_id)
    book = await clob.book(card["token_id"])
    saved = await db().one("saved_cards", [("user_id", eq(user.user_id)), ("card_id", eq(card_id))])
    return feed.serialize(card, book=book, saved=bool(saved))


@router.post("/api/cards/{card_id}/swipe")
async def swipe(card_id: str, body: SwipeIn, user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    """Record a pass (left). Passes never reach memory; right swipes are recorded when their quote is confirmed."""
    await load_card(card_id)  # 404 for unknown cards
    await db().insert(
        "swipes",
        {"user_id": user.user_id, "card_id": card_id, "direction": body.direction, "mode": body.mode},
        upsert=True,
        on_conflict="user_id,card_id",
    )
    return {"ok": True}


@router.delete("/api/cards/{card_id}/swipe")
async def undo_swipe(card_id: str, user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    """Undo a pass so the card returns to the stack."""
    await db().delete(
        "swipes", [("user_id", eq(user.user_id)), ("card_id", eq(card_id)), ("direction", "eq.left")]
    )
    return {"ok": True}


@router.post("/api/cards/{card_id}/save")
async def save(card_id: str, body: SaveIn, user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    await load_card(card_id)
    if body.saved:
        await db().insert(
            "saved_cards",
            {"user_id": user.user_id, "card_id": card_id},
            upsert=True,
            on_conflict="user_id,card_id",
            ignore_duplicates=True,
        )
    else:
        await db().delete("saved_cards", [("user_id", eq(user.user_id)), ("card_id", eq(card_id))])
    return {"saved": body.saved}


@router.get("/api/saved")
async def saved(user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    rows = await db().select(
        "saved_cards", [("user_id", eq(user.user_id)), ("order", "created_at.desc"), ("limit", "100")], columns="card_id"
    )
    ids = [r["card_id"] for r in rows]
    if not ids:
        return {"cards": []}
    cards = await db().select("cards", [("id", in_(ids))], columns=feed.CARD_COLUMNS)
    by_id = {c["id"]: c for c in cards}
    ordered = [by_id[i] for i in ids if i in by_id]
    try:
        books = await clob.books([c["token_id"] for c in ordered[:20]])
    except Exception:  # noqa: BLE001
        books = {}
    return {"cards": [feed.serialize(c, book=books.get(c["token_id"]), saved=True) for c in ordered]}


@router.get("/api/cards/{card_id}/reasoning")
async def reasoning(card_id: str, verify: bool = False, user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    card = await db().one(
        "cards",
        [("id", eq(card_id))],
        columns="id,reasoning,reasoning_sha256,hcs_status,hcs_topic_id,hcs_sequence_numbers,hcs_error",
    )
    if not card:
        raise HTTPException(404, "Card not found.")
    topic = card.get("hcs_topic_id")
    seqs = [int(s) for s in card.get("hcs_sequence_numbers") or []]
    out: dict[str, Any] = {
        "reasoning": card.get("reasoning"),
        "hedera": {
            "status": card.get("hcs_status"),
            "error": card.get("hcs_error"),
            "topic_id": topic,
            "sequence_numbers": seqs,
            "sha256": card.get("reasoning_sha256"),
            "hashscan_url": hedera.topic_url(topic) if topic else None,
            "mirror_urls": [hedera.mirror_url(topic, s) for s in seqs] if topic else [],
        },
    }
    if verify and topic and seqs:
        check = await hedera.verify(topic, seqs, card.get("reasoning_sha256"))
        check.pop("document", None)
        out["hedera"]["verification"] = check
    return out


@router.get("/api/cards/{card_id}/history")
async def history(card_id: str, interval: str = Query(default="1d", pattern="^(1h|6h|1d|1w|1m)$"), user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    """Recent prices of the card's outcome, for the terminal sparkline."""
    card = await db().one("cards", [("id", eq(card_id))], columns="token_id")
    if not card:
        raise HTTPException(404, "Card not found.")
    try:
        rows = await clob.price_history(card["token_id"], interval=interval, fidelity=30 if interval in {"1d", "6h", "1h"} else 120)
    except Exception:  # noqa: BLE001
        rows = []
    return {"prices": [p for _, p in rows][-60:]}
