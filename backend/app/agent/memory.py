"""Agent memory: researched with Firecrawl at onboarding, refined by every right swipe.

Memory is a small weighted graph (memory_nodes / memory_edges) plus the agent's
thesis and the user's learned preferences. News wakes read it as loose context.
Right swipes (trades taken) are the only user action that writes to it: an
instant tag bump here, then the research worker's right-swipe wake
(``app.agent.research.learn``) rewrites nodes, causal edges, thesis and preferences.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from app import firecrawl, llm
from app.config import get_settings
from app.db import db, eq
from app.store import get_agent

logger = logging.getLogger(__name__)

RIGHT_DELTA = 0.15
MIN_WEIGHT, MAX_WEIGHT = 0.1, 3.0

SYSTEM = """You are the research memory of a prediction-market agent. From fresh news articles and the live
Polymarket markets for the user's topics, build a compact knowledge graph the agent will consult when
new events arrive.

- nodes: the actors, places, institutions and ongoing storylines (kind=entity/topic), the causal
  claims you believe (kind=thesis), and the leading indicators worth watching (kind=signal).
  Summaries must be concrete and dated where possible ("Oman-mediated talks resumed Nov 28").
- edges: how they connect. Prefer causal and market links: "IRGC drills in Hormuz" -drives->
  "oil risk premium"; "ceasefire violation reports" -affects_market-> "Israel x Iran ceasefire holds".
  Use correlates_with only when the articles or price moves show co-movement.
- Use the 1d/1w price changes to judge which storylines the market is already pricing.
- thesis: 3-5 sentences, the agent's current worldview across the user's topics.
- watch_items: upcoming catalysts (dates, votes, deadlines) that could move these markets.
Cite source_urls from the articles you used. Never invent facts not in the inputs."""


def _schema() -> dict[str, Any]:
    node = llm.obj(
        {
            "key": llm.string("unique short key like n1"),
            "kind": llm.string(enum=["topic", "entity", "thesis", "signal"]),
            "label": llm.string("<= 60 chars"),
            "summary": llm.string("1-3 sentences"),
            "weight": llm.number("0.5-2.0 importance"),
            "source_urls": llm.arr(llm.string()),
        }
    )
    edge = llm.obj(
        {
            "src": llm.string("node key"),
            "dst": llm.string("node key"),
            "relation": llm.string(enum=["drives", "correlates_with", "contradicts", "part_of", "affects_market"]),
            "rationale": llm.string(),
            "weight": llm.number("0.2-1.0"),
        }
    )
    watch = llm.obj({"label": llm.string(), "why": llm.string()})
    return llm.obj(
        {
            "thesis": llm.string(),
            "nodes": llm.arr(node, "12-30 nodes"),
            "edges": llm.arr(edge, "10-40 edges"),
            "watch_items": llm.arr(watch, "0-6 items"),
        }
    )


def search_query(topic: dict[str, Any]) -> str:
    path = [p for p in topic.get("path") or [] if p.lower() != str(topic.get("label", "")).lower()]
    context = path[-1] if path else ""
    label = str(topic["label"])
    return f"{label} {context} latest news".strip() if context and context.lower() not in label.lower() else f"{label} latest news"


async def research(topics: list[dict[str, Any]], *, per_topic: int = 4) -> dict[str, list[dict[str, Any]]]:
    """Firecrawl news per topic. Empty lists when Firecrawl is not configured or fails."""
    if not get_settings().firecrawl_api_key:
        return {t["label"]: [] for t in topics}

    async def one(topic: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
        try:
            return topic["label"], await firecrawl.search_news(search_query(topic), limit=per_topic)
        except Exception as exc:  # noqa: BLE001
            logger.warning("firecrawl failed for %s: %s", topic["label"], exc)
            return topic["label"], []

    return dict(await asyncio.gather(*(one(t) for t in topics)))


async def build_memory(
    *,
    user_id: str,
    agent_id: str,
    topics: list[dict[str, Any]],
    articles: dict[str, list[dict[str, Any]]],
    topic_markets: dict[str, list[dict[str, Any]]],
) -> dict[str, Any]:
    payload = {
        "topics": [
            {
                "label": t["label"],
                "path": t.get("path") or [],
                "articles": [
                    {
                        "title": a["title"],
                        "url": a["url"],
                        "date": a.get("date"),
                        "source": a.get("source"),
                        "text": (a.get("markdown") or a.get("snippet") or "")[:1500],
                    }
                    for a in articles.get(t["label"], [])
                ],
                "markets": topic_markets.get(t["label"], [])[:6],
            }
            for t in topics
        ]
    }
    result = await llm.complete_json(
        system=SYSTEM,
        user=json.dumps(payload, ensure_ascii=False),
        schema=_schema(),
        name="memory_builder",
    )
    nodes_in = [n for n in result.get("nodes") or [] if str(n.get("label") or "").strip()]
    for item in result.get("watch_items") or []:
        if str(item.get("label") or "").strip():
            nodes_in.append(
                {"key": f"w-{item['label']}", "kind": "signal", "label": item["label"], "summary": item.get("why") or "", "weight": 1.0, "source_urls": []}
            )
    rows, seen = [], set()
    for n in nodes_in:
        label = str(n["label"]).strip()[:80]
        kind = n.get("kind") if n.get("kind") in {"topic", "entity", "thesis", "signal"} else "entity"
        if (kind, label.lower()) in seen:
            continue
        seen.add((kind, label.lower()))
        rows.append(
            {
                "user_id": user_id,
                "kind": kind,
                "label": label,
                "summary": str(n.get("summary") or "")[:600],
                "weight": max(MIN_WEIGHT, min(MAX_WEIGHT, float(n.get("weight") or 1.0))),
                "sources": [u for u in n.get("source_urls") or [] if isinstance(u, str)][:5],
                "meta": {"origin": "onboarding"},
            }
        )
    saved = await db().insert("memory_nodes", rows, upsert=True, on_conflict="user_id,kind,label") if rows else []
    id_by_label = {(r["kind"], r["label"].lower()): r["id"] for r in saved}
    key_to_id: dict[str, str] = {}
    for n in nodes_in:
        kind = n.get("kind") if n.get("kind") in {"topic", "entity", "thesis", "signal"} else "entity"
        node_id = id_by_label.get((kind, str(n["label"]).strip()[:80].lower()))
        if node_id:
            key_to_id[str(n.get("key"))] = node_id
    edges, seen_edges = [], set()
    for e in result.get("edges") or []:
        src, dst = key_to_id.get(str(e.get("src"))), key_to_id.get(str(e.get("dst")))
        relation = str(e.get("relation") or "correlates_with")
        if not src or not dst or src == dst or (src, dst, relation) in seen_edges:
            continue
        seen_edges.add((src, dst, relation))
        edges.append(
            {
                "user_id": user_id,
                "src": src,
                "dst": dst,
                "relation": relation,
                "rationale": str(e.get("rationale") or "")[:400],
                "weight": max(0.1, min(1.0, float(e.get("weight") or 0.5))),
            }
        )
    if edges:
        await db().insert("memory_edges", edges, upsert=True, on_conflict="user_id,src,dst,relation")
    thesis = str(result.get("thesis") or "").strip()
    if thesis:
        await db().update("agents", {"thesis": thesis[:2000]}, [("id", eq(agent_id))])
    return {"nodes": len(saved), "edges": len(edges), "thesis": thesis}


async def context_for(user_id: str, *, limit: int = 24) -> dict[str, Any]:
    """What the matcher reads: thesis, learned preferences and the heaviest memory nodes."""
    agent = await get_agent(user_id) or {}
    nodes = await db().select(
        "memory_nodes",
        [("user_id", eq(user_id)), ("order", "weight.desc"), ("limit", str(limit))],
        columns="label,kind,summary,weight,meta",
    )
    return {
        "thesis": agent.get("thesis") or "",
        "preferences": agent.get("preferences") or "",
        "memory": [
            {
                "label": n["label"],
                "kind": n["kind"],
                "weight": round(float(n["weight"]), 2),
                "summary": (n.get("summary") or "")[:280],
                "swipes": {k: v for k, v in (n.get("meta") or {}).items() if k in {"likes", "passes"}},
            }
            for n in nodes
        ],
    }


async def snapshot(user_id: str, *, limit: int = 60) -> dict[str, Any]:
    """The memory one wake reads, loaded once: thesis, preferences, heaviest nodes and their edges."""
    agent = await get_agent(user_id) or {}
    nodes = await db().select(
        "memory_nodes",
        [("user_id", eq(user_id)), ("order", "weight.desc"), ("limit", str(limit))],
        columns="id,label,kind,summary,weight,meta",
    )
    ids = {n["id"] for n in nodes}
    edges = await db().select(
        "memory_edges", [("user_id", eq(user_id)), ("limit", "400")], columns="src,dst,relation,weight,rationale"
    )
    return {
        "thesis": agent.get("thesis") or "",
        "preferences": agent.get("preferences") or "",
        "nodes": [{**n, "weight": round(float(n["weight"]), 2)} for n in nodes],
        "edges": [e for e in edges if e["src"] in ids and e["dst"] in ids],
    }


async def bump_for_trade(user_id: str, card: dict[str, Any]) -> None:
    """Instant, deterministic part of a right swipe: the card's tags gain weight.

    Only right swipes (trades the user took) reach memory; passes never do. The
    research worker's right-swipe wake then rewrites memory with reasoning.
    """
    tags = [t for t in dict.fromkeys(str(t).strip() for t in card.get("tags") or []) if t][:6]
    if not tags:
        return
    existing = await db().select("memory_nodes", [("user_id", eq(user_id)), ("limit", "500")], columns="id,label,weight,meta")
    by_label: dict[str, list[dict[str, Any]]] = {}
    for node in existing:
        by_label.setdefault(node["label"].lower(), []).append(node)
    for tag in tags:
        nodes = by_label.get(tag.lower())
        if nodes:
            for node in nodes:
                meta = dict(node.get("meta") or {})
                meta["trades"] = int(meta.get("trades") or 0) + 1
                weight = max(MIN_WEIGHT, min(MAX_WEIGHT, float(node["weight"]) + RIGHT_DELTA))
                await db().update("memory_nodes", {"weight": weight, "meta": meta}, [("id", eq(node["id"]))])
        else:
            await db().insert(
                "memory_nodes",
                {
                    "user_id": user_id,
                    "kind": "preference",
                    "label": tag[:80],
                    "summary": f"Traded markets like \"{str(card.get('title', ''))[:120]}\".",
                    "weight": 1.0 + RIGHT_DELTA,
                    "meta": {"trades": 1, "origin": "right_swipe"},
                },
                upsert=True,
                on_conflict="user_id,kind,label",
            )
