from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app import feed
from app.auth import AuthedUser, current_user
from app.db import DBError, db, eq, in_
from app.store import ensure_profile

router = APIRouter()

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


class ProfilePatch(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=60)
    handle: str | None = Field(default=None, pattern="^[a-z0-9_]{3,20}$")
    bio: str | None = Field(default=None, max_length=280)


def _person(profile: dict[str, Any], agent: dict[str, Any] | None, stats: dict[str, Any], following: bool) -> dict[str, Any]:
    return {
        "user_id": profile["user_id"],
        "handle": profile.get("handle"),
        "display_name": profile.get("display_name"),
        "avatar_url": profile.get("avatar_url"),
        "bio": profile.get("bio"),
        "categories": profile.get("categories") or [],
        "topics": [t.get("label") for t in profile.get("topics") or [] if isinstance(t, dict)],
        "is_demo": profile.get("is_demo", False),
        "agent": {"name": agent.get("name"), "thesis": agent.get("thesis"), "status": agent.get("status")} if agent else None,
        "stats": stats,
        "following": following,
    }


@router.get("/api/people")
async def people(q: str = Query(default="", max_length=60), user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    params = [("user_id", f"neq.{user.user_id}"), ("onboarding_status", "eq.done"), ("limit", "60")]
    if q.strip():
        term = re.sub(r"[^a-zA-Z0-9 _-]", "", q.strip())[:40]
        params.append(("or", f"(display_name.ilike.*{term}*,handle.ilike.*{term}*)"))
    profiles = await db().select("profiles", params)
    ids = [p["user_id"] for p in profiles]
    if not ids:
        return {"people": []}
    agents = {a["user_id"]: a for a in await db().select("agents", [("user_id", in_(ids))], columns="user_id,name,thesis,status")}
    followers: dict[str, int] = {}
    for row in await db().select("follows", [("followee_id", in_(ids))], columns="followee_id"):
        followers[row["followee_id"]] = followers.get(row["followee_id"], 0) + 1
    mine = {r["followee_id"] for r in await db().select("follows", [("follower_id", eq(user.user_id))], columns="followee_id")}
    cards: dict[str, int] = {}
    for row in await db().select("cards", [("user_id", in_(ids)), ("limit", "3000")], columns="user_id"):
        cards[row["user_id"]] = cards.get(row["user_id"], 0) + 1
    out = [
        _person(p, agents.get(p["user_id"]), {"followers": followers.get(p["user_id"], 0), "picks": cards.get(p["user_id"], 0)}, p["user_id"] in mine)
        for p in profiles
    ]
    out.sort(key=lambda x: (-int(x["following"]), -x["stats"]["followers"], -x["stats"]["picks"]))
    return {"people": out}


@router.post("/api/follow/{target_id}")
async def follow(target_id: str, user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    if target_id == user.user_id or not UUID_RE.match(target_id):
        raise HTTPException(400, "Invalid user.")
    await ensure_profile(user.user_id, display_name=user.display_name, email=user.email)
    try:
        await db().insert(
            "follows",
            {"follower_id": user.user_id, "followee_id": target_id},
            upsert=True,
            on_conflict="follower_id,followee_id",
            ignore_duplicates=True,
        )
    except DBError as exc:
        raise HTTPException(404 if exc.status in {404, 409} else 500, "User not found.") from exc
    return {"following": True}


@router.delete("/api/follow/{target_id}")
async def unfollow(target_id: str, user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    await db().delete("follows", [("follower_id", eq(user.user_id)), ("followee_id", eq(target_id))])
    return {"following": False}


@router.get("/api/users/{ref}")
async def profile_view(ref: str, user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    if ref == "me":
        ref = user.user_id
    key = "user_id" if UUID_RE.match(ref) else "handle"
    profile = await db().one("profiles", [(key, eq(ref))])
    if not profile:
        raise HTTPException(404, "User not found.")
    uid = profile["user_id"]
    agent = await db().one("agents", [("user_id", eq(uid))], columns="name,thesis,status,preferences")
    followers = await db().count("follows", [("followee_id", eq(uid))])
    following_count = await db().count("follows", [("follower_id", eq(uid))])
    is_following = bool(await db().one("follows", [("follower_id", eq(user.user_id)), ("followee_id", eq(uid))]))
    closed = await db().select(
        "positions", [("user_id", eq(uid)), ("status", "eq.closed")], columns="realized_pnl"
    )
    pnl = round(sum(float(r.get("realized_pnl") or 0) for r in closed), 2)
    wins = sum(1 for r in closed if float(r.get("realized_pnl") or 0) > 0)
    recent = await db().select(
        "cards", [("user_id", eq(uid)), ("order", "created_at.desc"), ("limit", "12")], columns=feed.CARD_COLUMNS
    )
    stats = {
        "followers": followers,
        "following": following_count,
        "picks": await db().count("cards", [("user_id", eq(uid))]),
        "closed_positions": len(closed),
        "realized_pnl": pnl,
        "win_rate": round(wins / len(closed), 2) if closed else None,
    }
    view = _person(profile, agent, stats, is_following)
    view["is_me"] = uid == user.user_id
    if view["is_me"] and agent:
        view["agent"]["preferences"] = agent.get("preferences")
    view["recent_picks"] = [feed.serialize(c, book=None, saved=False) for c in recent]
    return view


@router.patch("/api/profile")
async def patch_profile(body: ProfilePatch, user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    await ensure_profile(user.user_id, display_name=user.display_name, email=user.email)
    values = {k: v for k, v in body.model_dump().items() if v is not None}
    if not values:
        raise HTTPException(400, "Nothing to update.")
    try:
        rows = await db().update("profiles", values, [("user_id", eq(user.user_id))])
    except DBError as exc:
        if exc.status == 409 or "duplicate" in str(exc).lower():
            raise HTTPException(409, "That handle is taken.") from exc
        raise
    return {"profile": rows[0] if rows else None}
