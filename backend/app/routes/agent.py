from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app import firecrawl
from app.agent import pipeline
from app.agent.memory import search_query
from app.agent.triggers import set_enabled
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


class SimulateIn(BaseModel):
    headline: str | None = Field(default=None, max_length=280)
    summary: str | None = Field(default=None, max_length=2000)
    url: str | None = Field(default=None, max_length=500)
    trigger_id: str | None = None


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
        "simulate_enabled": get_settings().enable_simulate,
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
                    await set_enabled(trigger, body.status == "active")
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


@router.post("/api/agent/simulate")
async def simulate(body: SimulateIn, user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    """Fire a news event at your agent now: your headline, or the freshest story for one of your topics."""
    if not get_settings().enable_simulate:
        raise HTTPException(403, "Simulation is disabled on this server.")
    agent = await _require_agent(user.user_id)
    triggers = await db().select("triggers", [("agent_id", eq(agent["id"])), ("order", "created_at.asc")])
    trigger = next((t for t in triggers if t["id"] == body.trigger_id), None) or (triggers[0] if triggers else None)
    headline, summary, url, source = body.headline, body.summary or "", body.url, "Manual"
    if not headline:
        if not trigger:
            raise HTTPException(400, "Give a headline or finish onboarding first.")
        if not get_settings().firecrawl_api_key:
            raise HTTPException(400, "Type a headline (Firecrawl is not configured for automatic news).")
        topic = {"label": trigger.get("topic") or trigger["name"], "path": []}
        try:
            hits = await firecrawl.search_news(search_query(topic), limit=3, tbs="qdr:d", scrape=False)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(502, f"News search failed: {exc}") from exc
        if not hits:
            raise HTTPException(404, "No fresh news for your topics in the last day; type a headline instead.")
        hit = hits[0]
        headline, summary, url, source = hit["title"], hit.get("snippet") or "", hit["url"], hit.get("source") or "Firecrawl"
    if get_settings().fleet_mode:
        # Same path as live news: a strategy.triggered frame into the main dispatcher, which
        # wakes a research worker (and a book review when anything is held).
        from app.fleet import dispatcher

        routed = [t for t in triggers if t.get("provider_strategy_id") and t.get("enabled", True)]
        target = trigger if trigger in routed else (routed[0] if routed else None)
        if not target:
            raise HTTPException(409, "None of your triggers is registered with NewsLiquid, so the fleet cannot route news to you.")
        try:
            result = await dispatcher.inject_event(int(target["provider_strategy_id"]), headline=headline, url=url,
                                                   name=target.get("name") or "")
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(502, f"The event dispatcher did not take the event: {exc}") from exc
        return {"event": {"headline": headline, "url": url, "source": "simulate", "dispatch": result.get("result", result)}}
    event = await pipeline.create_event(
        user_id=user.user_id,
        agent_id=agent["id"],
        trigger_id=trigger["id"] if trigger else None,
        source="simulate",
        headline=headline,
        summary=summary,
        url=url,
        news_source=source,
    )
    spawn(pipeline.process_event(event["id"]), name=f"simulate-{event['id']}")
    return {"event": event}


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
