"""Only NewsLiquid wakes the agent; every agent carries the compulsory geopolitics trigger."""
from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest

from app import feed
from app.agent import triggers
from app.newsliquid.payload import build_strategy_payload
from tests.test_research import FakeDB

USER = str(uuid.uuid4())
AGENT = str(uuid.uuid4())


@pytest.fixture
def fx(monkeypatch):
    db = FakeDB()
    db.t["agents"] = [{"id": AGENT, "user_id": USER, "status": "active", "fleet_status": "provisioned"}]
    db.t["profiles"] = [{"user_id": USER, "is_demo": False, "onboarding_status": "done"},
                        {"user_id": "demo-1", "is_demo": True, "onboarding_status": "done"}]
    db.t["agents"].append({"id": "demo-agent", "user_id": "demo-1", "status": "active"})
    db.t["triggers"] = [{"id": "t-iran", "agent_id": AGENT, "user_id": USER, "name": "Iran watch",
                         "form": {"news_types": ["Reuters"]}, "provider_strategy_id": "11", "enabled": True}]
    monkeypatch.setattr(triggers, "db", lambda: db)
    settings = SimpleNamespace(newsliquid_ready=True, fleet_mode=True)
    monkeypatch.setattr(triggers, "get_settings", lambda: settings)
    created: list[dict] = []
    toggled: list[tuple[str, bool]] = []

    async def create_strategy(*, name, description, form):
        created.append(build_strategy_payload(name=name, description=description, form=form))
        return str(9000 + len(created))

    async def set_enabled(strategy_id, enabled):
        toggled.append((strategy_id, enabled))

    monkeypatch.setattr(triggers.newsliquid, "create_strategy", create_strategy)
    monkeypatch.setattr(triggers.newsliquid, "set_enabled", set_enabled)
    synced: list[str] = []

    async def sync(user_id, reload=True):
        synced.append(user_id)
        return {}

    from app.fleet import provision

    monkeypatch.setattr(provision, "sync", sync)
    return SimpleNamespace(db=db, created=created, toggled=toggled, synced=synced)


def test_required_trigger_is_the_geopolitics_template_as_given():
    payload = build_strategy_payload(name=triggers.REQUIRED_TRIGGER["name"], description=triggers.REQUIRED_TRIGGER["description"],
                                     form=triggers.REQUIRED_TRIGGER["form"])
    assert payload["name"] == "Geopolitics – Conflict & Diplomacy Watch"
    assert payload["scope"]["items"][0]["values"] == ["Reuters", "Bloomberg", "BBC", "CNN", "FT", "Interfax", "TASS", "USTR",
                                                      "Treasury", "Twitter", "Telegram", "Truth Social"]
    conflict, urgent = payload["conditions"]["groups"]
    assert payload["conditions"]["logic"] == "or"
    assert conflict["items"][0]["value"] == 70 and "hostage deal" in conflict["items"][1]["keywords"]
    assert len(conflict["items"][1]["keywords"]) == 15
    assert urgent["items"][0]["value"] == 80 and urgent["items"][1]["keywords"][0] == "breaking"
    assert "required" not in str(payload)  # the marker never reaches NewsLiquid


def test_backfill_adds_it_once_to_real_agents_and_resyncs_routes(fx):
    assert asyncio.run(triggers.ensure_required_everywhere()) == 1
    mine = [t for t in fx.db.t["triggers"] if t["agent_id"] == AGENT]
    required = [t for t in mine if triggers.is_required(t)]
    assert len(mine) == 2 and len(required) == 1
    assert required[0]["provider_strategy_id"] == "9001" and required[0]["provider_status"] == "registered"
    assert not any(t["agent_id"] == "demo-agent" for t in fx.db.t["triggers"])  # demo personas never run
    assert fx.synced == [USER]
    # Already there: nothing to do.
    assert asyncio.run(triggers.ensure_required_everywhere()) == 0
    assert len(fx.created) == 1 and fx.synced == [USER]


def test_it_cannot_be_switched_off_alone_only_with_the_agent(fx):
    asyncio.run(triggers.ensure_required_everywhere())
    required = next(t for t in fx.db.t["triggers"] if triggers.is_required(t))
    with pytest.raises(triggers.RequiredTriggerError):
        asyncio.run(triggers.set_enabled(required, False))
    assert fx.toggled == []
    asyncio.run(triggers.set_enabled(required, False, agent_paused=True))
    assert fx.toggled == [("9001", False)]
    # Switched off behind the agent's back while it runs: the backfill turns it back on.
    fx.db.t["agents"][0]["status"] = "active"
    assert asyncio.run(triggers.ensure_required_everywhere()) == 1
    assert fx.toggled[-1] == ("9001", True)


def test_onboarding_writes_it_alongside_the_agents_own(fx, monkeypatch):
    fx.db.t["triggers"] = []
    fx.db.t["trigger_templates"] = [{"id": "geopolitics-conflict-diplomacy", "name": "Geo", "description": "",
                                     "form": triggers.REQUIRED_TRIGGER["form"]}]

    async def complete_json(**_):
        return {"agent_name": "Desk", "triggers": [{
            "topic": "Iran", "template_id": "geopolitics-conflict-diplomacy", "name": "Iran Strike Watch",
            "description": "d", "thesis_text": "t", "news_types": ["Reuters"],
            "condition_groups": [{"id": "core", "news_score_min": 70, "keywords": ["IRGC", "Hormuz"]}]}]}

    monkeypatch.setattr(triggers.llm, "complete_json", complete_json)
    _, rows = asyncio.run(triggers.build_triggers(user_id=USER, agent_id=AGENT, topics=[{"label": "Iran"}], topic_markets={}))
    assert sorted(r["name"] for r in rows) == ["Geopolitics – Conflict & Diplomacy Watch", "Iran Strike Watch"]
    assert sum(triggers.is_required(r) for r in rows) == 1
    assert all(r["provider_status"] == "registered" for r in rows)


def test_card_carries_the_news_link_and_the_trigger_that_fired():
    card = {"id": "c1", "event_id": "e1", "condition_id": "c", "title": "Q?", "outcome": "No", "token_id": "t",
            "events": {"headline": "Strike reported", "url": "https://reuters.com/x", "news_source": "Reuters",
                       "source": "fleet", "triggers": {"name": "Geopolitics – Conflict & Diplomacy Watch"}}}
    out = feed.serialize(card, book=None, saved=False)
    assert out["event"]["url"] == "https://reuters.com/x" and out["event"]["source"] == "Reuters"
    assert out["event"]["trigger"] == "Geopolitics – Conflict & Diplomacy Watch"


def test_nothing_but_newsliquid_can_wake_the_agent():
    from app.agent import onboarding, pipeline
    from app.fleet import dispatcher
    from app.main import app

    paths = set(app.openapi()["paths"])
    assert not any("simulate" in p for p in paths)
    assert not hasattr(dispatcher, "inject_event") and not hasattr(pipeline, "create_event")
    assert "first_events" not in [k for k, _ in onboarding.STEPS]
