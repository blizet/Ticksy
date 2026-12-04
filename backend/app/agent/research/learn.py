"""Right-swipe wake: the user took a trade, so the agent refines its memory.

This is the self-learning half of the research worker. It follows the same
harness: Load Context (research the trade's storyline with tools) -> Reasoning
and Decision in one memory-writer call -> Commit (code applies capped memory
operations). Several right swipes arriving while a wake runs are learned from
together in the next wake.

What it reads: the trades just taken (card, the agent's reasoning, and how the
user changed the agent's numbers), recent trades, the outcomes of closed
positions (from the book worker, read-only), and the memory snapshot.
What it writes: memory nodes (upsert / reweight / retire), causal edges, the
thesis, the user's preferences, and a one-line "what I learned" notification.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from app import llm
from app.agent import memory
from app.db import db, eq, in_
from app.store import notify

from . import tools
from .state import WakeBudget, WakeState

logger = logging.getLogger(__name__)

MAX_NODES = 12
MAX_EDGES = 16
KINDS = ["topic", "entity", "thesis", "signal", "preference"]
RELATIONS = ["drives", "influences", "correlates_with", "contradicts", "part_of", "affects_market"]

PLANNER = """You are the research memory of a Polymarket trading agent. Your user just TOOK the trades below
(a right swipe is the only signal that reaches memory). Before you update memory, research the storyline
behind these trades so memory gains facts, not just labels: search_news for the latest on the story,
find_markets for related markets that move with it, search_memory for what you already believe.
1-5 calls. Queries are 2-6 keywords. Pass args as a JSON object string in args_json."""

WRITER = """You are the research memory of a Polymarket trading agent. Your user just TOOK the trades below.
Refine the memory so the next news wakes understand what this user believes and trades.

- nodes: upsert the actors, storylines and causal claims these trades rely on (concrete, dated summaries
  from the evidence). weight_delta in [-0.5, 0.5]: raise what the trades confirm.
- edges: causal links that explain the trades ("Hormuz tanker seizures" -drives-> "oil above $90"),
  by node label (existing or new). Prefer drives/influences/affects_market.
- retire: labels of nodes these trades contradict or that look stale (they lose weight, not deleted).
- preferences: 3-6 bullets on HOW this user trades: sides, longshots vs favourites, holding period,
  risk (compare the user's numbers with the agent's: a tighter stop or lower target is a signal),
  topics. Update the previous profile; don't discard what still holds.
- thesis: the agent's revised 3-5 sentence worldview. Change it only as far as the evidence supports.
- learned: one first-person line for the user, e.g. "You lean No on escalation deadlines; I'll weigh
  ceasefire markets higher." Closed-trade outcomes are context: wins confirm, losses temper.
Never invent facts that are not in the inputs."""


def _writer_schema() -> dict[str, Any]:
    node = llm.obj(
        {
            "label": llm.string("<= 60 chars"),
            "kind": llm.string(enum=KINDS),
            "summary": llm.string("1-2 sentences"),
            "weight_delta": llm.number(),
        }
    )
    edge = llm.obj(
        {"src": llm.string("node label"), "dst": llm.string("node label"), "relation": llm.string(enum=RELATIONS),
         "rationale": llm.string(), "weight": llm.number("0.2-1.0")}
    )
    return llm.obj(
        {
            "nodes": llm.arr(node, f"<= {MAX_NODES}"),
            "edges": llm.arr(edge, f"<= {MAX_EDGES}"),
            "retire": llm.arr(llm.string()),
            "preferences": llm.string(),
            "thesis": llm.string(),
            "learned": llm.string(),
        }
    )


def _plan_schema() -> dict[str, Any]:
    call = llm.obj({"tool": llm.string(enum=["search_news", "find_markets", "search_memory"]), "args_json": llm.string(), "why": llm.string()})
    return llm.obj({"calls": llm.arr(call, "1-5 calls")})


def _trade_view(card: dict[str, Any], position: dict[str, Any] | None) -> dict[str, Any]:
    r = card.get("reasoning") or {}
    view = {
        "market": card.get("title"),
        "side": card.get("outcome"),
        "news": (r.get("event") or {}).get("headline"),
        "agent_rationale": card.get("rationale"),
        "tags": card.get("tags") or [],
        "agent_numbers": {k: card.get(k) for k in ("agent_entry", "target_price", "stop_loss", "time_limit_hours", "stake_usd", "confidence")},
        "agent_memory_link": r.get("memory") or {"memory_refs": r.get("memory_refs") or []},
    }
    if position:
        view["user_numbers"] = {k: position.get(k) for k in ("entry_price", "target_price", "stop_loss", "time_limit_hours", "stake_usd")}
        view["user_customized"] = any(
            position.get(k) is not None and card.get(a) is not None and abs(float(position[k]) - float(card[a])) > 1e-6
            for k, a in (("target_price", "target_price"), ("stop_loss", "stop_loss"), ("time_limit_hours", "time_limit_hours"))
        )
    return view


async def _context(user_id: str, card_ids: list[str], position_ids: list[str]) -> dict[str, Any]:
    cards = await db().select("cards", [("id", in_(card_ids))]) if card_ids else []
    positions = await db().select("positions", [("id", in_(position_ids))]) if position_ids else []
    pos_by_card = {p.get("card_id"): p for p in positions}
    recent = await db().select(
        "swipes",
        [("user_id", eq(user_id)), ("direction", "eq.right"), ("order", "created_at.desc"), ("limit", "15")],
        columns="cards(title,outcome,tags,agent_entry,time_limit_hours)",
    )
    closed = await db().select(
        "positions",
        [("user_id", eq(user_id)), ("status", "eq.closed"), ("order", "closed_at.desc.nullslast"), ("limit", "10")],
        columns="title,outcome,entry_price,exit_price,realized_pnl,exit_reason",
    )
    return {
        "trades": [_trade_view(c, pos_by_card.get(c["id"])) for c in cards],
        "recent_trades": [s.get("cards") for s in recent if s.get("cards")],
        "closed_outcomes": closed,
    }


async def apply(user_id: str, agent: dict[str, Any], snap: dict[str, Any], out: dict[str, Any]) -> dict[str, int]:
    """Commit: capped, deterministic memory operations from the writer's output."""
    existing = await db().select("memory_nodes", [("user_id", eq(user_id)), ("limit", "800")], columns="id,label,kind,weight,meta")
    by_label: dict[str, dict[str, Any]] = {}
    for n in existing:
        by_label.setdefault(n["label"].lower(), n)
    stats = {"nodes": 0, "edges": 0, "retired": 0}
    for n in (out.get("nodes") or [])[:MAX_NODES]:
        label = str(n.get("label") or "").strip()[:80]
        if not label:
            continue
        delta = max(-0.5, min(0.5, float(n.get("weight_delta") or 0)))
        summary = str(n.get("summary") or "")[:600]
        current = by_label.get(label.lower())
        if current:
            meta = {**(current.get("meta") or {}), "refined": int((current.get("meta") or {}).get("refined") or 0) + 1}
            weight = max(memory.MIN_WEIGHT, min(memory.MAX_WEIGHT, float(current["weight"]) + delta))
            values: dict[str, Any] = {"weight": weight, "meta": meta}
            if summary:
                values["summary"] = summary
            await db().update("memory_nodes", values, [("id", eq(current["id"]))])
        else:
            kind = n.get("kind") if n.get("kind") in KINDS else "entity"
            rows = await db().insert(
                "memory_nodes",
                {"user_id": user_id, "kind": kind, "label": label, "summary": summary,
                 "weight": max(memory.MIN_WEIGHT, min(memory.MAX_WEIGHT, 1.0 + delta)), "meta": {"origin": "right_swipe_wake"}},
                upsert=True,
                on_conflict="user_id,kind,label",
            )
            if rows:
                by_label[label.lower()] = rows[0]
        stats["nodes"] += 1
    edges = []
    for e in (out.get("edges") or [])[:MAX_EDGES]:
        src, dst = by_label.get(str(e.get("src") or "").lower()), by_label.get(str(e.get("dst") or "").lower())
        relation = e.get("relation") if e.get("relation") in RELATIONS else "correlates_with"
        if not src or not dst or src["id"] == dst["id"]:
            continue
        edges.append({"user_id": user_id, "src": src["id"], "dst": dst["id"], "relation": relation,
                      "rationale": str(e.get("rationale") or "")[:400], "weight": max(0.1, min(1.0, float(e.get("weight") or 0.5)))})
    if edges:
        await db().insert("memory_edges", edges, upsert=True, on_conflict="user_id,src,dst,relation")
        stats["edges"] = len(edges)
    for label in (out.get("retire") or [])[:8]:
        node = by_label.get(str(label).lower())
        if node:
            await db().update("memory_nodes", {"weight": max(memory.MIN_WEIGHT, float(node["weight"]) * 0.5)}, [("id", eq(node["id"]))])
            stats["retired"] += 1
    values = {}
    thesis = str(out.get("thesis") or "").strip()
    prefs = str(out.get("preferences") or "").strip()
    if thesis:
        values["thesis"] = thesis[:2000]
    if prefs:
        values["preferences"] = prefs[:1500]
    if values:
        await db().update("agents", values, [("id", eq(agent["id"]))])
    return stats


async def run(user_id: str, card_ids: list[str], position_ids: list[str]) -> dict[str, Any]:
    """One right-swipe wake over every trade taken since the last one. Returns the audit."""
    agent = await db().one("agents", [("user_id", eq(user_id))])
    if not agent:
        return {"wake": "right_swipe", "skipped": "no agent"}
    snap = await memory.snapshot(user_id)
    state = WakeState(kind="right_swipe", user_id=user_id, agent=agent, memory=snap,
                      budget=WakeBudget(max_llm_calls=3, max_tool_calls=6, deadline_s=240, reserved_llm_calls=1))
    ctx = await _context(user_id, card_ids, position_ids)
    if not ctx["trades"]:
        return {"wake": "right_swipe", "skipped": "cards not found"}

    # Load Context: research the storyline behind the trades.
    mem_brief = {"thesis": snap["thesis"], "preferences": snap["preferences"],
                 "nodes": [n["label"] for n in snap["nodes"][:30]]}
    state.budget.llm_calls += 1
    plan = await llm.complete_json(
        system=PLANNER + "\n\nTOOLS\n" + tools.catalog_text(),
        user=json.dumps({"trades": ctx["trades"], "memory": mem_brief}, ensure_ascii=False, default=str),
        schema=_plan_schema(),
        name="memory_planner",
    )
    calls = tools.repair(state, plan.get("calls") or [])
    if calls:
        await tools.execute(state, calls)
    state.log("load_context", ran=len(calls))

    # Reasoning + Decision: one memory-writer call.
    state.budget.llm_calls += 1
    out = await llm.complete_json(
        system=WRITER,
        user=json.dumps(
            {
                **ctx,
                "memory": {
                    "thesis": snap["thesis"],
                    "previous_preferences": snap["preferences"],
                    "nodes": [{"label": n["label"], "kind": n["kind"], "weight": n["weight"], "summary": (n.get("summary") or "")[:160]} for n in snap["nodes"][:40]],
                    "edges": tools.search_memory(snap, " ".join(t for tr in ctx["trades"] for t in tr.get("tags") or []))[:8],
                },
                "research": [{"id": e["id"], "tool": e["tool"], "args": e["args"], "result": e.get("result")} for e in state.evidence if e.get("ok")],
            },
            ensure_ascii=False,
            default=str,
        ),
        schema=_writer_schema(),
        name="memory_writer",
    )

    # Commit.
    stats = await apply(user_id, agent, snap, out)
    learned = str(out.get("learned") or "").strip()
    state.log("commit", **stats)
    if learned:
        await notify(user_id, "learned", learned[:200], f"Memory: {stats['nodes']} nodes, {stats['edges']} links updated.", {"cards": card_ids})
    return {**state.audit(), "learned": learned, "memory": stats}
