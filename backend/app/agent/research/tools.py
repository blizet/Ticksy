"""Tool catalog, deterministic plan repair and the executor.

The planner (an LLM) asks for tools; ``repair`` checks the plan before anything
runs, the way Conduence's ``toolplan`` does: allowlisted tools only, real
keyword queries, follow-up tools only on ids an earlier tool returned, no call
repeated within a wake, discovery before follow-ups. None of that is judgement.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any

from app import firecrawl
from app.agent import matcher
from app.config import get_settings
from app.polymarket import clob, gamma, smart_money
from app.polymarket.umbrella import is_excluded_event

from .state import WakeState

logger = logging.getLogger(__name__)

CATALOG: dict[str, str] = {
    "find_markets": "Search live Polymarket events/markets by keywords. args: {query}. Discovery.",
    "tag_markets": "Busiest live markets under a Polymarket tag slug (e.g. 'iran', 'fed-rates'). args: {tag}. Discovery.",
    "market_snapshot": "Order book, 1h/1d/1w moves and 1w price history for a discovered market. args: {condition_id}.",
    "smart_money": "Top-wallet positioning and 24h flow for a discovered market. args: {condition_id}.",
    "search_news": "Fresh news articles (last 24h by default; window: day|week). args: {query, window}.",
    "search_memory": "Search the agent's memory graph (nodes + their causal neighbours). args: {query}.",
}
DISCOVERY = {"find_markets", "tag_markets"}
FOLLOWUP = {"market_snapshot", "smart_money"}
MAX_CALLS_PER_PASS = 10
MAX_FIND_RESULTS = 6


def _clean_query(text: Any, max_words: int = 8) -> str:
    q = str(text or "")
    if re.match(r"https?://", q.strip()):
        return ""
    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9'.\-$%]*", q)
    return " ".join(words[:max_words])


def _key(tool: str, args: dict[str, Any]) -> str:
    return f"{tool}:{json.dumps(args, sort_keys=True).lower()}"


def repair(state: WakeState, calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the runnable subset of the planner's calls, discovery first."""
    allowed = set(CATALOG)
    if not get_settings().firecrawl_api_key:
        allowed.discard("search_news")
    out: list[dict[str, Any]] = []
    for call in calls:
        tool = str(call.get("tool") or "")
        try:
            args = json.loads(call.get("args_json") or "{}") if isinstance(call.get("args_json"), str) else dict(call.get("args") or {})
        except (ValueError, TypeError):
            args = {}
        reason = None
        if tool not in allowed:
            reason = "tool not allowed"
        elif tool in {"find_markets", "search_news", "search_memory"}:
            args = {"query": _clean_query(args.get("query"))} | ({"window": "week" if args.get("window") == "week" else "day"} if tool == "search_news" else {})
            if not args["query"]:
                reason = "query must be keywords"
        elif tool == "tag_markets":
            args = {"tag": re.sub(r"[^a-z0-9]+", "-", str(args.get("tag") or "").lower()).strip("-")[:40]}
            if not args["tag"]:
                reason = "empty tag"
        elif tool in FOLLOWUP:
            cid = str(args.get("condition_id") or "")
            args = {"condition_id": cid}
            if cid not in state.markets.rows:
                reason = "condition_id was not returned by a discovery tool"
        if reason is None and _key(tool, args) in state.done_calls:
            reason = "already called this wake"
        if reason:
            state.dropped.append({"tool": tool, "args": args, "reason": reason})
            continue
        state.done_calls.add(_key(tool, args))
        out.append({"tool": tool, "args": args, "why": str(call.get("why") or "")[:160]})
    out.sort(key=lambda c: 0 if c["tool"] in DISCOVERY else 1)
    room = max(0, state.budget.max_tool_calls - state.budget.tool_calls)
    return out[: min(MAX_CALLS_PER_PASS, room)]


# -- execution -----------------------------------------------------------------

def _register(state: WakeState, events: list[dict[str, Any]], source: str, per_event: int = 3) -> list[str]:
    ids: list[str] = []
    for ev in events:
        if is_excluded_event(ev):
            continue
        for market in sorted(gamma.markets_of([ev]), key=lambda m: -(m.get("volume_24h") or 0))[:per_event]:
            if not gamma.tradable(market):
                state.dropped.append({"market": market["question"][:80], "reason": "not tradable (closed, thin or resolved)"})
                continue
            state.markets.record(market, source)
            ids.append(market["condition_id"])
    return ids


def _brief(market: dict[str, Any]) -> dict[str, Any]:
    return {
        "condition_id": market["condition_id"],
        "question": market["question"],
        "event": market.get("event_title"),
        "prices": dict(zip(market["outcomes"], market.get("prices") or [])),
        "vol24h": round(market.get("volume_24h") or 0),
    }


async def _run(state: WakeState, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    if tool == "find_markets":
        ids = _register(state, await gamma.search_events(args["query"], limit=MAX_FIND_RESULTS), f"find_markets:{args['query']}")
        return {"markets": [_brief(state.markets.rows[i]) for i in ids]}
    if tool == "tag_markets":
        events = (await gamma.list_events(tag_slug=args["tag"], limit=30))[:12]
        ids = _register(state, events, f"tag_markets:{args['tag']}", per_event=2)
        return {"markets": [_brief(state.markets.rows[i]) for i in ids]}
    if tool == "market_snapshot":
        m = state.markets.rows[args["condition_id"]]
        book = await clob.book(m["token_ids"][0], fresh=True)
        history = await clob.price_history(m["token_ids"][0], interval="1w", fidelity=360)
        state.markets.record({**m, "best_bid": book.best_bid, "best_ask": book.best_ask}, "snapshot")
        return {
            "question": m["question"],
            "yes_bid": book.best_bid,
            "yes_ask": book.best_ask,
            "change_1h": m.get("change_1h"),
            "change_1d": m.get("change_1d"),
            "change_1w": m.get("change_1w"),
            "history_1w": [round(p, 3) for _, p in history][-28:],
            "liquidity": m.get("liquidity"),
            "ends": m.get("end_date"),
            "rules": (m.get("description") or "")[:400],
        }
    if tool == "smart_money":
        m = state.markets.rows[args["condition_id"]]
        sm = await smart_money.smart_money(m["condition_id"], m["outcomes"])
        return {"summary": sm.get("summary"), "lean": sm.get("lean"), "lean_strength": sm.get("lean_strength"), "flow_24h": sm.get("flow_24h")}
    if tool == "search_news":
        hits = await firecrawl.search_news(args["query"], limit=4, tbs="qdr:d" if args.get("window") != "week" else "qdr:w", scrape=False)
        return {"articles": [{"title": h["title"], "url": h["url"], "source": h.get("source"), "date": h.get("date"), "snippet": (h.get("snippet") or "")[:300]} for h in hits]}
    if tool == "search_memory":
        return {"matches": search_memory(state.memory, args["query"])}
    raise ValueError(tool)


async def execute(state: WakeState, calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Run one wave concurrently; every result is stored whole as evidence."""

    async def one(call: dict[str, Any]) -> dict[str, Any]:
        try:
            result = await asyncio.wait_for(_run(state, call["tool"], call["args"]), timeout=25)
            return {**call, "ok": True, "result": result}
        except Exception as exc:  # noqa: BLE001
            logger.info("tool %s failed: %s", call["tool"], exc)
            return {**call, "ok": False, "error": str(exc)[:200]}

    state.budget.tool_calls += len(calls)
    records = await asyncio.gather(*(one(c) for c in calls))
    for i, rec in enumerate(records):
        rec["id"] = f"ev{len(state.evidence) + i + 1}"
    state.evidence.extend(records)
    return list(records)


async def seed_discovery(state: WakeState, event: dict[str, Any], trigger: dict[str, Any] | None) -> int:
    """Deterministic first sweep (headline words, entities, trigger topic) so a wake never starts blind."""
    try:
        markets = await matcher.find_candidates(event, trigger)
    except Exception:  # noqa: BLE001
        return 0
    for m in markets:
        state.markets.record(m, "seed")
    state.evidence.append({"id": f"ev{len(state.evidence) + 1}", "tool": "seed_discovery", "args": {}, "ok": True,
                           "result": {"markets": [_brief(m) for m in markets[:20]]}})
    return len(markets)


# -- memory search (local, on the wake's snapshot) -------------------------------

def search_memory(memory: dict[str, Any], query: str, limit: int = 8) -> list[dict[str, Any]]:
    words = {w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 2}
    nodes = memory.get("nodes") or []
    scored = []
    for n in nodes:
        text = f"{n['label']} {n.get('summary') or ''}".lower()
        hits = sum(1 for w in words if w in text)
        if hits:
            scored.append((hits + float(n.get("weight") or 1) / 3, n))
    scored.sort(key=lambda x: -x[0])
    by_id = {n["id"]: n for n in nodes}
    out = []
    for _, n in scored[:limit]:
        links = [
            f"{by_id[e['src']]['label']} -{e['relation']}-> {by_id[e['dst']]['label']}"
            for e in memory.get("edges") or []
            if (e["src"] == n["id"] or e["dst"] == n["id"]) and e["src"] in by_id and e["dst"] in by_id
        ][:5]
        out.append({"label": n["label"], "kind": n["kind"], "weight": n.get("weight"), "summary": n.get("summary"), "links": links})
    for t in memory.get("learned") or []:
        if len(out) >= limit + 4:
            break
        if any(w in t["text"].lower() for w in words):
            out.append({"label": "learned from a trade", "kind": t.get("kind", "trade"), "summary": t["text"]})
    return out


def catalog_text() -> str:
    allowed = dict(CATALOG)
    if not get_settings().firecrawl_api_key:
        allowed.pop("search_news")
    return "\n".join(f"- {name}: {desc}" for name, desc in allowed.items())


def evidence_index(state: WakeState) -> str:
    """One line per gathered record, so the planner does not repeat itself."""
    return "\n".join(
        f"{e['id']} {e['tool']} {json.dumps(e.get('args') or {})} -> {'ok' if e.get('ok') else 'failed: ' + str(e.get('error'))}"
        for e in state.evidence
    ) or "(nothing yet)"


def evidence_window(state: WakeState, max_chars: int = 16000) -> str:
    """Whole records, newest first, until the window is full (market lists live in the shortlist)."""
    parts, used = [], 0
    for e in reversed(state.evidence):
        if e["tool"] in DISCOVERY or e["tool"] == "seed_discovery":
            continue
        text = json.dumps({"id": e["id"], "tool": e["tool"], "args": e.get("args"), "result": e.get("result") if e.get("ok") else e.get("error")}, ensure_ascii=False, default=str)
        if used + len(text) > max_chars:
            break
        parts.append(text)
        used += len(text)
    return "\n".join(reversed(parts)) or "(no follow-up evidence yet)"
