from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.agent.triggers import RequiredTriggerError, is_required, set_enabled
from app.auth import AuthedUser, current_user
from app.config import get_settings
from app.db import db, eq, in_
from app.store import get_agent
from app.tasks import spawn

router = APIRouter()


class AgentPatch(BaseModel):
    status: str | None = Field(default=None, pattern="^(active|paused)$")
    stake_usd: float | None = Field(default=None, ge=1, le=1000)
    max_stake_usd: float | None = Field(default=None, ge=1, le=5000)


class TriggerPatch(BaseModel):
    enabled: bool


async def _require_agent(user_id: str) -> dict[str, Any]:
    agent = await get_agent(user_id)
    if not agent:
        raise HTTPException(404, "Finish onboarding to create your agent.")
    return agent


@router.get("/api/agent")
async def get_agent_view(user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    agent = await get_agent(user.user_id)
    if not agent:
        return {"agent": None}
    triggers = await db().select("triggers", [("agent_id", eq(agent["id"])), ("order", "created_at.asc")])
    for trigger in triggers:
        trigger["required"] = is_required(trigger)
    triggers.sort(key=lambda t: not t["required"])  # the compulsory trigger first
    events = await db().select(
        "events",
        [("user_id", eq(user.user_id)), ("order", "received_at.desc"), ("limit", "20")],
        columns="id,trigger_id,source,headline,news_source,url,status,no_match_reason,error,received_at",
    )
    counts: dict[str, int] = {}
    if events:
        for row in await db().select("cards", [("event_id", in_([e["id"] for e in events]))], columns="event_id"):
            counts[row["event_id"]] = counts.get(row["event_id"], 0) + 1
    for event in events:
        event["cards"] = counts.get(event["id"], 0)
    runs = await db().select(
        "agent_runs",
        [("user_id", eq(user.user_id)), ("order", "started_at.desc"), ("limit", "12")],
        columns="id,kind,status,summary,error,duration_ms,started_at",
    )
    node_count = await db().count("memory_nodes", [("user_id", eq(user.user_id))])
    edge_count = await db().count("memory_edges", [("user_id", eq(user.user_id))])
    return {
        "agent": agent,
        "triggers": triggers,
        "events": events,
        "runs": runs,
        "memory": {"nodes": node_count, "edges": edge_count},
    }


@router.patch("/api/agent")
async def patch_agent(body: AgentPatch, user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    agent = await _require_agent(user.user_id)
    values = {k: v for k, v in body.model_dump().items() if v is not None}
    if not values:
        return {"agent": agent}
    if body.status and body.status != agent.get("status"):
        for trigger in await db().select("triggers", [("agent_id", eq(agent["id"]))]):
            if trigger.get("enabled") != (body.status == "active"):
                try:
                    await set_enabled(trigger, body.status == "active", agent_paused=body.status == "paused")
                except Exception:  # noqa: BLE001
                    pass
    rows = await db().update("agents", values, [("id", eq(agent["id"]))])
    _resync(user.user_id, agent)
    return {"agent": rows[0] if rows else agent}


def _resync(user_id: str, agent: dict[str, Any]) -> None:
    """Fleet mode: status, stakes and triggers live in agent_configs + routes; re-sync them."""
    if get_settings().fleet_mode and agent.get("fleet_status") == "provisioned":
        from app.fleet import provision

        spawn(provision.sync(user_id), name=f"fleet-sync-{user_id}")


@router.patch("/api/agent/triggers/{trigger_id}")
async def patch_trigger(trigger_id: str, body: TriggerPatch, user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    trigger = await db().one("triggers", [("id", eq(trigger_id)), ("user_id", eq(user.user_id))])
    if not trigger:
        raise HTTPException(404, "Trigger not found.")
    try:
        updated = await set_enabled(trigger, body.enabled)
    except RequiredTriggerError as exc:
        raise HTTPException(409, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"NewsLiquid did not accept the change: {exc}") from exc
    agent = await get_agent(user.user_id)
    if agent:
        _resync(user.user_id, agent)
    return {"trigger": updated}


@router.get("/api/agent/memory")
async def get_memory(user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    nodes = await db().select(
        "memory_nodes",
        [("user_id", eq(user.user_id)), ("order", "weight.desc"), ("limit", "200")],
        columns="id,kind,label,summary,weight,sources,meta,updated_at",
    )
    edges = await db().select(
        "memory_edges", [("user_id", eq(user.user_id)), ("limit", "400")], columns="id,src,dst,relation,weight,rationale"
    )
    agent = await get_agent(user.user_id) or {}
    return {"thesis": agent.get("thesis"), "preferences": agent.get("preferences"), "nodes": nodes, "edges": edges}


@router.get("/api/agent/events")
async def get_events(limit: int = Query(default=40, ge=1, le=100), user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    events = await db().select(
        "events",
        [("user_id", eq(user.user_id)), ("order", "received_at.desc"), ("limit", str(limit))],
        columns="id,trigger_id,source,headline,summary,news_source,url,status,no_match_reason,received_at",
    )
    return {"events": events}


@router.get("/api/notifications")
async def notifications(user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    rows = await db().select(
        "notifications", [("user_id", eq(user.user_id)), ("order", "created_at.desc"), ("limit", "60")]
    )
    return {"notifications": rows, "unread": sum(1 for r in rows if not r.get("read"))}


@router.post("/api/notifications/read")
async def mark_read(user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    await db().update("notifications", {"read": True}, [("user_id", eq(user.user_id)), ("read", "eq.false")])
    return {"ok": True}
