"""Control-plane endpoints the main dispatcher and orchestrator-worker images call.

Paths, auth and response shapes match main's app/api/routers/internal_runtime.py
and internal_trading.py, so the images run unchanged:
  POST /api/internal/orchestrator-runs/{event_id}     worker run reports (and dispatcher "interrupted")
  POST /api/internal/orchestrator-runs/check-batch    legacy
  POST /api/internal/trading/paper-intents            every agent decision (we run agents as "paper")
  POST /api/internal/trading/spot-paper-intents       refused (409): prediction markets only
  POST /api/internal/agents/{agent_id}/unservable     dispatcher found no config: re-sync it
Auth: ``Authorization: Bearer <CONDUENCE_WAKE_AUTH_TOKEN>`` (also accepted in X-Conduence-Auth).
"""
from __future__ import annotations

import hmac
import logging
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from app.config import get_settings
from app.db import db, eq
from app.fleet import intents, provision, runs

logger = logging.getLogger(__name__)
router = APIRouter()


def _authorize(authorization: str | None, x_conduence_auth: str | None) -> None:
    token = get_settings().wake_auth_token
    if not token:
        raise HTTPException(503, "internal auth not configured")
    expected = f"Bearer {token}"
    for presented in (authorization, x_conduence_auth):
        if presented and hmac.compare_digest(presented.strip(), expected):
            return
    raise HTTPException(401, "unauthorized")


async def _json(request: Request) -> dict[str, Any]:
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "invalid JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(400, "JSON object required")
    return body


@router.post("/api/internal/orchestrator-runs/check-batch")
async def check_batch(request: Request, authorization: str | None = Header(None),
                      x_conduence_auth: str | None = Header(None)) -> dict[str, Any]:
    _authorize(authorization, x_conduence_auth)
    body = await _json(request)
    existing = []
    for pair in body.get("pairs") or []:
        if isinstance(pair, dict) and await db().one(
            "orchestrator_runs", [("trigger_id", eq(str(pair.get("trigger_id") or ""))),
                                  ("event_id", eq(str(pair.get("event_id") or "")))], columns="run_id"):
            existing.append(pair)
    return {"ok": True, "existing": existing}


@router.post("/api/internal/orchestrator-runs/{event_id}")
async def orchestrator_run(event_id: str, request: Request, authorization: str | None = Header(None),
                           x_conduence_auth: str | None = Header(None)) -> Any:
    _authorize(authorization, x_conduence_auth)
    body = await _json(request)
    try:
        return await runs.persist(event_id, body)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - 5xx makes the worker retry with backoff
        logger.exception("run persist failed for %s", event_id)
        return JSONResponse(status_code=502, content={"error": str(exc)[:300]})


@router.post("/api/internal/trading/paper-intents")
async def paper_intents(request: Request, authorization: str | None = Header(None),
                        x_conduence_auth: str | None = Header(None)) -> Any:
    _authorize(authorization, x_conduence_auth)
    body = await _json(request)
    try:
        return await intents.handle(body)
    except intents.IntentError as exc:
        raise HTTPException(400, str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        logger.exception("paper intent failed")
        return JSONResponse(status_code=502, content={"error": str(exc)[:300]})


@router.post("/api/internal/trading/spot-paper-intents")
async def spot_paper_intents(authorization: str | None = Header(None),
                             x_conduence_auth: str | None = Header(None)) -> JSONResponse:
    _authorize(authorization, x_conduence_auth)
    return JSONResponse(status_code=409, content={"error": "spot trading is not offered", "code": "spot_paper_refused"})


@router.post("/api/internal/agents/{agent_id}/unservable")
async def unservable(agent_id: str, authorization: str | None = Header(None),
                     x_conduence_auth: str | None = Header(None)) -> dict[str, Any]:
    _authorize(authorization, x_conduence_auth)
    agent = await db().one("agents", [("id", eq(agent_id))], columns="id,user_id")
    if not agent:
        return {"ok": True, "paused": False, "branch": "unknown", "reason": "no owner"}
    try:
        await provision.sync(str(agent["user_id"]))
    except Exception as exc:  # noqa: BLE001
        logger.warning("re-sync after unservable failed: %s", exc)
    return {"ok": True, "paused": False, "branch": "resolvable", "reason": "config re-synced"}
