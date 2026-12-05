"""Onboarding: preferences in, a working agent out (wallet, triggers, memory, first cards)."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.agent import memory, pipeline
from app.agent.triggers import build_triggers, retire_triggers
from app.config import get_settings
from app.db import db, eq
from app.polymarket import gamma
from app.store import agent_run, get_agent, notify
from app.trading.wallets import provision_wallet

logger = logging.getLogger(__name__)

STEPS = [
    ("profile", "Saving your preferences"),
    ("wallet", "Creating your trading wallet"),
    ("triggers", "Writing your news triggers"),
    ("memory", "Researching your topics"),
    ("fleet", "Deploying your agent"),
    ("first_events", "Finding your first markets"),
]
BOOTSTRAP_EVENTS = 2
BOOTSTRAP_TIMEOUT_S = 420


def initial_steps() -> list[dict[str, Any]]:
    fleet = get_settings().fleet_mode
    return [{"key": k, "label": label, "status": "pending", "detail": ""} for k, label in STEPS if fleet or k != "fleet"]


class Progress:
    def __init__(self, user_id: str) -> None:
        self.user_id = user_id
        self.steps = initial_steps()
        self.current: str | None = None

    async def mark(self, key: str, status: str, detail: str = "") -> None:
        for step in self.steps:
            if step["key"] == key:
                step["status"] = status
                step["detail"] = detail[:200]
        if status == "running":
            self.current = key
        await db().update("profiles", {"onboarding_steps": self.steps}, [("user_id", eq(self.user_id))])


def _market_line(m: dict[str, Any]) -> str:
    price = m["prices"][0] if m.get("prices") else None
    change = m.get("change_1d")
    delta = f" (Δ1d {change * 100:+.1f}pt)" if change is not None else ""
    return f"{m['question']} - {m['outcomes'][0]} {price}{delta}"


async def markets_for_topic(topic: dict[str, Any]) -> list[dict[str, Any]]:
    try:
        if topic.get("kind") == "event" and topic.get("slug"):
            event = await gamma.event_by_slug(str(topic["slug"]))
            events = [event] if event else []
        elif topic.get("slug"):
            events = await gamma.list_events(tag_slug=str(topic["slug"]), limit=30)
        else:
            events = await gamma.search_events(str(topic["label"]), limit=6)
    except Exception:  # noqa: BLE001
        events = []
    markets = [m for m in gamma.markets_of(events) if gamma.tradable(m)]
    return sorted(markets, key=lambda m: -(m.get("volume_24h") or 0))[:8]


async def _inject_seeds(seeds: list[dict[str, Any]], triggers: list[dict[str, Any]]) -> int:
    """Fleet mode: the first stories go through the dispatcher like any NewsLiquid frame."""
    from app.fleet import dispatcher

    by_id = {t["id"]: t for t in triggers}
    sent = 0
    for seed in seeds:
        trigger = by_id.get(seed.get("trigger_id")) or next((t for t in triggers if t.get("provider_strategy_id")), None)
        try:
            pid = int(str((trigger or {}).get("provider_strategy_id") or "0"))
        except ValueError:
            pid = 0
        if pid <= 0:
            continue
        try:
            await dispatcher.inject_event(pid, headline=seed["headline"], url=seed.get("url"), name=(trigger or {}).get("name", ""))
            sent += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("seed injection failed: %s", exc)
    return sent


async def run(user_id: str, payload: dict[str, Any]) -> None:
    progress = Progress(user_id)
    all_topics: list[dict[str, Any]] = payload["topics"]
    # Topics become triggers; picked markets (kind "event") are watched under them.
    topics = [t for t in all_topics if t.get("kind") != "event"]
    watched = [t for t in all_topics if t.get("kind") == "event"]
    s = get_settings()
    try:
        await progress.mark("profile", "running")
        agent = await get_agent(user_id)
        risk = payload.get("risk") or {}
        stake = float(risk.get("stake_usd") or s.default_stake_usd)
        max_stake = float(risk.get("max_stake_usd") or s.max_stake_usd)
        if agent:
            await retire_triggers(agent["id"])
            agent = (await db().update("agents", {"stake_usd": stake, "max_stake_usd": max_stake}, [("id", eq(agent["id"]))]))[0]
        else:
            agent = (
                await db().insert(
                    "agents", {"user_id": user_id, "name": "Your agent", "stake_usd": stake, "max_stake_usd": max_stake}
                )
            )[0]
        await progress.mark("profile", "done", f"{len(topics)} topics" + (f", {len(watched)} markets" if watched else ""))

        await progress.mark("wallet", "running")
        wallet_task = asyncio.create_task(provision_wallet(user_id))
        market_lists = await asyncio.gather(*(markets_for_topic(t) for t in all_topics))
        topic_markets = {t["label"]: ms for t, ms in zip(topics, market_lists[: len(topics)])}
        # Picked markets ride on the trigger for their category, so the agent watches them too.
        for picked, ms in zip(watched, market_lists[len(topics) :]):
            host = next((t for t in topics if t["category"] == picked["category"]), topics[0] if topics else None)
            if host is not None:
                topic_markets[host["label"]] = ms + [m for m in topic_markets[host["label"]] if m not in ms]

        await progress.mark("triggers", "running")
        async with agent_run(user_id, "trigger_build") as run_log:
            agent_name, triggers = await build_triggers(
                user_id=user_id,
                agent_id=agent["id"],
                topics=topics,
                topic_markets={k: [_market_line(m) for m in v] for k, v in topic_markets.items()},
            )
            run_log["summary"] = ", ".join(t["name"] for t in triggers)
        if agent_name:
            await db().update("agents", {"name": agent_name}, [("id", eq(agent["id"]))])
        live = sum(1 for t in triggers if t.get("provider_status") == "registered")
        detail = f"{len(triggers)} triggers"
        detail += f" · {live} live on NewsLiquid" if s.newsliquid_ready else " · NewsLiquid not configured"
        await progress.mark("triggers", "done" if (live or not s.newsliquid_ready) else "warning", detail)

        await progress.mark("memory", "running")
        articles = await memory.research(topics)
        async with agent_run(user_id, "memory_build") as run_log:
            stats = await memory.build_memory(
                user_id=user_id,
                agent_id=agent["id"],
                topics=topics,
                articles=articles,
                topic_markets={
                    k: [
                        {
                            "question": m["question"],
                            "outcomes": m["outcomes"],
                            "prices": m["prices"],
                            "change_1d": m.get("change_1d"),
                            "change_1w": m.get("change_1w"),
                            "volume_24h": m.get("volume_24h"),
                            "end_date": m.get("end_date"),
                        }
                        for m in v
                    ]
                    for k, v in topic_markets.items()
                },
            )
            run_log["summary"] = f"{stats['nodes']} nodes, {stats['edges']} edges"
        sources = sum(len(v) for v in articles.values())
        await progress.mark("memory", "done", f"{stats['nodes']} memories from {sources} articles")

        if s.fleet_mode:
            # The main dispatcher + orchestrator-worker run this agent from here on:
            # Zep graph (with the research above as teachings), config, trigger routes.
            await progress.mark("fleet", "running")
            from app.fleet import provision

            try:
                deployed = await provision.sync(user_id)
                taught = await provision.teach_onboarding_memory(user_id)
                await progress.mark("fleet", "done", f"{deployed['routes']} triggers routed · {taught} memories in Zep")
            except Exception as exc:  # noqa: BLE001
                logger.exception("fleet provisioning failed")
                await db().update("agents", {"fleet_status": "failed", "fleet_error": str(exc)[:400]}, [("id", eq(agent["id"]))])
                raise RuntimeError(f"Could not deploy your agent: {exc}") from exc
        elif s.zep_ready:
            from app.fleet import provision

            try:
                await provision.ensure_memory(user_id)
                await provision.teach_onboarding_memory(user_id)
            except Exception:  # noqa: BLE001 - local mode still has the Supabase graph
                logger.exception("zep memory setup failed")

        try:
            wallet = await wallet_task
        except Exception as exc:  # noqa: BLE001 - a wallet problem must not sink onboarding
            logger.exception("wallet provisioning crashed")
            wallet = {"status": "failed", "error": f"Wallet setup failed: {exc}"}
        wallet_status = wallet.get("status")
        await progress.mark(
            "wallet",
            "done" if wallet_status == "ready" else "warning",
            {"ready": "Deposit Wallet ready", "created": "Wallet created; deposit wallet pending"}.get(
                str(wallet_status), str(wallet.get("error") or "Paper trading")
            ),
        )

        await progress.mark("first_events", "running")
        trigger_by_topic = {t["topic"]: t for t in triggers}
        seeds: list[dict[str, Any]] = []
        for topic in topics:
            if len(seeds) >= BOOTSTRAP_EVENTS:
                break
            found = articles.get(topic["label"]) or []
            trigger = trigger_by_topic.get(topic["label"])
            if found:
                art = sorted(found, key=lambda a: str(a.get("date") or ""), reverse=True)[0]
                seeds.append(
                    {
                        "trigger_id": trigger["id"] if trigger else None,
                        "headline": art["title"],
                        "summary": art.get("snippet") or (art.get("markdown") or "")[:600],
                        "url": art["url"],
                        "news_source": art.get("source") or "Firecrawl",
                    }
                )
            elif topic_markets.get(topic["label"]):
                mover = max(topic_markets[topic["label"]], key=lambda m: abs(m.get("change_1d") or 0))
                seeds.append(
                    {
                        "trigger_id": trigger["id"] if trigger else None,
                        "headline": f"Market mover: {mover['question']}",
                        "summary": f"Moved {((mover.get('change_1d') or 0) * 100):+.1f} points in a day on ${mover.get('volume_24h') or 0:,.0f} volume.",
                        "url": gamma.market_url(mover.get("event_slug"), mover.get("slug")),
                        "news_source": "Polymarket",
                    }
                )
        if s.fleet_mode:
            sent = await _inject_seeds(seeds, triggers)
            await progress.mark("first_events", "done" if sent else "warning",
                                f"{sent} stories sent to your agent; cards land in a few minutes" if sent
                                else "Waiting for the first news on your topics")
            await db().update(
                "profiles", {"onboarding_status": "done", "onboarding_steps": progress.steps}, [("user_id", eq(user_id))]
            )
            await notify(user_id, "onboarding", "Your agent is live", "It will push new markets to Home as your triggers fire.")
            return
        events = [
            await pipeline.create_event(user_id=user_id, agent_id=agent["id"], source="bootstrap", **seed) for seed in seeds
        ]
        try:
            results = await asyncio.wait_for(
                asyncio.gather(*(pipeline.process_event(e["id"]) for e in events)), timeout=BOOTSTRAP_TIMEOUT_S
            )
            cards = sum(len(r) for r in results)
            await progress.mark("first_events", "done" if cards else "warning", f"{cards} markets ready to swipe")
        except asyncio.TimeoutError:
            await progress.mark("first_events", "warning", "Still matching; cards will appear on Home")

        await db().update(
            "profiles", {"onboarding_status": "done", "onboarding_steps": progress.steps}, [("user_id", eq(user_id))]
        )
        await notify(user_id, "onboarding", "Your agent is live", "It will push new markets to Home as your triggers fire.")
    except Exception as exc:  # noqa: BLE001
        logger.exception("onboarding failed for %s", user_id)
        if progress.current:
            await progress.mark(progress.current, "failed", str(exc)[:200])
        await db().update(
            "profiles",
            {"onboarding_status": "failed", "onboarding_error": str(exc)[:500], "onboarding_steps": progress.steps},
            [("user_id", eq(user_id))],
        )
