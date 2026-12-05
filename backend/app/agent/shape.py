"""Shape: the backend model that turns a right swipe into memory.

Modelled on Conduence's Shape mode memory distiller (``chat/shape/memory_distiller``):
one model call distills one input into a short *delta* memory statement, or skips it
when it carries nothing durable. Here the input is a trade the user took (a right swipe
that was confirmed): the card's reasoning and decision, plus the user's own numbers
when they changed the agent's.

Where it goes: Zep, the memory layer the main orchestrator-worker reads. The delta is
written in the user's first person to the agent's memory thread with
``metadata.source = "teaching"``, so the worker pins it into every stage of every wake
and Zep extracts it as the user's STANCE on that market/entity.

Every trade also refreshes the user's *preference profile*: one model call over their
recent trades ("short-dated geopolitics, buys No on escalation, entries under 30c,
tight stops"). It is written to Zep as a teaching (newest wins) and into the agent's
mandate, so both the research and book workers trade toward what the user actually takes.

Passes never reach memory. Without ZEP_API_KEY (local mode) the delta is merged into
the Supabase memory graph instead.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any

from app import llm, zep_memory
from app.agent import memory
from app.config import get_settings
from app.db import db, eq, in_
from app.store import agent_run, get_agent, notify

logger = logging.getLogger(__name__)

KINDS = ["topic", "entity", "thesis", "signal"]
TRADE_DELTA = 0.15
MAX_TEACHINGS = 8
MAX_STATEMENT_CHARS = 400
MAX_RELATED = 3

SYSTEM = """You distill one trade a user just took into a delta memory statement for their memory graph.

The user swiped right on a Polymarket card: they agreed with the agent and took the trade. You get the
card's reasoning and decision (the news, the agent's read, the market, the side, prices and exits) and,
when they changed them, the user's own numbers. You also get the labels already in the user's memory.

Extract:
- topic: the main topic of the card in a few words, the crisp of what the market is about
  ("US-Iran nuclear deal", "Fed December cut", "Bitcoin $150k"). Reuse an existing memory label EXACTLY
  when the card is about that topic; create a new label only when none fits.
- kind: topic (a storyline or market theme), entity (a person, country, company or institution),
  thesis (a causal claim), signal (a leading indicator).
- statement: ONE short sentence (two max), in the USER'S FIRST PERSON, of what taking this trade says about
  their view: the side and the reason, with a time horizon when the decision has one. Store only this delta.
  Good: "I took No on a US-Iran deal by March at 70c after talks resumed via Oman; I expect them to stall."
  Good: "I back a December Fed cut on soft jobs data, with a tight stop at 40c."
- related: up to 3 existing memory labels this topic belongs with (empty when none).
- memory_worthy: false only when the card carries nothing durable (no reasoning, or an incoherent card).

Rules (from Shape):
- Do not restate the user's thesis or rebuild the market's whole context. One delta, tight.
- Never add facts, numbers or opinions that are not in the reasoning, decision or user's numbers.
- Keep conditions and horizons ("by March", "unless talks collapse"). A trade is a view, not a fact:
  never write the expected outcome as if it already happened.
- When the user tightened the stop, lowered the target or cut the stake, say so briefly: it is part of
  their view.
- First person ("I took", "I expect"), never "the user"; no hedging filler like "I think"."""


PREF_SYSTEM = """You maintain a trader's preference profile from the trades they actually took (right swipes on
Polymarket cards their agent suggested). You get their recent trades, newest first, and their previous profile.

Write what the trades show they like, so their agent can suggest more of it:
- preferences: 3-6 short bullet lines ("- ..."): market themes and entities they keep taking, the side they
  lean (Yes/No, contrarian or momentum), price zones they enter at, horizons (days vs months), how they set
  stops/targets and stakes (note when they tighten or loosen the agent's numbers), and confidence levels they act on.
- statement: the same profile as 2-4 sentences in the trader's FIRST PERSON ("I mostly take ...").
Only claim patterns at least two trades support; with one trade, describe that trade's traits plainly.
Never invent markets, numbers or reasons that are not in the trades."""


def _schema() -> dict[str, Any]:
    return llm.obj(
        {
            "memory_worthy": llm.boolean(),
            "topic": llm.string("<= 60 chars"),
            "kind": llm.string(enum=KINDS),
            "statement": llm.string("one short sentence, two max"),
            "related": llm.arr(llm.string(), f"0-{MAX_RELATED} existing labels"),
        }
    )


def card_view(card: dict[str, Any], position: dict[str, Any] | None) -> dict[str, Any]:
    """The card's reasoning and decision, plus the user's numbers when they differ."""
    r = card.get("reasoning") or {}
    decision = r.get("decision") or {
        k: card.get(k) for k in ("agent_entry", "target_price", "stop_loss", "time_limit_hours", "stake_usd", "confidence")
    }
    view: dict[str, Any] = {
        "news": (r.get("event") or {}).get("headline"),
        "agent_read": r.get("event_read"),
        "market": card.get("title") or (r.get("market") or {}).get("question"),
        "side": card.get("outcome"),
        "decision": decision,
        "rationale": card.get("rationale") or r.get("rationale"),
        "evidence": (r.get("evidence") or [])[:4],
        "tags": card.get("tags") or [],
    }
    if position:
        mine = {k: position.get(k) for k in ("entry_price", "target_price", "stop_loss", "time_limit_hours", "stake_usd")}
        changed = {
            k: v for k, v in mine.items()
            if v is not None and decision.get({"entry_price": "agent_entry"}.get(k, k)) is not None
            and abs(float(v) - float(decision[{"entry_price": "agent_entry"}.get(k, k)])) > 1e-6
        }
        if changed:
            view["user_changed"] = changed
    return view


def fallback(card: dict[str, Any]) -> dict[str, Any] | None:
    """Fail-open when the model is unavailable: a plain, factual delta from the card itself."""
    title = str(card.get("title") or "").strip()
    if not title:
        return None
    tags = [t for t in card.get("tags") or [] if str(t).strip()]
    entry = card.get("agent_entry")
    price = f" at {float(entry) * 100:.0f}c" if entry else ""
    return {
        "memory_worthy": True,
        "topic": str(tags[0] if tags else title)[:60],
        "kind": "topic",
        "statement": f"I took {card.get('outcome')} on \"{title[:140]}\"{price}.",
        "related": [],
    }


async def distill(card: dict[str, Any], position: dict[str, Any] | None, labels: list[str]) -> dict[str, Any] | None:
    """Return {topic, kind, statement, related} to merge, or None to skip."""
    if not card.get("title"):
        return None
    payload = {"trade": card_view(card, position), "existing_memory_labels": labels[:80]}
    try:
        out = await llm.complete_json(
            system=SYSTEM, user=json.dumps(payload, ensure_ascii=False, default=str), schema=_schema(), name="shape_trade_memory"
        )
    except Exception as exc:  # noqa: BLE001 - keep the trade as memory, Shape-style fail-open
        logger.warning("shape distiller failed, using the card itself: %s", exc)
        return fallback(card)
    if out.get("memory_worthy") is False:
        return None
    topic = " ".join(str(out.get("topic") or "").split())[:60]
    statement = " ".join(str(out.get("statement") or "").split())
    if not topic or not statement or len(statement) > MAX_STATEMENT_CHARS:
        return fallback(card)
    return {
        "topic": topic,
        "kind": out.get("kind") if out.get("kind") in KINDS else "topic",
        "statement": statement,
        "related": [str(x) for x in out.get("related") or []][:MAX_RELATED],
    }


async def merge(user_id: str, card: dict[str, Any], delta: dict[str, Any]) -> dict[str, Any]:
    """Update the user's existing memory with one delta. Returns what changed."""
    nodes = await db().select("memory_nodes", [("user_id", eq(user_id)), ("limit", "800")], columns="id,label,kind,weight,meta")
    by_label = {}
    for n in nodes:
        by_label.setdefault(n["label"].lower(), n)
    teaching = {"text": delta["statement"], "card_id": card.get("id"), "at": datetime.now(timezone.utc).isoformat()}
    node = by_label.get(delta["topic"].lower())
    if node:
        meta = dict(node.get("meta") or {})
        if card.get("id") and any(t.get("card_id") == card.get("id") for t in meta.get("teachings") or []):
            return {"node": node["label"], "created": False, "skipped": "already learned from this card"}
        meta["teachings"] = [*(meta.get("teachings") or []), teaching][-MAX_TEACHINGS:]
        meta["trades"] = int(meta.get("trades") or 0) + 1
        weight = max(memory.MIN_WEIGHT, min(memory.MAX_WEIGHT, float(node["weight"]) + TRADE_DELTA))
        await db().update("memory_nodes", {"weight": weight, "meta": meta}, [("id", eq(node["id"]))])
        created = False
    else:
        rows = await db().insert(
            "memory_nodes",
            {
                "user_id": user_id,
                "kind": delta["kind"],
                "label": delta["topic"],
                "summary": delta["statement"],
                "weight": 1.0 + TRADE_DELTA,
                "meta": {"origin": "shape_trade", "trades": 1, "teachings": [teaching]},
            },
            upsert=True,
            on_conflict="user_id,kind,label",
        )
        node = rows[0] if rows else None
        created = True
    links = 0
    if node:
        edges = []
        for label in delta["related"]:
            other = by_label.get(label.lower())
            if other and other["id"] != node["id"]:
                edges.append({"user_id": user_id, "src": node["id"], "dst": other["id"], "relation": "correlates_with",
                              "rationale": f"Linked by a trade on: {str(card.get('title') or '')[:200]}", "weight": 0.5})
        if edges:
            await db().insert("memory_edges", edges, upsert=True, on_conflict="user_id,src,dst,relation")
            links = len(edges)
    return {"node": delta["topic"], "created": created, "links": links}


PREF_TRADES = 15


def _pref_schema() -> dict[str, Any]:
    return llm.obj({"preferences": llm.string("3-6 bullet lines"), "statement": llm.string("2-4 first-person sentences")})


async def _recent_trades(user_id: str) -> list[dict[str, Any]]:
    swipes = await db().select(
        "swipes", [("user_id", eq(user_id)), ("direction", "eq.right"), ("order", "created_at.desc"),
                   ("limit", str(PREF_TRADES))], columns="card_id,position_id,created_at")
    card_ids = [s["card_id"] for s in swipes]
    pos_ids = [s["position_id"] for s in swipes if s.get("position_id")]
    cards = {c["id"]: c for c in await db().select("cards", [("id", in_(card_ids))])} if card_ids else {}
    positions = {p["id"]: p for p in await db().select("positions", [("id", in_(pos_ids))])} if pos_ids else {}
    out = []
    for sw in swipes:
        card = cards.get(sw["card_id"])
        if not card:
            continue
        view = card_view(card, positions.get(sw.get("position_id")))
        view["taken_at"] = sw["created_at"]
        view["end_date"] = card.get("end_date")
        out.append(view)
    return out


async def learn_preferences(user_id: str) -> str | None:
    """Re-distill what the user's right swipes show they like; write it to Zep and the agent."""
    agent = await get_agent(user_id)
    trades = await _recent_trades(user_id)
    if not agent or not trades:
        return None
    async with agent_run(user_id, "shape_preferences", None) as run:
        out = await llm.complete_json(
            system=PREF_SYSTEM,
            user=json.dumps({"previous_profile": agent.get("preferences") or "", "recent_trades": trades},
                            ensure_ascii=False, default=str),
            schema=_pref_schema(),
            name="shape_preferences",
        )
        prefs = str(out.get("preferences") or "").strip()[:1500]
        statement = " ".join(str(out.get("statement") or "").split())
        if not prefs:
            run["summary"] = "no profile"
            return None
        await db().update("agents", {"preferences": prefs, "swipes_since_summary": 0}, [("id", eq(agent["id"]))])
        if statement and get_settings().zep_ready and agent.get("zep_thread_id"):
            await zep_memory.teach(agent["zep_thread_id"],
                                   [f"My trading preferences, from my last {len(trades)} trades: {statement}"],
                                   source="teaching", kind="preference")
        run["summary"] = prefs[:200]
    if get_settings().fleet_mode and agent.get("fleet_status") == "provisioned":
        from app.fleet import provision

        await provision.sync(user_id)  # the mandate carries the profile too
    return prefs


_locks: dict[str, asyncio.Lock] = {}


async def learn_from_trade(user_id: str, card_id: str, position_id: str | None) -> dict[str, Any] | None:
    """Right swipe -> Shape -> Zep. One user's trades are learned one at a time."""
    async with _locks.setdefault(user_id, asyncio.Lock()):
        card = await db().one("cards", [("id", eq(card_id))])
        if not card:
            return None
        position = await db().one("positions", [("id", eq(position_id))]) if position_id else None
        agent = await get_agent(user_id)
        to_zep = bool(get_settings().zep_ready and agent and agent.get("zep_thread_id"))
        async with agent_run(user_id, "shape_trade_memory", card_id) as run:
            labels = [n["label"] for n in await db().select(
                "memory_nodes", [("user_id", eq(user_id)), ("order", "weight.desc"), ("limit", "80")], columns="label"
            )]
            delta = await distill(card, position, labels)
            if not delta:
                run["summary"] = "skipped: nothing durable on this card"
                return None
            if to_zep:
                written = await zep_memory.teach(agent["zep_thread_id"], [delta["statement"]], source="teaching", kind="trade")
                result: dict[str, Any] = {"node": delta["topic"], "store": "zep", "messages": written}
            else:
                result = {**await merge(user_id, card, delta), "store": "supabase"}
            run["summary"] = f"{delta['topic']}: {delta['statement']}"[:200]
            run["output"] = {"delta": delta, **result}
        if not result.get("skipped"):
            await notify(user_id, "learned", delta["statement"][:200], f"Memory: {delta['topic']}", {"card_id": card_id})
    try:
        await learn_preferences(user_id)
    except Exception:  # noqa: BLE001 - the trade itself is already learned
        logger.exception("preference refresh failed for %s", user_id)
    return {"delta": delta, **result}
