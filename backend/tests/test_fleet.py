"""Control plane for the main images: provisioning, paper-intents (cards, exits, adjustments), run reports."""
from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.fleet import book, intents, provision, runs
from app.routes import internal
from tests.test_research import Book, FakeDB, market

USER = str(uuid.uuid4())
AGENT = str(uuid.uuid4())
TRIGGER = str(uuid.uuid4())


class RpcDB(FakeDB):
    def __init__(self) -> None:
        super().__init__()
        self.rpcs: list[tuple[str, dict]] = []

    async def rpc(self, fn, args):
        self.rpcs.append((fn, args))
        return 1


SETTINGS = SimpleNamespace(
    llm_model="gpt-6-sol", llm_reasoning_effort="high", hedera_ready=True, max_stake_usd=100.0, default_stake_usd=10.0,
    fleet_mode=True, fleet_tool_catalog=("find_markets", "websearch"), zep_ready=True, wake_auth_token="wake-secret",
)


@pytest.fixture
def fx(monkeypatch):
    db = RpcDB()
    db.t["agents"] = [{"id": AGENT, "user_id": USER, "name": "Desk", "status": "active", "stake_usd": 10, "max_stake_usd": 40,
                       "thesis": "Escalation is underpriced.", "preferences": "- Takes No on deals", "fleet_status": "provisioned"}]
    db.t["profiles"] = [{"user_id": USER, "topics": [{"label": "Iran", "kind": "tag"}]}]
    db.t["triggers"] = [{"id": TRIGGER, "agent_id": AGENT, "user_id": USER, "provider_strategy_id": "4242", "enabled": True,
                         "name": "Iran watch"}]
    for mod in ("app.fleet.intents", "app.fleet.provision", "app.fleet.runs", "app.fleet.book", "app.store",
                "app.routes.internal"):
        monkeypatch.setattr(f"{mod}.db", lambda: db)
    for mod in ("app.fleet.intents", "app.fleet.provision", "app.fleet.book", "app.routes.internal"):
        monkeypatch.setattr(f"{mod}.get_settings", lambda: SETTINGS)
    deal = market("c-deal", "US-Iran deal by March?", 0.7)
    monkeypatch.setattr(intents.gamma, "markets_by_conditions", lambda ids: asyncio.sleep(0, {"c-deal": deal}))
    monkeypatch.setattr(intents.clob, "book", lambda tok, fresh=False: asyncio.sleep(0, Book(0.31)))
    monkeypatch.setattr(intents.smart_money, "smart_money", lambda cid, outs: asyncio.sleep(0, {"lean": None}))
    monkeypatch.setattr(intents, "spawn", lambda coro, name="": coro.close())
    pushed: list[tuple] = []

    async def push(agent_id, user_id, positions):
        pushed.append((agent_id, positions))
        return True

    monkeypatch.setattr(book.dispatcher, "push_positions", push)
    enqueued: list[str] = []
    monkeypatch.setattr(runs.publisher, "enqueue", enqueued.append)
    return SimpleNamespace(db=db, pushed=pushed, enqueued=enqueued)


def _enter_body(op_id: str = "enter-1") -> dict:
    return {
        "user_id": USER, "agent_id": AGENT, "run_id": "run-1", "trigger_id": TRIGGER,
        "execution_intent": {
            "contract_version": "OrderIntentV1", "intent_id": "execution-abc", "user_id": USER, "agent_id": AGENT,
            "trading_mode": "paper", "context": {"event_id": f"nl-4242-aaa:{AGENT}", "run_id": "run-1"},
            "operations": [{
                "operation_id": op_id, "kind": "enter", "condition_id": "c-deal", "side": "NO", "stake_usd": 250.0,
                "max_entry_price": 0.35, "entry_price": 0.7,  # YES terms: the NO ask is 30c
                "exit_conditions": [{"type": "take_profit", "threshold": 0.45}, {"type": "stop_loss", "threshold": 0.2}],
                "rationale": "Talks resumed but the gap on enrichment is unchanged. A deal by March is overpriced.",
                "confidence": 0.62, "estimated_probability": 0.4, "evidence_ids": ["ev1"], "question": "US-Iran deal by March?",
                "slug": "c-deal", "position_id": "sim-0123456789ab", "entry_event_headline": "Oman says talks resume",
                "tags": ["Iran"], "memory_path": {"outside_memory": True},
            }],
        },
    }


def test_provision_writes_what_the_dispatcher_reads(fx, monkeypatch):
    monkeypatch.setattr(provision.zep_memory, "ensure_graph",
                        lambda uid, gid, name="": asyncio.sleep(0, (f"sb-{uid}-orchestrator-graph-{gid}", f"sb-{uid}-orchestrator-graph-{gid}-memory")))
    reloads = []
    monkeypatch.setattr(provision.dispatcher, "reload", lambda: asyncio.sleep(0, reloads.append(1) or {"ok": True}))
    out = asyncio.run(provision.sync(USER))
    reg = fx.db.t["agent_registry"][0]
    cfg = fx.db.t["agent_configs"][0]
    assert reg["agent_id"] == AGENT and reg["status"] == "Active" and reg["tool_catalog"] == ["find_markets", "websearch"]
    c = cfg["config"]
    assert c["agent_id"] == AGENT and c["model"] == "gpt-6-sol" and c["reasoning_effort"] == "high"
    assert c["memory_temperature"] == "high"  # memory guides, never refuses: trades outside memory
    assert c["trading_mode"] == "paper" and c["status"] == "Active" and c["user_prompt"]
    assert c["graphs"][0]["zep_user_id"].startswith(f"sb-{USER}-orchestrator-graph-")
    assert c["scoring_policy"]["starting_capital_usd"] * c["scoring_policy"]["max_stake_fraction"] == pytest.approx(40)
    assert "Takes No on deals" in c["user_prompt"]  # learned preferences reach the mandate
    fn, args = fx.db.rpcs[-1]
    assert fn == "reconcile_agent_trigger_routes" and args["p_routes"] == [
        {"trigger_id": TRIGGER, "provider_strategy_id": 4242, "enabled": True}]
    assert out["routes"] == 1 and reloads == [1]


def test_enter_becomes_a_card_never_a_booking(fx):
    res = asyncio.run(intents.handle(_enter_body()))
    assert res["ok"] and res["booked"] == {"opened": [], "closed": [], "adjusted": []}
    card = fx.db.t["cards"][0]
    assert card["outcome"] == "No" and card["token_id"] == "c-deal-n" and card["source"] == "fleet"
    assert card["agent_entry"] == pytest.approx(0.3)  # 1 - 0.7 YES
    assert card["target_price"] == 0.45 and card["stop_loss"] == 0.2
    assert card["stake_usd"] == 40  # worker's Kelly stake capped at the user's max
    assert card["worker_position_id"] == "sim-0123456789ab" and card["quote"].startswith("Talks resumed")
    assert fx.db.t["events"][0]["id"] == f"nl-4242-aaa:{AGENT}" and fx.db.t["events"][0]["status"] == "matched"
    # Redelivery (early flush + final commit, retries) never makes a second card.
    asyncio.run(intents.handle(_enter_body()))
    assert len(fx.db.t["cards"]) == 1


def _open_position(fx) -> dict:
    p = {"id": str(uuid.uuid4()), "user_id": USER, "card_id": None, "trading_mode": "paper", "condition_id": "c-deal",
         "token_id": "c-deal-n", "title": "US-Iran deal by March?", "outcome": "No", "stake_usd": 40, "shares": 130,
         "avg_fill_price": 0.3, "entry_price": 0.3, "target_price": 0.45, "stop_loss": 0.2, "time_limit_hours": 72,
         "status": "open", "worker_position_id": "sim-0123456789ab", "revisions": [], "created_at": "2026-12-05T10:00:00Z",
         "opened_at": "2026-12-05T10:00:00Z"}
    fx.db.t["positions"] = [p]
    return p


def test_book_adjustment_revises_levels_and_keeps_history(fx):
    p = _open_position(fx)
    body = _enter_body()
    body["execution_intent"]["context"]["event_id"] = f"nl-4242-bbb:{AGENT}:book"
    body["execution_intent"]["operations"] = [{
        "operation_id": "adjust-1", "kind": "adjust", "position_id": "sim-0123456789ab", "condition_id": "c-deal",
        "exit_conditions": [{"type": "take_profit", "threshold": 0.5}, {"type": "stop_loss", "threshold": 0.25}],
        "rationale": "Talks collapsed again; No is stronger.", "thesis": "No deal before March.", "confidence": 0.7}]
    res = asyncio.run(intents.handle(body))
    pos = fx.db.t["positions"][0]
    assert pos["target_price"] == 0.5 and pos["stop_loss"] == 0.25
    assert pos["current_thesis"] == "No deal before March." and pos["current_conviction"] == 0.7
    assert pos["revisions"][0]["before"]["target_price"] == 0.45 and pos["revisions"][0]["run_id"] == "run-1"
    view = res["booked"]["adjusted"][0]
    assert view["position_id"] == "sim-0123456789ab" and view["side"] == "no"
    assert view["entry_price"] == pytest.approx(0.7)  # YES terms for the worker
    assert view["exit_plan"] == [{"type": "take_profit", "threshold": 0.5}, {"type": "stop_loss", "threshold": 0.25}]
    # The dispatcher got the revised book before we answered.
    assert fx.pushed and fx.pushed[-1][1][0]["position_id"] == "sim-0123456789ab"
    assert p["id"] == pos["id"]


def test_book_exit_closes_the_position(fx, monkeypatch):
    _open_position(fx)
    closed = []

    async def close_position(position, reason, book=None):
        closed.append(reason)
        position = {**position, "status": "closed", "realized_pnl": 6.5}
        fx.db.t["positions"][0].update(position)
        return position

    monkeypatch.setattr("app.trading.execution.close_position", close_position)
    body = _enter_body()
    body["execution_intent"]["operations"] = [{"operation_id": "exit-1", "kind": "exit", "position_id": "sim-0123456789ab",
                                               "condition_id": "c-deal", "reason": "thesis_broken", "exit_price": 0.55,
                                               "rationale": "The deal is back on."}]
    res = asyncio.run(intents.handle(body))
    assert closed == ["agent_exit"]
    assert res["booked"]["closed"] == [{"position_id": "sim-0123456789ab", "condition_id": "c-deal", "realized_pnl_usd": 6.5}]
    # Replayed exit: no second sell, and nothing reported, so the worker never banks the P&L twice.
    res2 = asyncio.run(intents.handle(body))
    assert closed == ["agent_exit"] and res2["booked"] == {"opened": [], "closed": [], "adjusted": []}


def test_run_report_completes_cards_and_anchors_them(fx):
    asyncio.run(intents.handle(_enter_body()))
    event_id = f"nl-4242-aaa:{AGENT}"
    report = {
        "run": {"run_id": "run-1", "user_id": USER, "agent_id": AGENT, "trigger_id": TRIGGER, "event_id": event_id,
                "status": "completed", "final_action": "enter_position", "reasoning_summary": "Talks resumed; deal odds too high.",
                "context_snapshot": {"wake_role": "research", "model": {"used": "gpt-6-sol"}, "llm_call_trail": ["x" * 10]}},
        "decisions": [{"condition_id": "c-deal", "action": "enter_position", "edge": 0.1, "supporting_evidence_ids": ["ev2"]}],
        "evidence": [{"evidence_id": "ev1", "summary": "Oman hosts talks", "tool_name": "websearch"},
                     {"evidence_id": "ev2", "summary": "Enrichment gap unchanged", "tool_name": "search_news_advanced"}],
    }
    out = asyncio.run(runs.persist(event_id, report))
    assert out["inserted"] is True
    card = fx.db.t["cards"][0]
    r = card["reasoning"]
    assert r["event_read"].startswith("Talks resumed") and r["decision_record"]["edge"] == 0.1
    assert [e["id"] for e in r["evidence"]] == ["ev1", "ev2"]
    assert fx.enqueued == [card["id"]]
    assert "llm_call_trail" not in str(fx.db.t["orchestrator_runs"][0]["payload"])  # heavy snapshot trimmed
    again = asyncio.run(runs.persist(event_id, report))
    assert again["inserted"] is False and len(fx.db.t["orchestrator_runs"]) == 1 and fx.enqueued == [card["id"]]


def test_run_report_links_the_article_newsliquid_fired_on(fx):
    asyncio.run(intents.handle(_enter_body()))
    event_id = f"nl-4242-aaa:{AGENT}"
    frame = {"id": "n-77", "text": "Iran and US resume talks in Oman\nMore detail", "link": "https://www.reuters.com/world/iran-talks",
             "newsType": "Reuters", "createdAt": "2026-12-05T15:30:04Z", "strategy": {"id": 4242, "name": "Iran watch"}}
    report = {"run": {"run_id": "run-1", "user_id": USER, "agent_id": AGENT, "trigger_id": TRIGGER, "event_id": event_id,
                      "status": "completed", "context_snapshot": {"wake_role": "research"},
                      "event_details": {"source": "newsliquid", "headline": "Iran and US resume talks in Oman", "raw": frame}}}
    asyncio.run(runs.persist(event_id, report))
    event = next(e for e in fx.db.t["events"] if e["id"] == event_id)
    assert event["url"] == "https://www.reuters.com/world/iran-talks" and event["news_source"] == "Reuters"
    assert event["raw"]["strategy"]["id"] == 4242 and event["trigger_id"] == TRIGGER


def test_internal_auth_matches_main(fx):
    with pytest.raises(HTTPException) as e:
        internal._authorize(None, None)
    assert e.value.status_code == 401
    internal._authorize("Bearer wake-secret", None)
    internal._authorize(None, "Bearer wake-secret")  # behind the Blaxel gateway
