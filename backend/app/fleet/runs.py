"""POST /api/internal/orchestrator-runs/{event_id}: the worker's run report.

Stored idempotently on (trigger_id, event_id) like main's ledger (the worker
redelivers with backoff, from its journal sweep and on boot replay). For a
research wake it completes the cards its entries became: each card gets the
run's reasoning summary, its own decision record and the evidence it cited,
and that document is what gets anchored on Hedera.
The body of our answer is ignored by the worker; any status < 400 is an ack.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from app.db import db, eq
from app.fleet.intents import ensure_event
from app.hedera import publisher, reasoning_sha256
from app.newsliquid.payload import event_fields

logger = logging.getLogger(__name__)

KEEP_SNAPSHOT = ("loop_audit", "research_audit", "wake_role", "model", "graph_bindings_manifest", "stage_trace",
                 "wake_duration_ms")


def _headline(run: dict[str, Any]) -> str:
    details = run.get("event_details") or {}
    payload = details.get("payload") if isinstance(details.get("payload"), dict) else {}
    return str(details.get("headline") or payload.get("headline") or details.get("summary") or "")


def _slim(body: dict[str, Any]) -> dict[str, Any]:
    run = dict(body.get("run") or {})
    snapshot = run.pop("context_snapshot", None) or {}
    run["context"] = {k: snapshot.get(k) for k in KEEP_SNAPSHOT if k in snapshot}
    return {
        "run": run,
        "decisions": body.get("decisions") or ([body["decision"]] if body.get("decision") else []),
        "evidence": (body.get("evidence") or [])[:60],
        "tool_calls": len(body.get("tool_calls") or []),
        "conviction": body.get("conviction"),
        "execution_intent": body.get("execution_intent"),
    }


async def persist(event_id: str, body: dict[str, Any]) -> dict[str, Any]:
    run = body.get("run") if isinstance(body.get("run"), dict) else None
    if not run:
        raise ValueError("run required")
    event_id = str(run.get("event_id") or event_id)
    trigger_id = str(run.get("trigger_id") or "")
    existing = await db().one("orchestrator_runs", [("trigger_id", eq(trigger_id)), ("event_id", eq(event_id))],
                              columns="run_id")
    wake_role = str((run.get("context_snapshot") or {}).get("wake_role") or ("book" if event_id.endswith(":book") else "research"))
    slim = _slim(body)
    row = {
        "run_id": str(existing["run_id"] if existing else run.get("run_id") or f"run-{event_id}"),
        "user_id": str(run.get("user_id") or ""),
        "agent_id": str(run.get("agent_id") or ""),
        "trigger_id": trigger_id,
        "event_id": event_id,
        "wake_role": wake_role,
        "status": str(run.get("status") or "completed"),
        "action": str(run.get("final_action") or run.get("action") or ""),
        "reasoning_summary": str(run.get("reasoning_summary") or "")[:4000],
        "error": str(run.get("error") or "")[:2000],
        "error_class": str(run.get("error_class") or ""),
        "payload": slim,
        "completed_at": run.get("completed_at") or datetime.now(timezone.utc).isoformat(),
    }
    await db().insert("orchestrator_runs", row, upsert=True, on_conflict="trigger_id,event_id")
    if wake_role == "research" and row["agent_id"] and row["user_id"]:
        await _complete_research(event_id, run, slim)
    return {"ok": True, "run_id": row["run_id"], "event_id": event_id, "inserted": existing is None}


def _news(run: dict[str, Any]) -> dict[str, Any]:
    """The article behind the wake, out of the NewsLiquid frame the dispatcher put in event_details.raw."""
    details = run.get("event_details") if isinstance(run.get("event_details"), dict) else {}
    payload = details.get("payload") if isinstance(details.get("payload"), dict) else {}
    raw = details.get("raw") if isinstance(details.get("raw"), dict) else payload.get("raw")
    raw = raw if isinstance(raw, dict) else {}
    fields = event_fields(raw) if raw else {}
    url = fields.get("url") or details.get("source_url") or payload.get("source_url")
    values: dict[str, Any] = {
        "url": str(url)[:1000] if url else None,
        "news_source": fields.get("news_source"),
        "summary": fields.get("summary") if fields.get("summary") and fields.get("summary") != fields.get("headline") else None,
        "raw": {k: raw.get(k) for k in ("id", "text", "summary", "url", "link", "createdAt", "newsType", "engineType", "strategy")
                if raw.get(k) is not None} or None,
    }
    return {k: v for k, v in values.items() if v}


async def _complete_research(event_id: str, run: dict[str, Any], slim: dict[str, Any]) -> None:
    agent = await db().one("agents", [("id", eq(run["agent_id"]))], columns="id,user_id")
    if not agent or str(agent["user_id"]) != str(run["user_id"]):
        return
    await ensure_event(event_id, user_id=run["user_id"], agent_id=run["agent_id"], trigger_id=run.get("trigger_id"),
                       headline=_headline(run))
    news = _news(run)
    if news:  # the card links the article it came from
        await db().update("events", news, [("id", eq(event_id))])
    cards = await db().select("cards", [("event_id", eq(event_id)), ("source", "eq.fleet")])
    summary = str(run.get("reasoning_summary") or "")
    if not cards:
        failed = run.get("status") == "failed"
        await db().update(
            "events",
            {"status": "failed" if failed else "no_match",
             "error": str(run.get("error") or "")[:400] if failed else None,
             "no_match_reason": None if failed else (summary or "The agent found no market this news moves.")[:400],
             "matched_at": datetime.now(timezone.utc).isoformat()},
            [("id", eq(event_id))],
        )
        return
    decisions = {str(d.get("condition_id") or "").lower(): d for d in slim["decisions"] if isinstance(d, dict)}
    evidence = {str(e.get("evidence_id")): e for e in slim["evidence"] if isinstance(e, dict)}
    for card in cards:
        reasoning = dict(card.get("reasoning") or {})
        if reasoning.get("run"):
            continue  # already completed by an earlier delivery of this report
        decision = decisions.get(str(card["condition_id"]).lower()) or {}
        cited = [*(reasoning.get("evidence_ids") or []), *(decision.get("supporting_evidence_ids") or [])]
        reasoning["event"] = {**(reasoning.get("event") or {}), "headline": reasoning.get("event", {}).get("headline") or _headline(run)}
        reasoning["event_read"] = summary[:3000]
        reasoning["run"] = {
            "run_id": run.get("run_id"), "status": run.get("status"), "final_action": run.get("final_action"),
            "completed_at": run.get("completed_at"), "wake_duration_ms": run.get("wake_duration_ms"),
            "model": (slim["run"].get("context") or {}).get("model"),
        }
        reasoning["decision_record"] = {k: decision.get(k) for k in (
            "action", "estimated_prob", "market_implied_prob", "edge", "confidence", "expected_value", "side",
            "stake_usd", "reasoning_summary", "position_id") if k in decision}
        reasoning["evidence"] = [
            {"id": eid, "source": evidence[eid].get("source") or evidence[eid].get("tool_name"),
             "summary": str(evidence[eid].get("summary") or "")[:400], "polarity": evidence[eid].get("polarity")}
            for eid in dict.fromkeys(str(e) for e in cited) if eid in evidence
        ][:8]
        reasoning["loop_audit"] = (slim["run"].get("context") or {}).get("loop_audit")
        await db().update("cards", {"reasoning": reasoning, "reasoning_sha256": reasoning_sha256(reasoning)},
                          [("id", eq(card["id"]))])
        if card.get("hcs_status") == "pending":
            publisher.enqueue(card["id"])
