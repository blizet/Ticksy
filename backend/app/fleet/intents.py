"""POST /api/internal/trading/paper-intents: what the main worker's decisions do here.

Every agent runs with ``trading_mode: paper`` in its config, so the worker sends all
of its operations here synchronously (research entries at commit; book exits and
adjustments mid-wake and at commit). We answer in main's ``PaperBooking`` shape:
``{"ok": true, "booked": {"opened": [], "closed": [...], "adjusted": [...]}}``.

  enter   -> a swipe card (never booked: ``opened`` stays empty, so the worker's book
             only ever holds trades the user approved)
  exit    -> the position is closed now (paper fill, or a live FAK sell)
  adjust  -> take-profit / stop-loss / thesis / conviction revised (a revision is kept)

Operations are idempotent on (agent_id, operation_id): the early flush and the final
commit can carry the same exit, and the worker retries on 5xx. A replay acts on nothing
and reports nothing, exactly like main's ``book_paper_intent``.
Never answer 4xx for "not booked": the worker treats >=400 as a failed run.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Any

from app.config import get_settings
from app.db import db, eq, in_
from app.fleet import book
from app.hedera import reasoning_sha256
from app.polymarket import clob, gamma, smart_money
from app.store import notify
from app.tasks import spawn

logger = logging.getLogger(__name__)

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
RIDE_TP, RIDE_SL = 0.99, 0.01  # an empty exit plan means "ride to resolution" (main's semantics)
_locks: dict[str, asyncio.Lock] = {}


class IntentError(Exception):
    """A malformed request: answered 400 (the worker drops it instead of retrying)."""


def _held(yes_price: Any, side: str) -> float | None:
    try:
        p = float(yes_price)
    except (TypeError, ValueError):
        return None
    return round(1.0 - p, 6) if side == "no" else round(p, 6)


def _levels(exit_conditions: Any) -> tuple[float | None, float | None]:
    tp = sl = None
    for rule in exit_conditions or []:
        if not isinstance(rule, dict):
            continue
        try:
            threshold = float(rule.get("threshold"))
        except (TypeError, ValueError):
            continue
        kind = str(rule.get("type") or "").lower()
        if kind == "take_profit":
            tp = threshold
        elif kind == "stop_loss":
            sl = threshold
    return tp, sl


def _first_sentence(text: str, limit: int = 140) -> str:
    text = " ".join(str(text or "").split())
    m = re.match(r"(.+?[.!?])(\s|$)", text)
    line = m.group(1) if m else text
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def _hours_to(end_date: Any) -> float | None:
    if not end_date:
        return None
    try:
        end = datetime.fromisoformat(str(end_date).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (end - datetime.now(timezone.utc)).total_seconds() / 3600


async def _done(agent_id: str, operation_id: str) -> dict[str, Any] | None:
    row = await db().one("fleet_operations", [("agent_id", eq(agent_id)), ("operation_id", eq(operation_id))])
    return row["result"] if row else None


async def _record(agent_id: str, user_id: str, intent_id: str, run_id: str, op: dict[str, Any], result: dict[str, Any]) -> None:
    await db().insert(
        "fleet_operations",
        {"agent_id": agent_id, "operation_id": op["operation_id"], "intent_id": intent_id, "user_id": user_id,
         "run_id": run_id, "kind": op.get("kind"), "result": result},
        upsert=True,
        on_conflict="agent_id,operation_id",
    )


async def ensure_event(event_id: str, *, user_id: str, agent_id: str, trigger_id: str | None, headline: str | None) -> None:
    trig = trigger_id if trigger_id and UUID_RE.match(str(trigger_id)) else None
    if trig and not await db().one("triggers", [("id", eq(trig))], columns="id"):
        trig = None
    await db().insert(
        "events",
        {"id": event_id, "user_id": user_id, "agent_id": agent_id, "trigger_id": trig, "source": "fleet",
         "headline": (headline or "News event")[:280], "status": "matching"},
        upsert=True,
        on_conflict="id",
        ignore_duplicates=True,
    )


# ------------------------------------------------------------------ enter -> card


async def _enter(op: dict[str, Any], ctx: dict[str, Any], agent: dict[str, Any], rank: int) -> dict[str, Any]:
    user_id = str(agent["user_id"])
    cid = str(op.get("condition_id") or "").strip()
    side = "no" if str(op.get("side") or "").upper() == "NO" else "yes"
    held = await db().select(
        "positions",
        [("user_id", eq(user_id)), ("condition_id", eq(cid)), ("status", in_(["pending", "open", "closing"]))],
        columns="id",
    )
    if held:
        return {"skipped": "already held"}
    markets = await gamma.markets_by_conditions([cid])
    market = markets.get(cid) or next((m for k, m in markets.items() if k.lower() == cid.lower()), None)
    if not market or len(market.get("token_ids") or []) < 2:
        return {"skipped": "market not found"}
    index = 1 if side == "no" else 0
    outcome = market["outcomes"][index]
    token_id = market["token_ids"][index]
    # One live card per market and side: a later wake re-suggesting it refreshes nothing.
    dup = await db().select(
        "cards", [("user_id", eq(user_id)), ("condition_id", eq(market["condition_id"])), ("outcome", eq(outcome)),
                  ("order", "created_at.desc"), ("limit", "1")], columns="id,created_at")
    if dup:
        swiped = await db().one("swipes", [("user_id", eq(user_id)), ("card_id", eq(dup[0]["id"]))], columns="id")
        if not swiped:
            return {"skipped": "already suggested", "card_id": dup[0]["id"]}

    entry = _held(op.get("entry_price"), side)
    try:
        book_now = await clob.book(token_id)
        ask = book_now.best_ask
    except Exception:  # noqa: BLE001
        ask = None
    entry = entry if entry is not None else ask
    if entry is None or not 0 < entry < 1:
        return {"skipped": "no price"}
    tp, sl = _levels(op.get("exit_conditions"))
    tp = tp if tp is not None and tp > entry else RIDE_TP
    sl = sl if sl is not None and sl < entry else RIDE_SL
    hours_left = _hours_to(market.get("end_date"))
    time_limit = int(max(6, min(720, (hours_left - 1) if hours_left else 168)))
    s = get_settings()
    max_stake = float(agent.get("max_stake_usd") or s.max_stake_usd)
    stake = round(max(1.0, min(float(op.get("stake_usd") or agent.get("stake_usd") or s.default_stake_usd), max_stake)), 2)
    rationale = str(op.get("rationale") or "")
    reasoning = {
        "schema": "conduence.reasoning.fleet.v1",
        "agent_id": str(agent["id"]),
        "model": s.llm_model,
        "reasoning_effort": s.llm_reasoning_effort,
        "runtime": "conduence orchestrator-worker (main image)",
        "event": {"id": ctx["event_id"], "headline": op.get("entry_event_headline")},
        "run_id": ctx.get("run_id"),
        "intent_id": ctx.get("intent_id"),
        "operation_id": op["operation_id"],
        "market": {"condition_id": market["condition_id"], "question": market["question"], "outcome": outcome,
                   "token_id": token_id},
        "decision": {
            "side": side.upper(), "entry_price_yes": op.get("entry_price"), "max_entry_price": op.get("max_entry_price"),
            "agent_entry": entry, "target_price": tp, "stop_loss": sl, "exit_conditions": op.get("exit_conditions"),
            "stake_usd": stake, "worker_stake_usd": op.get("stake_usd"), "confidence": op.get("confidence"),
            "estimated_probability": op.get("estimated_probability"), "time_limit_hours": time_limit,
        },
        "rationale": rationale,
        "evidence_ids": op.get("evidence_ids") or [],
        "memory_path": op.get("memory_path"),
    }
    row = {
        "event_id": ctx["event_id"],
        "user_id": user_id,
        "agent_id": agent["id"],
        "rank": rank,
        "condition_id": market["condition_id"],
        "market_id": market.get("market_id"),
        "market_slug": market.get("slug") or op.get("slug"),
        "event_slug": market.get("event_slug"),
        "title": str(market.get("question") or op.get("question") or "")[:300],
        "outcome": outcome,
        "token_id": token_id,
        "outcome_index": index,
        "image": market.get("image"),
        "end_date": market.get("end_date"),
        "tick_size": market.get("tick_size"),
        "min_size": market.get("min_size"),
        "neg_risk": market.get("neg_risk"),
        "agent_entry": entry,
        "price_at_suggest": ask,
        "target_price": tp,
        "stop_loss": sl,
        "time_limit_hours": time_limit,
        "stake_usd": stake,
        "confidence": op.get("confidence"),
        "estimated_probability": op.get("estimated_probability"),
        "quote": _first_sentence(rationale),
        "rationale": rationale[:1500],
        "tags": [str(t)[:60] for t in (op.get("tags") or [])][:6],
        "reasoning": reasoning,
        "reasoning_sha256": reasoning_sha256(reasoning),
        "hcs_status": "pending" if s.hedera_ready else "unconfigured",
        "source": "fleet",
        "run_id": ctx.get("run_id"),
        "intent_id": ctx.get("intent_id"),
        "operation_id": op["operation_id"],
        "worker_position_id": op.get("position_id"),
        "exit_plan": op.get("exit_conditions") or [],
        "memory_path": op.get("memory_path"),
    }
    card = (await db().insert("cards", row, upsert=True, on_conflict="operation_id"))[0]
    spawn(_smart_money(card["id"], market), name=f"card-sm-{card['id']}")
    return {"card_id": card["id"]}


async def _smart_money(card_id: str, market: dict[str, Any]) -> None:
    try:
        sm = await smart_money.smart_money(market["condition_id"], market["outcomes"])
        await db().update("cards", {"smart_money": sm}, [("id", eq(card_id))])
    except Exception:  # noqa: BLE001
        logger.info("smart money unavailable for card %s", card_id)


# ------------------------------------------------------------------ book operations


async def _find_position(user_id: str, op: dict[str, Any]) -> dict[str, Any] | None:
    pid = str(op.get("position_id") or "").strip()
    if pid:
        rows = await db().select("positions", [("user_id", eq(user_id)), ("worker_position_id", eq(pid))])
        if not rows and pid.startswith("pos-"):
            rows = await db().select("positions", [("user_id", eq(user_id)), ("id", eq(pid[4:]))])
        if rows:
            return rows[0]
    cid = str(op.get("condition_id") or "").strip().lower()
    if cid:
        rows = await db().select("positions", [("user_id", eq(user_id)), ("status", in_(["open", "closing", "pending"])),
                                               ("order", "created_at.desc")])
        for r in rows:
            if str(r["condition_id"]).lower() == cid:
                return r
    return None


def _revision(position: dict[str, Any], ctx: dict[str, Any], op: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    before = {k: position.get(k) for k in ("target_price", "stop_loss", "current_thesis", "current_conviction")}
    entry = {"at": datetime.now(timezone.utc).isoformat(), "run_id": ctx.get("run_id"), "event_id": ctx.get("event_id"),
             "kind": op.get("kind"), "rationale": op.get("rationale") or "", "before": before, "after": after}
    return [*(position.get("revisions") or []), entry][-30:]


async def _exit(op: dict[str, Any], ctx: dict[str, Any], agent: dict[str, Any]) -> dict[str, Any]:
    from app.trading import execution

    user_id = str(agent["user_id"])
    position = await _find_position(user_id, op)
    ref = {"position_id": op.get("position_id") or "", "condition_id": op.get("condition_id") or ""}
    if not position:
        return {"closed": {**ref, "realized_pnl_usd": 0.0}, "note": "no such position"}
    if position["status"] in {"closed", "cancelled", "failed"}:
        return {"closed": {**ref, "realized_pnl_usd": float(position.get("realized_pnl") or 0)}, "note": "already closed"}
    await db().update("positions", {"revisions": _revision(position, ctx, op, {"exit": op.get("reason")})},
                      [("id", eq(position["id"]))])
    closed = None
    if op.get("exit_criteria"):  # the book check found it resolved / cancelled: settle like the watcher does
        from app.trading.watcher import watcher

        market = (await gamma.markets_by_conditions([position["condition_id"]])).get(position["condition_id"])
        if market and market.get("closed"):
            await watcher._resolve(position, market)
            closed = await db().one("positions", [("id", eq(position["id"]))]) or position
    if closed is None:
        if position["status"] == "pending":
            await db().update("positions", {"status": "cancelled", "exit_reason": "agent_exit"}, [("id", eq(position["id"]))])
            closed = {**position, "status": "cancelled", "realized_pnl": 0}
        else:
            closed = await execution.close_position(position, "agent_exit")
    await notify(
        user_id, "agent_exit",
        f"Your agent closed {position.get('outcome')} · {position.get('title')}"[:200],
        str(op.get("rationale") or op.get("reason") or "")[:400],
        {"position_id": position["id"], "run_id": ctx.get("run_id")},
    )
    return {"closed": {**ref, "realized_pnl_usd": float(closed.get("realized_pnl") or 0)}, "status": closed.get("status")}


async def _adjust(op: dict[str, Any], ctx: dict[str, Any], agent: dict[str, Any]) -> dict[str, Any]:
    from app.trading import execution

    user_id = str(agent["user_id"])
    position = await _find_position(user_id, op)
    if not position or position["status"] not in {"open", "pending"}:
        return {"skipped": "no open position"}
    values: dict[str, Any] = {}
    conditions = op.get("exit_conditions")
    if conditions is not None:  # omitted keeps the levels; [] clears them (ride to resolution)
        tp, sl = _levels(conditions)
        entry = float(position.get("avg_fill_price") or position.get("entry_price") or 0.5)
        values["target_price"] = tp if tp is not None and tp > entry else RIDE_TP
        values["stop_loss"] = sl if sl is not None and sl < entry else RIDE_SL
        values["exit_plan"] = conditions
    thesis = str(op.get("thesis") or "").strip() or str(op.get("rationale") or "").strip()
    if thesis:
        values["current_thesis"] = thesis[:2000]
    if op.get("confidence") is not None:
        values["current_conviction"] = float(op["confidence"])
    if not values:
        return {"skipped": "nothing to change"}
    values["conviction_updated_at"] = datetime.now(timezone.utc).isoformat()
    values["conviction_run_id"] = ctx.get("run_id")
    values["revisions"] = _revision(position, ctx, op, {k: v for k, v in values.items() if k != "revisions"})
    updated = (await db().update("positions", values, [("id", eq(position["id"]))]))[0]
    if "target_price" in values and position["trading_mode"] == "live":
        await execution.replace_take_profit(updated)
    moved = []
    if "target_price" in values and abs(float(values["target_price"]) - float(position["target_price"])) > 1e-9:
        moved.append(f"TP {float(position['target_price']) * 100:.0f}¢→{float(values['target_price']) * 100:.0f}¢")
    if "stop_loss" in values and abs(float(values["stop_loss"]) - float(position["stop_loss"])) > 1e-9:
        moved.append(f"SL {float(position['stop_loss']) * 100:.0f}¢→{float(values['stop_loss']) * 100:.0f}¢")
    await notify(
        user_id, "agent_adjust",
        f"Your agent revised {position.get('outcome')} · {position.get('title')}"[:200],
        (" · ".join(moved) + " — " if moved else "") + str(op.get("rationale") or thesis)[:300],
        {"position_id": position["id"], "run_id": ctx.get("run_id")},
    )
    card = await db().one("cards", [("id", eq(updated["card_id"]))]) if updated.get("card_id") else None
    view = book.row_for(updated, str(agent["id"]), card)
    view["position_id"] = str(op.get("position_id") or view["position_id"])
    return {"adjusted": view}


# ------------------------------------------------------------------ entry point


async def handle(body: dict[str, Any]) -> dict[str, Any]:
    intent = body.get("execution_intent")
    if not isinstance(intent, dict):
        raise IntentError("execution_intent required")
    agent_id = str(body.get("agent_id") or intent.get("agent_id") or "")
    user_id = str(body.get("user_id") or intent.get("user_id") or "")
    if not UUID_RE.match(agent_id) or not UUID_RE.match(user_id):
        raise IntentError("agent_id and user_id must be uuids")
    agent = await db().one("agents", [("id", eq(agent_id))])
    if not agent or str(agent["user_id"]) != user_id:
        raise IntentError("unknown agent for this user")
    context = intent.get("context") or {}
    ctx = {"event_id": str(context.get("event_id") or ""), "run_id": str(body.get("run_id") or context.get("run_id") or ""),
           "intent_id": str(intent.get("intent_id") or "")}
    operations = [op for op in intent.get("operations") or [] if isinstance(op, dict) and op.get("operation_id")]
    booked: dict[str, list[dict[str, Any]]] = {"opened": [], "closed": [], "adjusted": []}
    cards: list[str] = []
    async with _locks.setdefault(agent_id, asyncio.Lock()):
        rank = 0
        for op in operations:
            kind = op.get("kind")
            if kind not in {"enter", "exit", "adjust"}:
                continue
            result = await _done(agent_id, op["operation_id"])
            if result is not None:
                # A replay books nothing and reports nothing (main's PaperBooking rule), so the
                # worker can never bank a realized P&L twice; the pushed book carries the state.
                continue
            if result is None:
                try:
                    if kind == "enter":
                        if not ctx["event_id"]:
                            continue
                        await ensure_event(ctx["event_id"], user_id=user_id, agent_id=agent_id,
                                           trigger_id=str(body.get("trigger_id") or ""), headline=op.get("entry_event_headline"))
                        result = await _enter(op, ctx, agent, rank)
                        rank += 1
                    elif kind == "exit":
                        result = await _exit(op, ctx, agent)
                    else:
                        result = await _adjust(op, ctx, agent)
                except Exception as exc:  # noqa: BLE001 - one bad op must not fail the worker's whole run
                    logger.exception("operation %s failed", op["operation_id"])
                    result = {"error": str(exc)[:300]}
                await _record(agent_id, user_id, ctx["intent_id"], ctx["run_id"], op, result)
            if result.get("closed"):
                booked["closed"].append(result["closed"])
            if result.get("adjusted"):
                booked["adjusted"].append(result["adjusted"])
            if result.get("card_id") and not result.get("skipped"):
                cards.append(result["card_id"])
    if cards:
        await db().update("events", {"status": "matched", "matched_at": datetime.now(timezone.utc).isoformat()},
                          [("id", eq(ctx["event_id"]))])
        await notify(user_id, "event", "New markets from the news",
                     f"Your agent found {len(cards)} market{'s' if len(cards) != 1 else ''} to act on.",
                     {"event_id": ctx["event_id"]})
    if booked["closed"] or booked["adjusted"]:
        await book.sync(user_id)  # the dispatcher has the new book before the worker moves on (main does the same)
    return {"ok": True, "booked": booked, "cards": cards}
