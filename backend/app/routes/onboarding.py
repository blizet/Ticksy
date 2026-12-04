from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.agent import onboarding
from app.auth import AuthedUser, current_user
from app.config import get_settings
from app.db import db, eq
from app.polymarket import umbrella
from app.store import ensure_profile
from app.tasks import spawn

router = APIRouter()


class TopicIn(BaseModel):
    label: str = Field(min_length=1, max_length=120)
    kind: str = Field(default="tag", pattern="^(tag|event|category)$")
    slug: str | None = Field(default=None, max_length=200)
    category: str = Field(min_length=1, max_length=40)
    path: list[str] = Field(default_factory=list, max_length=6)
    tags: list[str] = Field(default_factory=list, max_length=8)


class RiskIn(BaseModel):
    stake_usd: float = Field(default=10, ge=1, le=1000)
    max_stake_usd: float = Field(default=50, ge=1, le=5000)


class OnboardingIn(BaseModel):
    categories: list[str] = Field(min_length=1, max_length=6)
    # Up to 5 trigger topics plus up to 10 picked markets (kind "event").
    topics: list[TopicIn] = Field(default_factory=list, max_length=16)
    risk: RiskIn = Field(default_factory=RiskIn)
    display_name: str | None = Field(default=None, max_length=60)


@router.get("/api/onboarding/categories")
async def categories() -> dict[str, Any]:
    return {"categories": umbrella.CATEGORIES}


@router.get("/api/onboarding/topics")
async def topics(tag: str = Query(min_length=2, max_length=80), exclude: str = "") -> dict[str, Any]:
    if tag.lower() in umbrella.EXCLUDED_TAGS:
        raise HTTPException(400, "Sports and esports are not supported.")
    try:
        return await umbrella.topics(tag, exclude=[e for e in exclude.split(",") if e])
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"Polymarket is not responding: {exc}") from exc


@router.post("/api/onboarding/complete")
async def complete(body: OnboardingIn, user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    if not get_settings().llm_ready:
        raise HTTPException(503, "The agent's model is not configured (AZURE_AI_FOUNDRY_*).")
    cats = [c for c in dict.fromkeys(body.categories) if c in umbrella.CATEGORY_BY_SLUG]
    if not cats:
        raise HTTPException(400, "Pick at least one category.")
    profile = await ensure_profile(user.user_id, display_name=user.display_name, email=user.email)
    if profile.get("onboarding_status") == "running":
        # A run whose progress stopped updating (server restart) may be started again.
        updated = datetime.fromisoformat(str(profile.get("updated_at")).replace("Z", "+00:00"))
        if datetime.now(timezone.utc) - updated < timedelta(minutes=12):
            raise HTTPException(409, "Your agent is already being built.")
    chosen = [t.model_dump() for t in body.topics if t.category in cats]
    # Picked markets are watched, not triggers: they don't use up the 5 trigger slots.
    markets = [t for t in chosen if t["kind"] == "event"][:10]
    picked = [t for t in chosen if t["kind"] != "event"]
    covered = {t["category"] for t in picked}
    for slug in cats:  # a category with no specific topic gets a broad trigger
        if slug not in covered:
            cat = umbrella.CATEGORY_BY_SLUG[slug]
            picked.append({"label": cat["label"], "kind": "category", "slug": slug, "category": slug, "path": [cat["label"]], "tags": [cat["label"]]})
    picked = picked[:5] + markets
    values: dict[str, Any] = {
        "categories": cats,
        "topics": picked,
        "risk": body.risk.model_dump(),
        "onboarding_status": "running",
        "onboarding_steps": onboarding.initial_steps(),
        "onboarding_error": None,
    }
    if body.display_name:
        values["display_name"] = body.display_name.strip()
    await db().update("profiles", values, [("user_id", eq(user.user_id))])
    spawn(onboarding.run(user.user_id, {"topics": picked, "risk": body.risk.model_dump()}), name=f"onboarding-{user.user_id}")
    return {"status": "running", "topics": picked, "steps": values["onboarding_steps"]}


@router.get("/api/onboarding/status")
async def status(user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    profile = await ensure_profile(user.user_id, display_name=user.display_name, email=user.email)
    return {
        "status": profile.get("onboarding_status"),
        "steps": profile.get("onboarding_steps") or [],
        "error": profile.get("onboarding_error"),
        "topics": profile.get("topics") or [],
    }
