"""NewsLiquid triggers: one compulsory geopolitics trigger, plus one the agent writes per chosen topic.

Every agent carries REQUIRED_TRIGGER, the team's "Geopolitics – Conflict & Diplomacy Watch",
on top of the triggers it adapts to the user's topics. It can't be switched off on its own:
pausing the agent pauses it with the rest. It is marked by ``form.required`` (NewsLiquid
never sees that key: build_strategy_payload sends only sources, interval and conditions).
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from app import llm
from app.config import get_settings
from app.db import db, eq
from app.newsliquid import client as newsliquid
from app.newsliquid.payload import NEWS_SOURCES, PayloadError, clean_sources, normalize_groups
from app.polymarket.umbrella import CATEGORY_BY_SLUG

logger = logging.getLogger(__name__)

MAX_TRIGGERS = 5

REQUIRED_TEMPLATE_ID = "geopolitics-conflict-diplomacy"
REQUIRED_TRIGGER: dict[str, Any] = {
    "name": "Geopolitics – Conflict & Diplomacy Watch",
    "description": "Watch for conflict and diplomatic developments. Verify the original report and the resolution"
    " rules of any related Polymarket market before acting.",
    "topic": "Geopolitics",
    "topic_tags": ["Geopolitics", "Conflict", "Diplomacy"],
    "form": {
        "required": True,
        "news_types": ["Reuters", "Bloomberg", "BBC", "CNN", "FT", "Interfax", "TASS", "USTR", "Treasury", "Twitter",
                       "Telegram", "Truth Social"],
        "intervalSeconds": 60,
        "condition_groups": [
            {"id": "conflict", "logic": "and", "items": [
                {"type": "metric", "metric": "news_score", "operator": ">=", "value": 70},
                {"type": "keyword", "operator": "hit", "matchType": "contains", "keywords": [
                    "Iran", "Israel", "Gaza", "Ukraine", "Russia", "ceasefire", "sanctions package", "NATO", "Taiwan",
                    "invasion", "missile strike", "hostage deal", "nuclear talks", "troop deployment", "airstrike"]},
            ]},
            {"id": "urgent", "logic": "and", "items": [
                {"type": "metric", "metric": "news_score", "operator": ">=", "value": 80},
                {"type": "keyword", "operator": "hit", "matchType": "contains", "keywords": [
                    "breaking", "confirmed strike", "martial law", "evacuation order", "emergency session"]},
            ]},
        ],
    },
}


def is_required(trigger: dict[str, Any]) -> bool:
    form = trigger.get("form")
    return isinstance(form, dict) and form.get("required") is True


def required_row(user_id: str, agent_id: str) -> dict[str, Any]:
    spec = REQUIRED_TRIGGER
    return {
        "user_id": user_id,
        "agent_id": agent_id,
        "template_id": REQUIRED_TEMPLATE_ID,
        "name": spec["name"],
        "description": spec["description"],
        "topic": spec["topic"],
        "topic_tags": list(spec["topic_tags"]),
        "form": json.loads(json.dumps(spec["form"])),
        "thesis_text": "Required on every agent: major conflict and diplomacy news moves geopolitics markets.",
        "provider_status": "pending" if get_settings().newsliquid_ready else "unconfigured",
    }

SYSTEM = """You configure real-time news triggers (NewsLiquid strategies) for a Polymarket trading agent.
Each trigger watches the news firehose and fires when a story matches. Your triggers decide which
events the agent ever sees, so precision matters as much as recall.

For every user topic you are given:
- the topic and its path from a broad category (e.g. Geopolitics > Iran > "Israel x Iran"),
- live Polymarket markets under that topic (what the user will actually trade),
- reference templates written by the team.

Build each trigger by adapting the best-fitting template:
- Keep its structure: an OR of condition groups; each group = news_score floor AND a keyword list
  (case-insensitive substring match on the story).
- A "core" group (news_score_min 62-75) with 8-15 distinctive keywords: named people, places,
  institutions, programs, operations and the verbs that would move these markets.
- An "urgent" group (news_score_min 78-90) with 4-8 breaking-language keywords specific to the topic.
- Optionally a third group for a named catalyst in the markets (a vote, a deadline, a summit).
- Avoid generic keywords that fire on unrelated news ("war", "deal", "talks", "price" alone).
  Prefer "Strait of Hormuz", "IRGC", "Netanyahu", "Witkoff", "enrichment", "FOMC".
- news_types: 6-14 sources from the allowed list that actually cover the topic.
- thesis_text: 2-3 sentences on what this trigger is hunting for and why it moves the listed markets.
Also name the agent: 2-3 words that reflect the user's interests (no real person's name)."""


def _schema(template_ids: list[str]) -> dict[str, Any]:
    group = llm.obj(
        {
            "id": llm.string("short id: core, urgent, catalyst..."),
            "news_score_min": llm.integer("50-95"),
            "keywords": llm.arr(llm.string(), "4-15 distinctive keywords, 1-4 words each"),
        }
    )
    trigger = llm.obj(
        {
            "topic": llm.string("exactly one of the given topic labels"),
            "template_id": llm.string(enum=template_ids),
            "name": llm.string("<= 60 chars"),
            "description": llm.string("one sentence"),
            "thesis_text": llm.string(),
            "news_types": llm.arr(llm.string(enum=list(NEWS_SOURCES))),
            "condition_groups": llm.arr(group, "2-3 groups"),
        }
    )
    return llm.obj({"agent_name": llm.string(), "triggers": llm.arr(trigger)})


def _template_for(topic: dict[str, Any]) -> str:
    return CATEGORY_BY_SLUG.get(str(topic.get("category") or ""), {}).get("template", "geopolitics-conflict-diplomacy")


def to_form(trigger: dict[str, Any], template: dict[str, Any]) -> dict[str, Any]:
    groups = [
        {
            "id": str(g.get("id") or f"g{i}")[:24],
            "logic": "and",
            "items": [
                {"type": "metric", "metric": "news_score", "operator": ">=", "value": int(g.get("news_score_min") or 70)},
                {"type": "keyword", "operator": "hit", "matchType": "contains", "keywords": g.get("keywords") or []},
            ],
        }
        for i, g in enumerate(trigger.get("condition_groups") or [])
    ]
    groups = normalize_groups(groups)
    sources = clean_sources(trigger.get("news_types")) or clean_sources((template.get("form") or {}).get("news_types"))
    if not groups:
        groups = normalize_groups((template.get("form") or {}).get("condition_groups"))
    return {"news_types": sources, "intervalSeconds": 60, "condition_groups": groups}


async def build_triggers(
    *, user_id: str, agent_id: str, topics: list[dict[str, Any]], topic_markets: dict[str, list[str]]
) -> tuple[str, list[dict[str, Any]]]:
    """LLM-adapt templates to the user's topics, save the triggers, register them with NewsLiquid."""
    templates = await db().select("trigger_templates")
    by_id = {t["id"]: t for t in templates}
    topics = topics[:MAX_TRIGGERS]
    payload = {
        "topics": [
            {
                "label": t["label"],
                "path": t.get("path") or [],
                "category": t.get("category"),
                "suggested_template": _template_for(t),
                "live_markets": topic_markets.get(t["label"], [])[:8],
            }
            for t in topics
        ],
        "templates": [
            {"id": t["id"], "name": t["name"], "description": t["description"], "form": t["form"]} for t in templates
        ],
        "allowed_news_types": list(NEWS_SOURCES),
    }
    result = await llm.complete_json(
        system=SYSTEM,
        user="Write one trigger per topic.\n\n" + json.dumps(payload, ensure_ascii=False),
        schema=_schema(list(by_id)),
        name="trigger_builder",
    )
    agent_name = str(result.get("agent_name") or "").strip()[:40]
    produced = {str(t.get("topic") or "").strip().lower(): t for t in result.get("triggers") or []}
    rows: list[dict[str, Any]] = []
    for topic in topics:
        spec = produced.get(topic["label"].strip().lower())
        template_id = (spec or {}).get("template_id") if (spec or {}).get("template_id") in by_id else _template_for(topic)
        template = by_id.get(template_id) or templates[0]
        if spec:
            form = to_form(spec, template)
            name = str(spec.get("name") or f"{topic['label']} watch")[:60]
            description = str(spec.get("description") or "")[:300]
            thesis = str(spec.get("thesis_text") or "")[:800]
        else:  # the model skipped this topic: fall back to the template, specialized by the topic words
            form = dict(template["form"])
            name = f"{topic['label']} watch"[:60]
            description = template.get("description") or ""
            thesis = f"Template trigger for {topic['label']}."
        rows.append(
            {
                "user_id": user_id,
                "agent_id": agent_id,
                "template_id": template["id"],
                "name": name,
                "description": description,
                "topic": topic["label"],
                "topic_tags": [str(x) for x in (topic.get("tags") or [topic["label"]])][:8],
                "form": form,
                "thesis_text": thesis,
                "provider_status": "pending" if get_settings().newsliquid_ready else "unconfigured",
            }
        )
    rows.insert(0, required_row(user_id, agent_id))
    saved = await db().insert("triggers", rows)
    await asyncio.gather(*(register(row) for row in saved))
    return agent_name, await db().select("triggers", [("agent_id", eq(agent_id)), ("order", "created_at.asc")])


async def ensure_required(agent: dict[str, Any]) -> bool:
    """Give the agent its compulsory trigger, registered and on (unless the agent is paused).

    Idempotent. Returns True when something changed, so fleet routes need a re-sync.
    """
    rows = await db().select("triggers", [("agent_id", eq(agent["id"]))])
    current = next((t for t in rows if is_required(t)), None)
    changed = False
    if current is None:
        current = (await db().insert("triggers", required_row(str(agent["user_id"]), str(agent["id"]))))[0]
        changed = True
    if get_settings().newsliquid_ready and not current.get("provider_strategy_id"):
        await register(current)
        current = await db().one("triggers", [("id", eq(current["id"]))]) or current
        changed = True
    should_run = agent.get("status") != "paused"
    if current.get("provider_strategy_id") and bool(current.get("enabled", True)) != should_run:
        await set_enabled(current, should_run, agent_paused=not should_run)
        changed = True
    return changed


async def ensure_required_everywhere() -> int:
    """Startup backfill: every real user's agent gets the compulsory trigger. Returns agents changed."""
    # Demo personas never run, and onboarding writes the trigger itself (a backfill mid-way would double it).
    ready = {
        r["user_id"]
        for r in await db().select("profiles", [("is_demo", "eq.false"), ("onboarding_status", "eq.done")], columns="user_id")
    }
    agents = await db().select("agents", [], columns="id,user_id,status,fleet_status")
    changed = 0
    for agent in agents:
        if agent["user_id"] not in ready:
            continue
        try:
            if not await ensure_required(agent):
                continue
        except Exception:  # noqa: BLE001 - one agent must not stop the rest
            logger.exception("required trigger backfill failed for agent %s", agent["id"])
            continue
        changed += 1
        if get_settings().fleet_mode and agent.get("fleet_status") == "provisioned":
            from app.fleet import provision

            try:
                await provision.sync(str(agent["user_id"]))
            except Exception:  # noqa: BLE001
                logger.exception("fleet re-sync after required trigger failed for %s", agent["user_id"])
    return changed


async def register(trigger: dict[str, Any]) -> None:
    if not get_settings().newsliquid_ready:
        return
    try:
        strategy_id = await newsliquid.create_strategy(
            name=trigger["name"], description=trigger.get("description") or "", form=trigger["form"]
        )
        values = {"provider_strategy_id": strategy_id, "provider_status": "registered", "provider_error": None}
    except (newsliquid.NewsLiquidError, PayloadError) as exc:
        values = {"provider_status": "failed", "provider_error": str(exc)[:300]}
    except Exception as exc:  # noqa: BLE001
        logger.exception("trigger registration failed")
        values = {"provider_status": "failed", "provider_error": str(exc)[:300]}
    await db().update("triggers", values, [("id", eq(trigger["id"]))])


class RequiredTriggerError(Exception):
    """The compulsory trigger can't be switched off on its own."""


async def set_enabled(trigger: dict[str, Any], enabled: bool, *, agent_paused: bool = False) -> dict[str, Any]:
    if not enabled and is_required(trigger) and not agent_paused:
        raise RequiredTriggerError("The geopolitics trigger is required on every agent. Pause the agent to stop all news.")
    if trigger.get("provider_strategy_id") and get_settings().newsliquid_ready:
        await newsliquid.set_enabled(trigger["provider_strategy_id"], enabled)
    status = trigger.get("provider_status")
    if trigger.get("provider_strategy_id"):
        status = "registered" if enabled else "disabled"
    rows = await db().update("triggers", {"enabled": enabled, "provider_status": status}, [("id", eq(trigger["id"]))])
    return rows[0] if rows else trigger


async def retire_triggers(agent_id: str) -> None:
    """Delete an agent's triggers (and their NewsLiquid strategies) before re-onboarding."""
    for trigger in await db().select("triggers", [("agent_id", eq(agent_id))]):
        if trigger.get("provider_strategy_id") and get_settings().newsliquid_ready:
            try:
                await newsliquid.delete_strategy(trigger["provider_strategy_id"])
            except Exception:  # noqa: BLE001
                logger.warning("could not delete strategy %s", trigger["provider_strategy_id"])
        await db().delete("triggers", [("id", eq(trigger["id"]))])
