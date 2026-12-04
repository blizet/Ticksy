"""Offline replays of whole research-worker wakes with scripted model and tool replies."""
from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest

from app.agent import matcher, memory, workers
from app.agent.research import learn, news, tools
from app.agent.research.state import WakeBudget, WakeState


class FakeDB:
    """Just enough PostgREST: eq./in. filters, upsert by on_conflict, no ordering guarantees."""

    def __init__(self) -> None:
        self.t: dict[str, list[dict[str, Any]]] = {}

    def _match(self, row: dict[str, Any], params: Any) -> bool:
        for key, value in params or []:
            if key in {"order", "limit", "or"} or not isinstance(value, str):
                continue
            if value.startswith("eq."):
                if str(row.get(key)).lower() != value[3:].lower():
                    return False
            elif value.startswith("in.("):
                if str(row.get(key)) not in value[4:-1].replace('"', "").split(","):
                    return False
        return True

    async def select(self, table, params=None, *, columns="*"):
        return [dict(r) for r in self.t.get(table, []) if self._match(r, params)]

    async def one(self, table, params=None, *, columns="*"):
        rows = await self.select(table, params)
        return rows[0] if rows else None

    async def insert(self, table, rows, *, upsert=False, on_conflict=None, ignore_duplicates=False):
        rows = rows if isinstance(rows, list) else [rows]
        out = []
        for row in rows:
            row = {"id": str(uuid.uuid4()), **row}
            if upsert and on_conflict:
                keys = on_conflict.split(",")
                for existing in self.t.get(table, []):
                    if all(existing.get(k) == row.get(k) for k in keys):
                        existing.update({k: v for k, v in row.items() if k != "id"})
                        out.append(dict(existing))
                        break
                else:
                    self.t.setdefault(table, []).append(row)
                    out.append(dict(row))
            else:
                self.t.setdefault(table, []).append(row)
                out.append(dict(row))
        return out

    async def update(self, table, values, params):
        hit = [r for r in self.t.get(table, []) if self._match(r, params)]
        for r in hit:
            r.update(values)
        return [dict(r) for r in hit]

    async def count(self, table, params=None):
        return len(await self.select(table, params))


def market(cid: str, question: str, yes: float = 0.4) -> dict[str, Any]:
    return {
        "condition_id": cid, "market_id": cid, "slug": cid, "event_slug": f"ev-{cid}", "event_title": question,
        "question": question, "outcomes": ["Yes", "No"], "token_ids": [f"{cid}-y", f"{cid}-n"], "prices": [yes, 1 - yes],
        "best_bid": yes - 0.01, "best_ask": yes, "change_1h": 0.0, "change_1d": 0.01, "change_1w": 0.02,
        "volume_24h": 50000, "liquidity": 20000, "end_date": "2027-03-01T00:00:00Z", "tick_size": 0.01, "min_size": 5,
        "neg_risk": False, "accepting_orders": True, "active": True, "closed": False, "order_book": True, "tags": [], "description": "",
    }


class Book:
    def __init__(self, ask: float) -> None:
        self.best_ask, self.best_bid = ask, ask - 0.01


@pytest.fixture
def env(monkeypatch):
    db = FakeDB()
    user = str(uuid.uuid4())
    db.t["agents"] = [{"id": "a1", "user_id": user, "stake_usd": 10, "max_stake_usd": 50, "thesis": "Old thesis", "preferences": ""}]
    db.t["memory_nodes"] = [{"id": "n1", "user_id": user, "kind": "entity", "label": "Iran", "summary": "Talks stalled", "weight": 1.2, "meta": {}}]
    db.t["memory_edges"] = []
    db.t["events"] = [{"id": "e1", "user_id": user, "agent_id": "a1", "trigger_id": None, "headline": "Oman says US-Iran talks resume Monday",
                       "summary": "", "news_source": "Reuters", "url": "https://n.test/1", "received_at": "2026-12-04T10:00:00Z", "status": "received"}]
    for mod in ("app.agent.research.news", "app.agent.research.learn", "app.agent.memory", "app.agent.matcher", "app.store"):
        monkeypatch.setattr(f"{mod}.db", lambda: db)
    hormuz, deal, oil = market("c-hormuz", "Hormuz closed by March?", 0.2), market("c-deal", "US-Iran deal by March?", 0.3), market("c-oil", "Oil above $90 in Jan?", 0.35)

    async def search_events(q, limit=8):
        return [{"title": "x", "slug": "x", "markets": []}] if q else []

    monkeypatch.setattr(tools.gamma, "search_events", search_events)
    monkeypatch.setattr(tools.gamma, "markets_of", lambda evs: [deal, oil] if evs else [])
    monkeypatch.setattr(tools.gamma, "list_events", lambda **k: asyncio.sleep(0, []))
    monkeypatch.setattr(news.gamma, "markets_by_conditions", lambda ids: asyncio.sleep(0, {}))
    monkeypatch.setattr(tools.clob, "book", lambda tok, fresh=False: asyncio.sleep(0, Book(0.3)))
    monkeypatch.setattr(tools.clob, "price_history", lambda tok, **k: asyncio.sleep(0, [(1, 0.28), (2, 0.3)]))
    monkeypatch.setattr(matcher.clob, "books", lambda toks: asyncio.sleep(0, {t: Book(0.3) for t in toks}))
    monkeypatch.setattr(matcher.smart_money, "smart_money", lambda cid, outs: asyncio.sleep(0, {"summary": "none", "lean": None}))
    monkeypatch.setattr(matcher, "find_candidates", lambda ev, tr: asyncio.sleep(0, [hormuz]))
    monkeypatch.setattr("app.agent.matcher.get_settings", lambda: type("S", (), {"default_stake_usd": 10, "max_stake_usd": 100, "llm_model": "gpt-6-sol", "llm_reasoning_effort": "high", "hedera_ready": False})())
    monkeypatch.setattr("app.agent.research.tools.get_settings", lambda: type("S", (), {"firecrawl_api_key": ""})())
    return {"db": db, "user": user}


def script(monkeypatch, replies: list[dict[str, Any]], seen: list[str]) -> None:
    async def complete_json(*, system, user, schema, name, **kw):
        seen.append(name)
        return replies.pop(0)

    monkeypatch.setattr("app.llm.complete_json", complete_json)


def pick(cid: str, **over: Any) -> dict[str, Any]:
    base = {"condition_id": cid, "outcome": "Yes", "relevance": 0.8, "confidence": 0.6, "priced_in": "not_priced_in",
            "agent_entry": 0.3, "target_price": 0.45, "stop_loss": 0.2, "time_limit_hours": 72, "quote": "q", "rationale": "r",
            "evidence": ["ev2"], "tags": ["Iran"], "in_memory": False, "memory_refs": [], "memory_hops": None}
    return base | over


def test_repair_drops_ungrounded_followups_urls_and_repeats():
    state = WakeState(kind="news", user_id="u", agent={}, memory={"nodes": [], "edges": []})
    state.markets.record(market("c1", "Q"), "seed")
    calls = [
        {"tool": "market_snapshot", "args_json": '{"condition_id": "c1"}'},
        {"tool": "market_snapshot", "args_json": '{"condition_id": "c-unknown"}'},
        {"tool": "find_markets", "args_json": '{"query": "https://evil.test/x"}'},
        {"tool": "find_markets", "args_json": '{"query": "Iran nuclear talks"}'},
        {"tool": "find_markets", "args_json": '{"query": "iran nuclear talks"}'},
        {"tool": "place_order", "args_json": "{}"},
    ]
    out = tools.repair(state, calls)
    assert [c["tool"] for c in out] == ["find_markets", "market_snapshot"]  # discovery first
    assert {d["reason"] for d in state.dropped} >= {"condition_id was not returned by a discovery tool", "query must be keywords", "already called this wake", "tool not allowed"}


def test_budget_forces_commit():
    b = WakeBudget(max_llm_calls=4, max_tool_calls=10, deadline_s=60, reserved_llm_calls=1)
    assert b.can_gather()
    b.llm_calls = 2
    assert not b.can_gather() and b.exhausted_reason() == "model-call budget spent"


def test_stake_policy_outside_memory_keeps_stake():
    assert matcher.stake_multiplier(None) == 1.0
    assert matcher.stake_multiplier(1) == 1.0
    assert matcher.stake_multiplier(2) == 0.75
    assert matcher.stake_multiplier(3) == 0.5


def test_news_wake_discovers_outside_memory_and_commits(env, monkeypatch):
    seen: list[str] = []
    script(monkeypatch, [
        {"calls": [{"tool": "find_markets", "args_json": '{"query": "Iran deal"}', "why": "w"}]},
        {"narrative": "n", "route": "decide", "context_request": "", "top_markets": [
            {"condition_id": "c-deal", "why": "w", "priced_in": "partially", "in_memory": True, "memory_refs": ["Iran"], "memory_hops": 0},
            {"condition_id": "c-oil", "why": "w", "priced_in": "not_priced_in", "in_memory": False, "memory_refs": [], "memory_hops": None}]},
        {"act": "enter", "event_read": "talks resume", "question": "", "skip_reason": "", "picks": [
            pick("c-deal", in_memory=True, memory_refs=["Iran"], memory_hops=0), pick("c-oil", outcome="No", agent_entry=0.6, target_price=0.75, stop_loss=0.5),
            pick("c-made-up")]},
    ], seen)
    event = env["db"].t["events"][0]
    cards, audit = asyncio.run(news.run(event))
    assert seen == ["research_planner", "research_reasoner", "research_decider"]
    assert {c["condition_id"] for c in cards} == {"c-deal", "c-oil"}  # hallucinated market dropped
    oil = next(c for c in cards if c["condition_id"] == "c-oil")
    assert oil["reasoning"]["memory"]["in_memory"] is False and oil["reasoning"]["memory"]["stake_multiplier"] == 1.0
    assert audit["budget"]["llm_calls"] == 3 and audit["markets_seen"] >= 3


def test_news_wake_gather_loops_back_then_skips(env, monkeypatch):
    seen: list[str] = []
    script(monkeypatch, [
        {"calls": [{"tool": "find_markets", "args_json": '{"query": "Iran deal"}', "why": "w"}]},
        {"narrative": "n", "route": "request_context", "context_request": "Is Oman confirmed?", "top_markets": []},
        {"calls": [{"tool": "find_markets", "args_json": '{"query": "Oman mediation"}', "why": "w"}]},
        {"narrative": "already priced", "route": "decide", "context_request": "", "top_markets": [
            {"condition_id": "c-deal", "why": "w", "priced_in": "fully", "in_memory": True, "memory_refs": [], "memory_hops": 0}]},
        {"act": "skip", "event_read": "", "question": "", "skip_reason": "Fully priced in.", "picks": []},
    ], seen)
    cards, audit = asyncio.run(news.run(env["db"].t["events"][0]))
    assert cards == [] and audit["context_passes"] == 2
    assert env["db"].t["events"][0]["no_match_reason"] == "Fully priced in."


def test_right_swipe_wake_refines_memory(env, monkeypatch):
    db, user = env["db"], env["user"]
    db.t["cards"] = [{"id": "k1", "user_id": user, "title": "US-Iran deal by March?", "outcome": "No", "tags": ["Iran", "Oman"],
                      "rationale": "r", "agent_entry": 0.7, "target_price": 0.85, "stop_loss": 0.6, "time_limit_hours": 72,
                      "reasoning": {"event": {"headline": "talks"}}}]
    db.t["positions"] = [{"id": "p1", "user_id": user, "card_id": "k1", "status": "open", "target_price": 0.8, "stop_loss": 0.65, "time_limit_hours": 72}]
    db.t["swipes"], db.t["notifications"] = [], []
    seen: list[str] = []
    script(monkeypatch, [
        {"calls": [{"tool": "search_memory", "args_json": '{"query": "Iran"}', "why": "w"}]},
        {"nodes": [{"label": "Iran", "kind": "entity", "summary": "Talks resume via Oman", "weight_delta": 0.3},
                   {"label": "Oman mediation", "kind": "entity", "summary": "Oman hosts talks", "weight_delta": 0.2}],
         "edges": [{"src": "Oman mediation", "dst": "Iran", "relation": "influences", "rationale": "host", "weight": 0.7},
                   {"src": "Ghost", "dst": "Iran", "relation": "drives", "rationale": "x", "weight": 0.5}],
         "retire": [], "preferences": "- Fades deal deadlines\n- Tightens stops", "thesis": "New thesis", "learned": "You fade deal deadlines."},
    ], seen)
    audit = asyncio.run(learn.run(user, ["k1"], ["p1"]))
    assert seen == ["memory_planner", "memory_writer"]
    iran = next(n for n in db.t["memory_nodes"] if n["label"] == "Iran")
    assert iran["weight"] == pytest.approx(1.5) and iran["summary"] == "Talks resume via Oman"
    assert len(db.t["memory_edges"]) == 1  # edge to an unknown node is dropped
    assert db.t["agents"][0]["thesis"] == "New thesis" and "Fades" in db.t["agents"][0]["preferences"]
    assert db.t["notifications"][0]["kind"] == "learned"
    assert audit["memory"] == {"nodes": 2, "edges": 1, "retired": 0}


def test_right_swipes_coalesce_into_one_wake(monkeypatch):
    calls: list[tuple[str, list[str]]] = []

    async def fake_run(user_id, cards, positions):
        calls.append((user_id, cards))
        await asyncio.sleep(0.01)
        return {"learned": "ok"}

    class Run(dict):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(workers.learn, "run", fake_run)
    monkeypatch.setattr(workers, "agent_run", lambda *a, **k: Run())

    async def main():
        workers.right_swipe("u", "k1", "p1")
        await asyncio.sleep(0)
        workers.right_swipe("u", "k2", "p2")
        workers.right_swipe("u", "k3", "p3")
        await asyncio.sleep(0.1)

    asyncio.run(main())
    assert calls == [("u", ["k1"]), ("u", ["k2", "k3"])]


def test_left_swipe_route_never_touches_memory():
    import inspect

    from app.routes import cards

    assert "memory" not in inspect.getsource(cards.swipe).split('"""')[-1]
    assert not hasattr(memory, "apply_swipe")
