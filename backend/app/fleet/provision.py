"""Make an agent servable by the main event-dispatcher and orchestrator-worker.

Mirrors main's minimal deploy sequence (app/agents/store.py + lifecycle.py):
  1. graphs row + Zep user and memory thread
  2. agent_registry row (status Active) and agent_configs row with the full config jsonb
  3. trigger_sandbox_routes via RPC reconcile_agent_trigger_routes
  4. tell the dispatcher to re-hydrate (it also re-reads Supabase every 60 s)

Config choices for this app:
  model gpt-6-sol, reasoning_effort high          one model, high effort
  memory_temperature high                          memory guides, never refuses: trades outside memory
  trading_mode paper                               the worker's entries come back to us as cards;
                                                   we execute (paper or live) only after a right swipe
  scoring_policy.starting_capital_usd = 20 x max   Kelly with max_stake_fraction 0.05 caps a stake at
                                                   the user's max stake
"""
from __future__ import annotations

import logging
import time
import uuid
from typing import Any

from app import zep_memory
from app.config import get_settings
from app.db import db, eq
from app.fleet import dispatcher
from app.store import get_agent, get_profile

logger = logging.getLogger(__name__)

# Kelly caps each stake at max_stake_fraction x bankroll. Un-approved suggestions never
# reduce the bankroll, and approved ones do (they are in the book), so the bankroll is
# 20x the user's max stake: one stake tops out at their max, and exposure caps leave
# room for a full book of approved trades.
MAX_STAKE_FRACTION = 0.05


def _mandate(agent: dict[str, Any], profile: dict[str, Any]) -> str:
    topics = [str(t.get("label")) for t in profile.get("topics") or [] if isinstance(t, dict) and t.get("kind") != "event"]
    watched = [str(t.get("label")) for t in profile.get("topics") or [] if isinstance(t, dict) and t.get("kind") == "event"]
    lines = [
        f"You are {agent.get('name') or 'a Polymarket agent'}, trading Polymarket prediction markets for one user.",
        "When a news trigger fires, find the live markets this news actually moves and enter the best ones.",
        "The event drives the trade; memory is context, not a filter. Markets outside your memory are fair game.",
        "Your entries are shown to the user as swipe cards and only become trades when they approve, so give each a"
        " sharp thesis, a realistic take-profit and stop-loss, and a confidence you would stand behind.",
        "Never trade sports or esports markets.",
    ]
    if agent.get("thesis"):
        lines.append(f"Your current view: {agent['thesis']}")
    if topics:
        lines.append("The user follows: " + ", ".join(topics[:8]) + ".")
    if watched:
        lines.append("Markets the user is watching: " + "; ".join(watched[:10]) + ".")
    if agent.get("preferences"):
        lines.append(f"What the user's trades show they like: {agent['preferences']}")
    return "\n".join(lines)


def build_config(agent: dict[str, Any], profile: dict[str, Any], *, graph_id: str, zep_user_id: str,
                 trigger_ids: list[str], version: int) -> dict[str, Any]:
    """``AgentConfig.to_registry_dict()`` shape (main app/agents/config.py)."""
    s = get_settings()
    max_stake = float(agent.get("max_stake_usd") or s.max_stake_usd)
    return {
        "user_id": str(agent["user_id"]),
        "agent_id": str(agent["id"]),
        "name": str(agent.get("name") or "Agent")[:48],
        "graphs": [{"graph_id": graph_id, "priority": 1, "zep_user_id": zep_user_id}],
        "graph_id": graph_id,
        "user_graph_priority": None,
        "memory_scope_hops": 3,
        "memory_temperature": "high",
        "reasoning_guard": "off",
        "reasoning_effort": "high",
        "asset_class": "prediction",
        "user_prompt": _mandate(agent, profile),
        "user_prompt_seed_hash": "",
        "role": "Orchestration",
        "threshold": None,
        "status": "Active" if agent.get("status") != "paused" else "Paused",
        "trading_mode": "paper",
        "trading_paused": False,
        "billing_paused": False,
        "pause_reason": "",
        "paused_from_status": "",
        "scoring_policy": {
            "mode": "probability_gap",
            "min_score": 0.05,
            "min_confidence": 0.55,
            "min_conviction": 0.03,
            "kelly_fraction": 0.25,
            "max_stake_fraction": MAX_STAKE_FRACTION,
            "starting_capital_usd": round(max_stake / MAX_STAKE_FRACTION, 2),
            "mark_freshness_ms": 900000,
            "max_cluster_exposure_fraction": 1.0,
            "max_total_exposure_fraction": 1.0,
            "round_trip_cost_bps": 100,
            "coins": None,
        },
        "tool_catalog": list(s.fleet_tool_catalog),
        "enabled_triggers": trigger_ids,
        "llm_complexity": "",
        "llm_provider": "openai",
        "model": s.llm_model or "gpt-6-sol",
        "max_slots": 5,
        "created_at": version,
        "updated_at": version,
    }


async def _ensure_graph(agent: dict[str, Any]) -> tuple[str, str, str]:
    graph_id = agent.get("graph_id")
    if graph_id and agent.get("zep_user_id") and agent.get("zep_thread_id"):
        return graph_id, agent["zep_user_id"], agent["zep_thread_id"]
    graph_id = graph_id or str(uuid.uuid4())
    zep_user_id, thread_id = await zep_memory.ensure_graph(str(agent["user_id"]), graph_id, name=str(agent.get("name") or ""))
    await db().insert(
        "graphs",
        {"graph_id": graph_id, "user_id": agent["user_id"], "name": f"{agent.get('name') or 'Agent'} memory",
         "zep_user_id": zep_user_id, "thread_id": thread_id},
        upsert=True,
        on_conflict="graph_id",
    )
    await db().update("agents", {"graph_id": graph_id, "zep_user_id": zep_user_id, "zep_thread_id": thread_id},
                      [("id", eq(agent["id"]))])
    agent.update(graph_id=graph_id, zep_user_id=zep_user_id, zep_thread_id=thread_id)
    return graph_id, zep_user_id, thread_id


async def _routes(agent: dict[str, Any]) -> list[dict[str, Any]]:
    rows = await db().select("triggers", [("agent_id", eq(agent["id"]))])
    routes = []
    for t in rows:
        try:
            pid = int(str(t.get("provider_strategy_id") or "0"))
        except ValueError:
            pid = 0
        if pid > 0:
            routes.append({"trigger_id": t["id"], "provider_strategy_id": pid,
                           "enabled": bool(t.get("enabled", True)) and agent.get("status") != "paused"})
    return routes


async def sync(user_id: str, *, reload: bool = True) -> dict[str, Any]:
    """Create or refresh everything the dispatcher reads for this user's agent. Idempotent."""
    agent = await get_agent(user_id)
    profile = await get_profile(user_id) or {}
    if not agent:
        raise RuntimeError("No agent to provision.")
    graph_id, zep_user_id, _thread = await _ensure_graph(agent)
    routes = await _routes(agent)
    version = max(int(time.time() * 1000), int(agent.get("config_version") or 0) + 1)
    config = build_config(agent, profile, graph_id=graph_id, zep_user_id=zep_user_id,
                          trigger_ids=[r["trigger_id"] for r in routes], version=version)
    agent_id = str(agent["id"])
    active = config["status"] == "Active"
    await db().insert(
        "agent_registry",
        {"agent_id": agent_id, "user_id": user_id, "name": config["name"], "role": "Orchestration",
         "user_prompt": config["user_prompt"], "status": config["status"], "trading_mode": "paper",
         "trading_paused": False, "tool_catalog": config["tool_catalog"], "llm_provider": "openai",
         "model": config["model"], "max_slots": config["max_slots"]},
        upsert=True,
        on_conflict="agent_id",
    )
    await db().insert(
        "agent_configs",
        {"agent_id": agent_id, "config": config, "name": config["name"], "status": "active" if active else "paused",
         "llm_provider": "openai", "model": config["model"], "max_slots": config["max_slots"],
         "tool_access": config["tool_catalog"], "user_prompt": config["user_prompt"], "trading_mode": "paper",
         "graph_ids": [graph_id], "trigger_ids": [r["trigger_id"] for r in routes],
         "scoring_constants": config["scoring_policy"]},
        upsert=True,
        on_conflict="agent_id",
    )
    if routes and active:
        await db().rpc("reconcile_agent_trigger_routes", {"p_user_id": user_id, "p_agent_id": agent_id, "p_routes": routes})
    else:
        await db().rpc("disable_agent_trigger_routes", {"p_user_id": user_id, "p_agent_id": agent_id})
    await db().update("agents", {"config_version": version, "fleet_status": "provisioned", "fleet_error": None},
                      [("id", eq(agent["id"]))])
    pushed = None
    if reload:
        try:
            if not active:
                await dispatcher.agent_status(agent_id, "paused")
            pushed = await dispatcher.reload()
        except Exception as exc:  # noqa: BLE001 - the dispatcher re-reads Supabase every 60 s anyway
            logger.warning("dispatcher reload failed: %s", exc)
            pushed = {"error": str(exc)[:200]}
    return {"agent_id": agent_id, "graph_id": graph_id, "routes": len(routes), "active": active,
            "config_version": version, "dispatcher": pushed}


async def ensure_memory(user_id: str) -> tuple[str, str, str]:
    """Local mode with Zep configured: the agent still gets its Zep graph (memory lives there)."""
    agent = await get_agent(user_id)
    if not agent:
        raise RuntimeError("No agent.")
    return await _ensure_graph(agent)


async def teach_onboarding_memory(user_id: str) -> int:
    """Copy the onboarding research (thesis, topic nodes, links) into the agent's Zep graph."""
    agent = await get_agent(user_id)
    if not agent or not agent.get("zep_thread_id"):
        return 0
    nodes = await db().select("memory_nodes", [("user_id", eq(user_id)), ("order", "weight.desc"), ("limit", "60")],
                              columns="id,label,kind,summary")
    edges = await db().select("memory_edges", [("user_id", eq(user_id)), ("limit", "120")],
                              columns="src,dst,relation,rationale")
    label = {n["id"]: n["label"] for n in nodes}
    texts: list[str] = []
    for n in nodes:
        if n.get("summary"):
            texts.append(f"{n['label']}: {n['summary']}")
    for e in edges:
        if e["src"] in label and e["dst"] in label:
            rel = str(e.get("relation") or "relates to").replace("_", " ")
            texts.append(f"{label[e['src']]} {rel} {label[e['dst']]}" + (f": {e['rationale']}" if e.get("rationale") else "."))
    written = 0
    if agent.get("thesis"):
        written += await zep_memory.teach(agent["zep_thread_id"], [str(agent["thesis"])], source="thesis", kind="onboarding")
    if texts:
        written += await zep_memory.teach(agent["zep_thread_id"], texts, source="teaching", kind="onboarding")
    return written
