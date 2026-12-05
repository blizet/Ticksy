"""News wake: Load Context -> Reasoning -> Decision -> Commit.

Edges (Conduence harness):
  Load Context  -> Reasoning (always)
  Reasoning     -> Decision (route=decide) | Load Context (route=request_context, max 2)
  Decision      -> Commit (act=enter|skip) | Load Context (act=gather) | Reasoning (act=reason, max 2 laps)
The model chooses the route; the driver enforces budgets and caps. Budget
exhaustion forces Decision to commit with the cause in its prompt.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from app import llm
from app.agent import matcher, memory
from app.db import db, eq, in_
from app.polymarket import gamma

from . import tools
from .state import WakeState

logger = logging.getLogger(__name__)

MAX_CONTEXT_REQUESTS = 2
MAX_REASON_LAPS = 2
SHORTLIST_FOR_REASONING = 40
TOP_FOR_DECISION = 8

FRAME = """You are a Polymarket trading agent working through one wake. A news trigger just fired.
The event drives the trade; memory is loose context. A market the news clearly moves is a valid pick even
when memory never mentions it. Use memory for context, tie-breaks and confidence, never as a filter.
Sports and esports markets are out of scope."""

PLANNER = FRAME + """

STAGE: LOAD CONTEXT. Choose tool calls that answer what is missing. Go wide on discovery: several
find_markets queries (entities, the causal second-order effects of the news, related deadlines),
tag_markets for the topic's tags, then market_snapshot / smart_money on the most promising discovered
condition_ids, search_news to check whether the story is new, and search_memory for linked storylines.
Queries are 2-6 keywords, never a URL or a whole headline. Never repeat a call listed in the index.
Pass args as a JSON object string in args_json, e.g. {"query": "Hormuz shipping"}."""

REASONER = FRAME + """

STAGE: REASONING. Read the event, your memory, the evidence and the live-market shortlist. Write a short
narrative of what this news changes, assess the markets it moves (relevance, whether the move is priced
in from the 1h/1d changes), and name your top markets (at most 8 condition_ids, from the shortlist only).
For each, say whether it connects to memory: in_memory, the memory labels on the path, and memory_hops
(0 = the event is about a memory node itself, 1-3 = links away; null when outside memory).
route=decide when you can pick trades; route=request_context with a precise question when a specific
fact would change the call (budget permitting)."""

DECIDER = FRAME + """

STAGE: DECISION. From your top markets (fresh prices below), propose 3-4 trades when they exist, ranked by
relevance x confidence, diversified across events and sides. act=enter with picks; act=skip when nothing
is moved by this news; act=gather with a question when one missing fact blocks a decision; act=reason to
think again. For each pick:
- outcome exactly as listed; agent_entry at or slightly below its ask, never above ask+0.02;
- stop_loss < agent_entry < target_price, all in (0,1); time_limit_hours 6-720, before the market closes;
- confidence = probability the trade hits target before stop or time limit;
- quote: one punchy first-person line (<= 140 chars); rationale: 2-4 sentences, the causal chain from this
  news to the outcome, why the price has not fully moved, what invalidates it;
- evidence: 2-4 short facts (cite evidence ids like ev3); tags: 2-5 entity/topic tags;
- in_memory / memory_refs / memory_hops as in your reasoning (outside-memory picks are welcome)."""


def _plan_schema() -> dict[str, Any]:
    call = llm.obj({"tool": llm.string(enum=list(tools.CATALOG)), "args_json": llm.string(), "why": llm.string()})
    return llm.obj({"calls": llm.arr(call, "1-10 calls")})


def _reason_schema() -> dict[str, Any]:
    top = llm.obj(
        {
            "condition_id": llm.string(),
            "why": llm.string(),
            "priced_in": llm.string(enum=["not_priced_in", "partially", "fully"]),
            "in_memory": llm.boolean(),
            "memory_refs": llm.arr(llm.string()),
            "memory_hops": {"type": ["integer", "null"]},
        }
    )
    return llm.obj(
        {
            "narrative": llm.string(),
            "top_markets": llm.arr(top, "0-8 markets"),
            "route": llm.string(enum=["decide", "request_context"]),
            "context_request": llm.string("empty unless route=request_context"),
        }
    )


def _decision_schema() -> dict[str, Any]:
    pick = llm.obj(
        {
            "condition_id": llm.string(),
            "outcome": llm.string(),
            "relevance": llm.number(),
            "confidence": llm.number(),
            "priced_in": llm.string(enum=["not_priced_in", "partially", "fully"]),
            "agent_entry": llm.number(),
            "target_price": llm.number(),
            "stop_loss": llm.number(),
            "time_limit_hours": llm.integer(),
            "quote": llm.string(),
            "rationale": llm.string(),
            "evidence": llm.arr(llm.string()),
            "tags": llm.arr(llm.string()),
            "in_memory": llm.boolean(),
            "memory_refs": llm.arr(llm.string()),
            "memory_hops": {"type": ["integer", "null"]},
        }
    )
    return llm.obj(
        {
            "act": llm.string(enum=["enter", "skip", "gather", "reason"]),
            "event_read": llm.string(),
            "picks": llm.arr(pick),
            "question": llm.string("empty unless act=gather"),
            "skip_reason": llm.string("empty unless act=skip"),
        }
    )


async def _llm(state: WakeState, **kwargs: Any) -> dict[str, Any]:
    state.budget.llm_calls += 1
    return await llm.complete_json(**kwargs)


def _event_block(event: dict[str, Any], trigger: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "headline": event.get("headline"),
        "summary": event.get("summary"),
        "source": event.get("news_source"),
        "url": event.get("url"),
        "received_at": event.get("received_at"),
        "trigger": {"name": (trigger or {}).get("name"), "topic": (trigger or {}).get("topic")},
    }


def _memory_block(state: WakeState) -> dict[str, Any]:
    """Pinned into every stage, outside anything that can be evicted."""
    return {
        "thesis": state.memory.get("thesis"),
        "user_preferences": state.memory.get("preferences"),
        # Whole statements, never truncated into a summary: what the user's right swipes taught.
        "learned_from_trades": [t["text"] for t in (state.memory.get("learned") or [])[-20:]],
        "nodes": [
            {"label": n["label"], "kind": n["kind"], "weight": n.get("weight"), "summary": (n.get("summary") or "")[:200]}
            for n in (state.memory.get("nodes") or [])[:24]
        ],
    }


def shortlist(state: WakeState, held: set[str]) -> list[dict[str, Any]]:
    """A filter only: dead markets out (recorded), every live one forward, best first."""
    live = []
    for cid, m in state.markets.rows.items():
        if cid in held:
            state.dropped.append({"market": m["question"][:80], "reason": "already held"})
            continue
        if not gamma.tradable(m):
            continue
        boost = 2.0 if state.markets.found_by.get(cid, "").startswith(("find_markets", "snapshot")) else 1.0
        live.append((boost + (m.get("volume_24h") or 0) ** 0.25 / 10, m))
    live.sort(key=lambda x: -x[0])
    return [m for _, m in live]


async def load_context(state: WakeState, event: dict[str, Any], trigger: dict[str, Any] | None) -> None:
    state.context_passes += 1
    if not state.budget.can_gather():
        state.log("load_context", skipped=state.budget.exhausted_reason())
        return
    user = {
        "event": _event_block(event, trigger),
        "memory": _memory_block(state),
        "missing": state.request or "First pass: discover every market this news could move.",
        "already_gathered": tools.evidence_index(state),
        "markets_known": len(state.markets.rows),
        "tool_budget_left": state.budget.max_tool_calls - state.budget.tool_calls,
    }
    plan = await _llm(state, system=PLANNER + "\n\nTOOLS\n" + tools.catalog_text(), user=json.dumps(user, ensure_ascii=False, default=str),
                      schema=_plan_schema(), name="research_planner")
    calls = tools.repair(state, plan.get("calls") or [])
    if calls:
        await tools.execute(state, calls)
        # Follow-ups the planner could not name yet: snapshot the busiest newly discovered markets.
        if not any(c["tool"] == "market_snapshot" for c in calls) and state.budget.can_gather():
            fresh = shortlist(state, set())[:4]
            follow = tools.repair(state, [{"tool": "market_snapshot", "args": {"condition_id": m["condition_id"]}} for m in fresh])
            if follow:
                await tools.execute(state, follow)
    state.log("load_context", planned=len(plan.get("calls") or []), ran=len(calls), request=state.request)
    state.request = None


async def run(event: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """One news wake. Returns (cards, audit)."""
    user_id = event["user_id"]
    agent = await db().one("agents", [("user_id", eq(user_id))])
    if not agent:
        return [], {"wake": "news", "skipped": "no agent"}
    trigger = await db().one("triggers", [("id", eq(event["trigger_id"]))]) if event.get("trigger_id") else None
    state = WakeState(kind="news", user_id=user_id, agent=agent, memory=await memory.snapshot(user_id))
    held_rows = await db().select("positions", [("user_id", eq(user_id)), ("status", in_(["pending", "open", "closing"]))], columns="condition_id")
    held = {r["condition_id"] for r in held_rows}

    seeded = await tools.seed_discovery(state, event, trigger)
    state.log("seed", markets=seeded)
    await load_context(state, event, trigger)

    reasoning: dict[str, Any] = {}
    decision: dict[str, Any] = {}
    context_requests = 0
    stage = "reason"
    while True:
        if stage == "reason":
            state.reason_laps += 1
            short = shortlist(state, held)
            if not short:
                decision = {"act": "skip", "skip_reason": "No live markets were found for this story.", "picks": []}
                break
            lines, keyed = matcher.candidate_lines(short[:SHORTLIST_FOR_REASONING])
            by_key = {k: m["condition_id"] for k, m in keyed.items()}
            user = {
                "event": _event_block(event, trigger),
                "memory": _memory_block(state),
                "evidence": tools.evidence_window(state),
                "budget_note": state.budget.exhausted_reason() or f"{MAX_CONTEXT_REQUESTS - context_requests} context requests left",
                "now": datetime.now(timezone.utc).isoformat(),
            }
            text = json.dumps(user, ensure_ascii=False, default=str) + "\n\nLIVE MARKET SHORTLIST (key | condition_id)\n" + "\n".join(
                f"{line}  cid={by_key[line[1:line.index(']')]]}" for line in lines.splitlines()
            )
            reasoning = await _llm(state, system=REASONER, user=text, schema=_reason_schema(), name="research_reasoner")
            state.log("reasoning", route=reasoning.get("route"), top=len(reasoning.get("top_markets") or []))
            if (
                reasoning.get("route") == "request_context"
                and context_requests < MAX_CONTEXT_REQUESTS
                and state.budget.can_gather()
            ):
                context_requests += 1
                state.request = str(reasoning.get("context_request") or "")[:400]
                await load_context(state, event, trigger)
                continue
            stage = "decide"

        if stage == "decide":
            if not state.budget.can_call_llm():
                decision = {"act": "skip", "skip_reason": "Wake budget spent before a decision.", "picks": []}
                break
            tops = [t for t in reasoning.get("top_markets") or [] if t.get("condition_id") in state.markets.rows][:TOP_FOR_DECISION]
            if not tops:
                decision = {"act": "skip", "skip_reason": str(reasoning.get("narrative") or "Nothing this news moves.")[:400], "picks": []}
                break
            fresh = await gamma.markets_by_conditions([t["condition_id"] for t in tops])
            for cid, m in fresh.items():
                state.markets.record(m, "refresh")
            lines, keyed = matcher.candidate_lines([state.markets.rows[t["condition_id"]] for t in tops])
            forced = state.budget.exhausted_reason()
            user = {
                "event": _event_block(event, trigger),
                "memory": _memory_block(state),
                "your_reasoning": reasoning,
                "evidence": tools.evidence_window(state, max_chars=9000),
                "constraints": f"BUDGET: {forced}. You must enter or skip now." if forced else "act=gather/reason allowed",
            }
            cids = {k: m["condition_id"] for k, m in keyed.items()}
            text = json.dumps(user, ensure_ascii=False, default=str) + "\n\nTOP MARKETS (fresh prices)\n" + "\n".join(
                f"{line}  cid={cids[line[1:line.index(']')]]}" for line in lines.splitlines()
            )
            decision = await _llm(state, system=DECIDER, user=text, schema=_decision_schema(), name="research_decider")
            act = decision.get("act")
            state.log("decision", act=act, picks=len(decision.get("picks") or []))
            if act == "gather" and not forced and context_requests < MAX_CONTEXT_REQUESTS:
                context_requests += 1
                state.request = str(decision.get("question") or "")[:400]
                await load_context(state, event, trigger)
                stage = "reason"
                continue
            if act == "reason" and not forced and state.reason_laps < MAX_REASON_LAPS:
                stage = "reason"
                continue
            break

    picks = [p for p in decision.get("picks") or [] if p.get("condition_id") in state.markets.rows]
    if decision.get("act") not in {"enter", "gather", "reason"} or not picks:
        reason = str(decision.get("skip_reason") or reasoning.get("narrative") or "The agent found no market this news moves.")[:400]
        await db().update("events", {"no_match_reason": reason}, [("id", eq(event["id"]))])
        state.log("commit", entered=0, reason=reason)
        return [], state.audit()
    pairs = [(p, state.markets.rows[p["condition_id"]]) for p in picks[: matcher.MAX_PICKS + 2]]
    audit = state.audit()
    cards = await matcher.commit_picks(event, agent, pairs, event_read=decision.get("event_read") or reasoning.get("narrative"), audit=audit)
    state.log("commit", entered=len(cards))
    return cards, state.audit()
