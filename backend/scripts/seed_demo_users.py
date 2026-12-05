"""Seed demo traders so Explore and Remix have content.

    python -m scripts.seed_demo_users            # agent-generated picks (needs the LLM)
    python -m scripts.seed_demo_users --no-llm   # quick deterministic picks from live markets

Each persona gets a profile, an agent, one (unregistered) trigger and fresh cards
built from live Polymarket data. Re-running refreshes their cards.
"""
from __future__ import annotations

import argparse
import asyncio
import uuid
from datetime import datetime, timezone
from typing import Any

from app import firecrawl, http
from app import db as db_module
from app.agent import pipeline
from app.config import get_settings
from app.db import db, eq
from app.hedera import publisher, reasoning_sha256
from app.polymarket import gamma, smart_money

PERSONAS: list[dict[str, Any]] = [
    {
        "handle": "atlasdesk",
        "display_name": "Atlas Desk",
        "bio": "Geopolitics desk. Ceasefires, strikes and summits, traded the minute they break.",
        "category": "geopolitics",
        "topic": {"label": "Iran", "slug": "iran", "path": ["Geopolitics", "Iran"], "tags": ["Iran", "Middle East"]},
        "agent": "Hormuz Hawk",
        "thesis": "Escalation headlines are over-traded on day one and faded by day three; ceasefire markets underprice violations.",
        "template": "geopolitics-conflict-diplomacy",
    },
    {
        "handle": "ballotbox",
        "display_name": "Ballot Box",
        "bio": "Elections and Washington. Polls, primaries, courts.",
        "category": "politics",
        "topic": {"label": "Elections", "slug": "elections", "path": ["Politics", "Elections"], "tags": ["Elections"]},
        "agent": "Swing State Scout",
        "thesis": "Polling shocks move markets more than fundamentals justify; official results and court rulings are the real catalysts.",
        "template": "us-politics-elections",
    },
    {
        "handle": "ratewatcher",
        "display_name": "Rate Watcher",
        "bio": "Fed, inflation, tariffs. Macro prints are my calendar.",
        "category": "economy",
        "topic": {"label": "Fed Rates", "slug": "fed-rates", "path": ["Economy", "Fed Rates"], "tags": ["Fed Rates", "Fed"]},
        "agent": "Dot Plot",
        "thesis": "Rate-path markets lag Fed-speak by hours; tariff headlines leak into inflation odds.",
        "template": "trade-sanctions-tech-policy",
    },
    {
        "handle": "chainsignal",
        "display_name": "Chain Signal",
        "bio": "Crypto policy and price thresholds.",
        "category": "crypto",
        "topic": {"label": "Bitcoin", "slug": "bitcoin", "path": ["Crypto", "Bitcoin"], "tags": ["Bitcoin"]},
        "agent": "Block Height",
        "thesis": "Regulatory headlines set direction, ETF flows set magnitude; threshold markets overreact to intraday moves.",
        "template": "trade-sanctions-tech-policy",
    },
]


def persona_id(handle: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"conduence-demo:{handle}"))


async def upsert_persona(p: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any]]:
    uid = persona_id(p["handle"])
    topic = {**p["topic"], "kind": "tag", "category": p["category"]}
    await db().insert(
        "profiles",
        {
            "user_id": uid,
            "handle": p["handle"],
            "display_name": p["display_name"],
            "bio": p["bio"],
            "categories": [p["category"]],
            "topics": [topic],
            "onboarding_status": "done",
            "is_demo": True,
        },
        upsert=True,
        on_conflict="user_id",
    )
    agent = (
        await db().insert(
            "agents",
            {"user_id": uid, "name": p["agent"], "thesis": p["thesis"], "stake_usd": 10, "max_stake_usd": 50},
            upsert=True,
            on_conflict="user_id",
        )
    )[0]
    template = await db().one("trigger_templates", [("id", eq(p["template"]))])
    trigger = await db().one("triggers", [("agent_id", eq(agent["id"]))])
    if not trigger:
        trigger = (
            await db().insert(
                "triggers",
                {
                    "user_id": uid,
                    "agent_id": agent["id"],
                    "template_id": p["template"],
                    "name": f"{topic['label']} watch",
                    "description": (template or {}).get("description"),
                    "topic": topic["label"],
                    "topic_tags": topic["tags"],
                    "form": (template or {}).get("form") or {},
                    "provider_status": "unconfigured",
                },
            )
        )[0]
    return uid, agent, trigger


async def _demo_event(*, user_id: str, agent_id: str, trigger_id: str | None, headline: str, summary: str = "",
                      url: str | None = None, news_source: str | None = None) -> dict[str, Any]:
    """An event row for a demo persona. Real users' agents only wake on NewsLiquid fires."""
    row = {
        "id": f"bootstrap-{uuid.uuid4().hex[:20]}",
        "user_id": user_id,
        "agent_id": agent_id,
        "trigger_id": trigger_id,
        "source": "bootstrap",
        "headline": headline[:280],
        "summary": summary[:2000],
        "url": url,
        "news_source": news_source,
        "raw": {},
    }
    return (await db().insert("events", row))[0]


async def llm_cards(p: dict[str, Any], uid: str, agent: dict[str, Any], trigger: dict[str, Any]) -> int:
    headline, summary, url, source = None, "", None, "Polymarket"
    if get_settings().firecrawl_api_key:
        try:
            hits = await firecrawl.search_news(f"{p['topic']['label']} latest news", limit=2, scrape=False)
            if hits:
                headline, summary, url, source = hits[0]["title"], hits[0].get("snippet") or "", hits[0]["url"], hits[0].get("source") or "News"
        except Exception as exc:  # noqa: BLE001
            print(f"  firecrawl failed: {exc}")
    if not headline:
        markets = await top_markets(p, 6)
        if not markets:
            return 0
        mover = max(markets, key=lambda m: abs(m.get("change_1d") or 0))
        headline = f"Market mover: {mover['question']}"
        summary = f"Moved {(mover.get('change_1d') or 0) * 100:+.1f} points in 24h."
    event = await _demo_event(
        user_id=uid, agent_id=agent["id"], trigger_id=trigger["id"],
        headline=headline, summary=summary, url=url, news_source=source,
    )
    cards = await pipeline.process_event(event["id"])
    return len(cards)


async def top_markets(p: dict[str, Any], n: int) -> list[dict[str, Any]]:
    events = await gamma.list_events(tag_slug=p["topic"]["slug"], limit=40)
    seen, out = set(), []
    for market in sorted(gamma.markets_of(events), key=lambda m: -(m.get("volume_24h") or 0)):
        if not gamma.tradable(market, min_liquidity=2000) or market.get("event_slug") in seen:
            continue
        seen.add(market.get("event_slug"))
        out.append(market)
        if len(out) >= n:
            break
    return out


async def quick_cards(p: dict[str, Any], uid: str, agent: dict[str, Any], trigger: dict[str, Any]) -> int:
    markets = await top_markets(p, 4)
    if not markets:
        return 0
    lead = markets[0]
    event = await _demo_event(
        user_id=uid, agent_id=agent["id"], trigger_id=trigger["id"],
        headline=f"Most traded in {p['topic']['label']}: {lead['question']}",
        summary="Seeded from Polymarket's busiest markets for this topic.",
        url=gamma.market_url(lead.get("event_slug"), lead.get("slug")), news_source="Polymarket",
    )
    rows = []
    for rank, m in enumerate(markets):
        trend = m.get("change_1d") or 0
        idx = 0 if trend >= 0 else 1
        tick = float(m.get("tick_size") or 0.01)
        yes_ask = m.get("best_ask") or (m["prices"][0] if m["prices"] else 0.5)
        yes_bid = m.get("best_bid") or yes_ask
        ask = yes_ask if idx == 0 else round(1 - yes_bid, 4)
        ask = min(0.95, max(0.05, float(ask)))
        entry = round(round(ask / tick) * tick, 4)
        target = round(min(0.99, entry + max(0.05, (1 - entry) * 0.3)), 2)
        stop = round(max(0.01, entry - max(0.05, entry * 0.3)), 2)
        sm = await smart_money.smart_money(m["condition_id"], m["outcomes"])
        side = m["outcomes"][idx]
        quote = f"Momentum is with {side} here, and I'd ride it to {target * 100:.0f}¢ with a stop at {stop * 100:.0f}¢."
        rationale = (
            f"{side} has moved {abs(trend) * 100:.1f} points in 24h on ${m.get('volume_24h') or 0:,.0f} volume. "
            f"Smart money: {sm.get('summary')}. Exit if the move reverses through the stop."
        )
        reasoning = {
            "schema": "conduence.reasoning.v1", "agent_id": agent["id"], "model": "seed-heuristic",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "event": {"id": event["id"], "headline": event["headline"]},
            "market": {"condition_id": m["condition_id"], "question": m["question"], "outcome": side, "token_id": m["token_ids"][idx]},
            "decision": {"agent_entry": entry, "target_price": target, "stop_loss": stop, "time_limit_hours": 72, "stake_usd": 10},
            "quote": quote, "rationale": rationale,
        }
        rows.append({
            "event_id": event["id"], "user_id": uid, "agent_id": agent["id"], "rank": rank,
            "condition_id": m["condition_id"], "market_id": m.get("market_id"), "market_slug": m.get("slug"),
            "event_slug": m.get("event_slug"), "title": m["question"][:300], "outcome": side,
            "token_id": m["token_ids"][idx], "outcome_index": idx, "image": m.get("image"), "end_date": m.get("end_date"),
            "tick_size": m.get("tick_size"), "min_size": m.get("min_size"), "neg_risk": m.get("neg_risk"),
            "agent_entry": entry, "price_at_suggest": ask, "target_price": target, "stop_loss": stop,
            "time_limit_hours": 72, "stake_usd": 10, "confidence": 0.55, "relevance": 0.7,
            "quote": quote, "rationale": rationale, "tags": [p["topic"]["label"]], "smart_money": sm,
            "reasoning": reasoning, "reasoning_sha256": reasoning_sha256(reasoning),
            "hcs_status": "pending" if get_settings().hedera_ready else "unconfigured",
        })
    saved = await db().insert("cards", rows)
    await db().update("events", {"status": "matched", "matched_at": datetime.now(timezone.utc).isoformat()}, [("id", eq(event["id"]))])
    for card in saved:
        publisher.enqueue(card["id"])
    return len(saved)


async def main(use_llm: bool) -> None:
    s = get_settings()
    if not s.db_ready:
        raise SystemExit("Configure SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY first.")
    if use_llm and not s.llm_ready:
        print("LLM not configured; falling back to --no-llm picks.")
        use_llm = False
    if s.hedera_ready:
        publisher.start()
    for p in PERSONAS:
        uid, agent, trigger = await upsert_persona(p)
        n = await (llm_cards if use_llm else quick_cards)(p, uid, agent, trigger)
        print(f"{p['display_name']:<14} @{p['handle']:<12} {n} cards")
    if s.hedera_ready:
        print("Publishing reasoning to Hedera...")
        while not publisher._queue.empty():  # noqa: SLF001 - script-only drain
            await asyncio.sleep(2)
        await asyncio.sleep(3)
        await publisher.stop()
    await http.aclose()
    await db_module.aclose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--no-llm", action="store_true", help="deterministic picks without the model")
    args = parser.parse_args()
    asyncio.run(main(use_llm=not args.no_llm))
