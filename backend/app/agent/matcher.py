"""Event -> 3-4 market suggestions (cards).

Deterministic retrieval finds candidate markets (Gamma search on the event's
distinctive words + the trigger topic's busiest markets). One gpt-6-sol call
reads the event, the agent's memory and the candidates' live prices and price
moves, and proposes trades. Code validates every number before a card exists.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from datetime import datetime, timezone
from typing import Any

from app import llm
from app.agent import memory
from app.config import get_settings
from app.db import db, eq
from app.hedera import reasoning_sha256
from app.polymarket import clob, gamma, smart_money
from app.polymarket.umbrella import is_excluded_event
from app.store import get_agent

logger = logging.getLogger(__name__)

MAX_CANDIDATES = 28
MAX_PER_EVENT = 2
MAX_PICKS = 4

STOP = frozenset(
    "a an and are as at be by for from has have in is it its of on or says said that the this to was were will with after "
    "over amid new news report reports latest breaking update live us u.s. what why how who".split()
)

SYSTEM = """You are a Polymarket trading agent. One of your news triggers just fired. Decide which live
markets this news moves and propose concrete trades your user approves with a swipe.

You get the event, your memory (thesis, the user's learned preferences, weighted knowledge nodes) and
candidate markets with live prices and 1h/1d/1w price changes.

The event drives the trade; memory is loose context. Judge each candidate on how this news moves it,
whether or not it touches your memory, thesis or the user's topics. A market the news clearly moves is
a valid pick even when memory never mentions it (leave memory_refs empty then). Use memory to add
context, break ties between similar picks and size confidence, never as a filter. Learned preferences
nudge ranking and style; they do not veto a strong news-driven trade.

For each pick:
- relevance 0-1: how directly the news bears on how this market resolves.
- confidence 0-1: probability the trade reaches its target before the stop or the time limit.
- priced_in: compare the news with recent price moves. A sharp 1h move toward the news means it is
  partially or fully priced; no move yet is the opportunity.
- outcome: the side to buy, exactly as listed ("Yes"/"No" or the outcome label).
- agent_entry: the price you would pay for that outcome: at or slightly below its ask, never above ask+0.02.
- target_price (take profit) and stop_loss: realistic for the holding period; the target should be
  reachable on this news; the stop is where your read is proven wrong. stop < entry < target, all in (0,1).
- time_limit_hours: exit after this long regardless (6-720), and before the market closes.
- quote: one punchy first-person line for the card (<= 140 chars), e.g.
  "Talks just collapsed again. I'm buying No on the ceasefire holding through December at 21¢."
- rationale: 2-4 sentences: the causal chain from this news to the outcome, why the price has not fully
  moved, what would invalidate the trade.
- evidence: 2-4 short facts, mainly from the event. memory_refs: memory labels you used (may be empty).
- tags: 2-5 entity/topic tags; reuse memory labels when they fit.

Pick 3-4 markets when the candidates allow, ranked by relevance x confidence, diversified across
events and sides when sensible. Pick fewer (even zero) only when candidates are unrelated to the news."""


def _schema() -> dict[str, Any]:
    pick = llm.obj(
        {
            "candidate": llm.string("candidate key, e.g. c3"),
            "outcome": llm.string("exact outcome label"),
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
            "memory_refs": llm.arr(llm.string()),
            "tags": llm.arr(llm.string()),
        }
    )
    return llm.obj({"event_read": llm.string(), "picks": llm.arr(pick), "no_trade_reason": llm.string()})


def distinctive_query(text: str, max_words: int = 5) -> str:
    words: list[str] = []
    for word in re.findall(r"[A-Za-z0-9][A-Za-z0-9'.\-]+", text or ""):
        low = word.lower().strip(".'")
        if low in STOP or len(low) < 3 or low in (w.lower() for w in words):
            continue
        words.append(word.strip(".'"))
        if len(words) >= max_words:
            break
    return " ".join(words)


def entity_queries(text: str) -> list[str]:
    """Capitalized runs ("Strait of Hormuz", "Benjamin Netanyahu") make the best search terms."""
    runs = re.findall(r"\b([A-Z][a-zA-Z]+(?:\s+(?:of|the|al|bin)?\s*[A-Z][a-zA-Z]+)*)", text or "")
    out: list[str] = []
    for run in runs:
        run = run.strip()
        if run.lower() in STOP or len(run) < 4 or run in out:
            continue
        out.append(run)
    return out[:3]


def _keywords(trigger: dict[str, Any] | None) -> list[str]:
    out: list[str] = []
    for group in ((trigger or {}).get("form") or {}).get("condition_groups") or []:
        for item in group.get("items") or []:
            if item.get("type") == "keyword":
                out.extend(item.get("keywords") or [])
    return out


async def find_candidates(event: dict[str, Any], trigger: dict[str, Any] | None) -> list[dict[str, Any]]:
    text = f"{event.get('headline') or ''}. {event.get('summary') or ''}"
    lowered = text.lower()
    queries: list[str] = []
    for q in [distinctive_query(event.get("headline") or ""), *entity_queries(text)]:
        if q and q.lower() not in (x.lower() for x in queries):
            queries.append(q)
    hits = [k for k in _keywords(trigger) if k.lower() in lowered][:2]
    queries.extend(h for h in hits if h.lower() not in (x.lower() for x in queries))
    if trigger and trigger.get("topic"):
        queries.append(str(trigger["topic"]))
    queries = queries[:5]

    async def search(q: str) -> list[dict[str, Any]]:
        try:
            return await gamma.search_events(q, limit=6)
        except Exception:  # noqa: BLE001
            return []

    results = await asyncio.gather(*(search(q) for q in queries))
    scored: dict[str, tuple[float, dict[str, Any]]] = {}
    per_event: dict[str, int] = {}

    def consider(market: dict[str, Any], boost: float) -> None:
        if not gamma.tradable(market):
            return
        event_key = str(market.get("event_slug") or market["condition_id"])
        if per_event.get(event_key, 0) >= MAX_PER_EVENT and market["condition_id"] not in scored:
            return
        score = boost + math.log10(1 + (market.get("volume_24h") or 0)) / 2
        previous = scored.get(market["condition_id"])
        if previous is None:
            per_event[event_key] = per_event.get(event_key, 0) + 1
            scored[market["condition_id"]] = (score, market)
        elif score > previous[0]:
            scored[market["condition_id"]] = (score, market)

    for rank, events in enumerate(results):
        boost = 3.0 - rank * 0.4
        for ev in events:
            if is_excluded_event(ev):
                continue
            for market in sorted(gamma.markets_of([ev]), key=lambda m: -(m.get("volume_24h") or 0)):
                consider(market, boost)
    for tag in (trigger or {}).get("topic_tags") or []:
        slug = re.sub(r"[^a-z0-9]+", "-", str(tag).lower()).strip("-")
        if not slug:
            continue
        try:
            events = await gamma.list_events(tag_slug=slug, limit=40)
        except Exception:  # noqa: BLE001
            continue
        for ev in events[:15]:
            if not is_excluded_event(ev):
                for market in sorted(gamma.markets_of([ev]), key=lambda m: -(m.get("volume_24h") or 0))[:2]:
                    consider(market, 1.0)
    ranked = sorted(scored.values(), key=lambda x: -x[0])
    return [m for _, m in ranked[:MAX_CANDIDATES]]


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:+.1f}pt"


def candidate_lines(candidates: list[dict[str, Any]]) -> tuple[str, dict[str, dict[str, Any]]]:
    keyed: dict[str, dict[str, Any]] = {}
    lines = []
    for i, m in enumerate(candidates, 1):
        key = f"c{i}"
        keyed[key] = m
        bid, ask = m.get("best_bid"), m.get("best_ask")
        outcome_bits = []
        for idx, name in enumerate(m["outcomes"]):
            price = m["prices"][idx] if idx < len(m["prices"]) else None
            if idx == 0 and bid is not None and ask is not None:
                o_bid, o_ask = bid, ask
            elif idx == 1 and bid is not None and ask is not None and len(m["outcomes"]) == 2:
                o_bid, o_ask = round(1 - ask, 4), round(1 - bid, 4)
            else:
                o_bid = o_ask = None
            quote = f" bid {o_bid:.3f}/ask {o_ask:.3f}" if o_bid is not None and o_ask is not None else ""
            outcome_bits.append(f"{name} {price if price is not None else '?'}{quote}")
        end = str(m.get("end_date") or "")[:10] or "n/a"
        lines.append(
            f"[{key}] {m.get('event_title') or ''} | {m['question']} | "
            + " · ".join(outcome_bits)
            + f" | Δ1h {_pct(m.get('change_1h'))} Δ1d {_pct(m.get('change_1d'))} Δ1w {_pct(m.get('change_1w'))}"
            + f" (Yes side) | vol24h ${(m.get('volume_24h') or 0):,.0f} | liq ${(m.get('liquidity') or 0):,.0f} | ends {end}"
        )
    return "\n".join(lines), keyed


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _tick_round(value: float, tick: float) -> float:
    decimals = max(2, len(f"{tick:.6f}".rstrip("0").split(".")[-1]))
    return round(round(value / tick) * tick, decimals)


def stake_for(confidence: float, base: float, cap: float) -> float:
    return round(_clamp(base * (0.6 + 0.8 * _clamp(confidence, 0, 1)), 1.0, cap), 2)


def validate_pick(
    pick: dict[str, Any],
    market: dict[str, Any],
    *,
    ask: float | None,
    base_stake: float,
    max_stake: float,
) -> dict[str, Any] | None:
    """Normalize one LLM pick into card numbers, or drop it."""
    outcomes = [o.lower() for o in market["outcomes"]]
    wanted = str(pick.get("outcome") or "").strip().lower()
    if wanted not in outcomes:
        return None
    idx = outcomes.index(wanted)
    tick = float(market.get("tick_size") or 0.01)
    lo, hi = tick, 1 - tick
    entry = float(pick.get("agent_entry") or 0)
    if ask is not None:
        entry = min(entry, ask + 0.02) if entry > 0 else ask
    entry = _tick_round(_clamp(entry, lo, hi), tick)
    target = float(pick.get("target_price") or 0)
    stop = float(pick.get("stop_loss") or 0)
    if not entry < target <= hi:
        target = entry + max(0.05, (1 - entry) * 0.3)
    if not lo <= stop < entry:
        stop = entry - max(0.05, entry * 0.3)
    target = _tick_round(_clamp(target, entry + tick, hi), tick)
    stop = _tick_round(_clamp(stop, lo, entry - tick), tick)
    if not stop < entry < target:
        return None
    hours = int(_clamp(int(pick.get("time_limit_hours") or 72), 6, 720))
    end = market.get("end_date")
    if end:
        try:
            left = (datetime.fromisoformat(str(end).replace("Z", "+00:00")) - datetime.now(timezone.utc)).total_seconds() / 3600
            if left > 2:
                hours = int(min(hours, max(1, left - 1)))
        except ValueError:
            pass
    confidence = round(_clamp(float(pick.get("confidence") or 0), 0, 1), 2)
    return {
        "outcome": market["outcomes"][idx],
        "outcome_index": idx,
        "token_id": market["token_ids"][idx],
        "agent_entry": entry,
        "target_price": target,
        "stop_loss": stop,
        "time_limit_hours": hours,
        "confidence": confidence,
        "relevance": round(_clamp(float(pick.get("relevance") or 0), 0, 1), 2),
        "stake_usd": stake_for(confidence, base_stake, max_stake),
    }


async def match_event(event: dict[str, Any]) -> list[dict[str, Any]]:
    """Run the agent on one event; returns the inserted cards (possibly empty)."""
    user_id = event["user_id"]
    agent = await get_agent(user_id)
    if not agent:
        return []
    trigger = await db().one("triggers", [("id", eq(event["trigger_id"]))]) if event.get("trigger_id") else None
    candidates = await find_candidates(event, trigger)
    if not candidates:
        await db().update("events", {"no_match_reason": "No live markets matched this story."}, [("id", eq(event["id"]))])
        return []
    lines, keyed = candidate_lines(candidates)
    mem = await memory.context_for(user_id)
    prompt = {
        "event": {
            "headline": event.get("headline"),
            "summary": event.get("summary"),
            "source": event.get("news_source"),
            "url": event.get("url"),
            "received_at": event.get("received_at"),
            "trigger": {"name": (trigger or {}).get("name"), "topic": (trigger or {}).get("topic"), "thesis": (trigger or {}).get("thesis_text")},
        },
        "agent": {"thesis": mem["thesis"], "user_preferences": mem["preferences"], "memory": mem["memory"]},
        "now": datetime.now(timezone.utc).isoformat(),
    }
    result = await llm.complete_json(
        system=SYSTEM,
        user=json.dumps(prompt, ensure_ascii=False) + "\n\nCANDIDATE MARKETS\n" + lines,
        schema=_schema(),
        name="market_matcher",
    )
    picks = [p for p in result.get("picks") or [] if p.get("candidate") in keyed][: MAX_PICKS + 2]
    if not picks:
        reason = str(result.get("no_trade_reason") or "The agent found no market this news moves.")[:400]
        await db().update("events", {"no_match_reason": reason}, [("id", eq(event["id"]))])
        return []
    return await commit_picks(event, agent, [(p, keyed[p["candidate"]]) for p in picks], event_read=result.get("event_read"))


def stake_multiplier(memory_hops: int | None) -> float:
    """Harness policy: outside-memory trades keep their stake; deep memory hops are discounted."""
    if memory_hops is None or memory_hops <= 1:
        return 1.0
    return 0.75 if memory_hops == 2 else 0.5


async def commit_picks(
    event: dict[str, Any],
    agent: dict[str, Any],
    pairs: list[tuple[dict[str, Any], dict[str, Any]]],
    *,
    event_read: str | None,
    audit: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Commit: code checks every number, sizes the stake from fresh books and inserts the cards.

    The model never writes a card directly; a pick that fails validation is dropped.
    """
    user_id = event["user_id"]
    token_ids = []
    for p, market in pairs:
        names = [o.lower() for o in market["outcomes"]]
        wanted = str(p.get("outcome") or "").lower()
        if wanted in names:
            token_ids.append(market["token_ids"][names.index(wanted)])
    try:
        books = await clob.books(token_ids)
    except Exception:  # noqa: BLE001
        books = {}

    s = get_settings()
    base_stake = float(agent.get("stake_usd") or s.default_stake_usd)
    max_stake = min(float(agent.get("max_stake_usd") or s.max_stake_usd), s.max_stake_usd)
    drafts: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    seen: set[tuple[str, str]] = set()
    for p, market in pairs:
        names = [o.lower() for o in market["outcomes"]]
        wanted = str(p.get("outcome") or "").lower()
        token = market["token_ids"][names.index(wanted)] if wanted in names else None
        book = books.get(token) if token else None
        numbers = validate_pick(p, market, ask=book.best_ask if book else None, base_stake=base_stake, max_stake=max_stake)
        if not numbers or (market["condition_id"], numbers["outcome"]) in seen:
            continue
        hops = p.get("memory_hops")
        hops = int(hops) if isinstance(hops, (int, float)) and hops >= 0 else None
        mult = stake_multiplier(hops) if p.get("in_memory") else 1.0
        numbers["stake_usd"] = round(max(1.0, numbers["stake_usd"] * mult), 2)
        seen.add((market["condition_id"], numbers["outcome"]))
        drafts.append((p, market, {**numbers, "price_at_suggest": book.best_ask if book else None, "stake_multiplier": mult}))
        if len(drafts) >= MAX_PICKS:
            break
    drafts.sort(key=lambda d: -(d[2]["relevance"] * d[2]["confidence"]))

    sms = await asyncio.gather(*(smart_money.smart_money(m["condition_id"], m["outcomes"]) for _, m, _ in drafts))
    rows = []
    for rank, ((pick, market, numbers), sm) in enumerate(zip(drafts, sms)):
        reasoning = {
            "schema": "conduence.reasoning.v2",
            "agent_id": agent["id"],
            "model": s.llm_model,
            "reasoning_effort": s.llm_reasoning_effort,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "event": {
                "id": event["id"],
                "headline": event.get("headline"),
                "source": event.get("news_source"),
                "url": event.get("url"),
                "received_at": event.get("received_at"),
            },
            "event_read": event_read,
            "market": {
                "condition_id": market["condition_id"],
                "question": market["question"],
                "outcome": numbers["outcome"],
                "token_id": numbers["token_id"],
            },
            "decision": {
                k: numbers[k]
                for k in ("agent_entry", "target_price", "stop_loss", "time_limit_hours", "stake_usd", "confidence", "relevance")
            }
            | {"priced_in": pick.get("priced_in"), "price_at_suggest": numbers.get("price_at_suggest")},
            "quote": pick.get("quote"),
            "rationale": pick.get("rationale"),
            "evidence": pick.get("evidence") or [],
            "memory": {
                "in_memory": bool(pick.get("in_memory")),
                "memory_refs": pick.get("memory_refs") or [],
                "memory_hops": pick.get("memory_hops"),
                "stake_multiplier": numbers["stake_multiplier"],
            },
            "market_snapshot": {
                k: market.get(k) for k in ("best_bid", "best_ask", "change_1h", "change_1d", "change_1w", "volume_24h", "liquidity")
            },
            "smart_money": {"summary": sm.get("summary"), "lean": sm.get("lean"), "lean_strength": sm.get("lean_strength")},
        }
        if audit:
            reasoning["harness"] = audit
        rows.append(
            {
                "event_id": event["id"],
                "user_id": user_id,
                "agent_id": agent["id"],
                "rank": rank,
                "condition_id": market["condition_id"],
                "market_id": market.get("market_id"),
                "market_slug": market.get("slug"),
                "event_slug": market.get("event_slug"),
                "title": market["question"][:300],
                "outcome": numbers["outcome"],
                "token_id": numbers["token_id"],
                "outcome_index": numbers["outcome_index"],
                "image": market.get("image"),
                "end_date": market.get("end_date"),
                "tick_size": market.get("tick_size"),
                "min_size": market.get("min_size"),
                "neg_risk": market.get("neg_risk"),
                "agent_entry": numbers["agent_entry"],
                "price_at_suggest": numbers.get("price_at_suggest"),
                "target_price": numbers["target_price"],
                "stop_loss": numbers["stop_loss"],
                "time_limit_hours": numbers["time_limit_hours"],
                "stake_usd": numbers["stake_usd"],
                "confidence": numbers["confidence"],
                "relevance": numbers["relevance"],
                "quote": str(pick.get("quote") or "")[:200],
                "rationale": str(pick.get("rationale") or "")[:1500],
                "tags": [str(t)[:60] for t in (pick.get("tags") or [])][:6],
                "smart_money": sm,
                "reasoning": reasoning,
                "reasoning_sha256": reasoning_sha256(reasoning),
                "hcs_status": "pending" if s.hedera_ready else "unconfigured",
            }
        )
    if not rows:
        await db().update("events", {"no_match_reason": "Suggestions failed validation."}, [("id", eq(event["id"]))])
        return []
    return await db().insert("cards", rows)
