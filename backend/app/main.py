"""Conduence API for the `conduence` terminal app.

Run from backend/:  uvicorn app.main:app --port 5000 --reload  (the CLI starts it for you)

Two worker modes (WORKER_MODE=auto|fleet|local):
  fleet  the main Conduence images do the work: the event-dispatcher owns the NewsLiquid
         socket and wakes orchestrator-worker sandboxes (research + book workers); this
         API is their control plane (app/routes/internal.py). Needs a public URL.
  local  everything in this process (NewsLiquid socket, research harness): offline dev.
"""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app import db as db_module
from app import http
from app.config import get_settings
from app.db import DBError
from app.newsliquid.wss import NewsLiquidStream
from app.routes import agent, cards, internal, meta, onboarding, social, trading

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("conduence")

stream: NewsLiquidStream | None = None


async def _prewarm_topics() -> None:
    from app.polymarket import umbrella

    for category in umbrella.CATEGORIES:
        try:
            await umbrella.topics(category["slug"])
        except Exception as exc:  # noqa: BLE001
            logger.warning("prewarm %s failed: %s", category["slug"], exc)


@asynccontextmanager
async def lifespan(_: FastAPI):
    global stream
    from app.agent.pipeline import ingest_newsliquid
    from app.hedera import publisher
    from app.tasks import cancel_all, spawn
    from app.trading.runtime import runtime
    from app.trading.watcher import watcher

    s = get_settings()
    missing = s.missing_required()
    if missing:
        logger.warning("missing required keys: %s", ", ".join(missing))
    spawn(_prewarm_topics(), name="prewarm-topics")
    if s.db_ready:
        publisher.start()
        if s.enable_watcher:
            watcher.start()
        # In fleet mode the dispatcher owns the NewsLiquid socket; a second one here would
        # wake the in-process harness too and every event would be researched twice.
        if s.enable_news_wss and s.wss_ready and not s.fleet_mode:
            stream = NewsLiquidStream(ingest_newsliquid)
            stream.start()
        if s.hedera_ready:
            spawn(_republish_pending(), name="hcs-backfill")
        spawn(_ensure_required_triggers(), name="required-triggers")
    logger.info("workers: %s", "fleet (main dispatcher + orchestrator-worker)" if s.fleet_mode else "local (in-process)")
    logger.info("trading mode: %s%s", s.trading_mode, " (KILL SWITCH ON)" if s.trading_kill_switch else "")
    try:
        yield
    finally:
        if stream:
            await stream.stop()
        await watcher.stop()
        await publisher.stop()
        await cancel_all()
        await runtime.aclose()
        await http.aclose()
        await db_module.aclose()


async def _ensure_required_triggers() -> None:
    """Every real user's agent carries the compulsory geopolitics trigger (app/agent/triggers.py)."""
    from app.agent.triggers import ensure_required_everywhere

    await asyncio.sleep(3)
    try:
        changed = await ensure_required_everywhere()
    except Exception:  # noqa: BLE001
        logger.exception("required trigger backfill failed")
        return
    if changed:
        logger.info("required geopolitics trigger added or repaired on %d agents", changed)


async def _republish_pending() -> None:
    """Cards whose HCS publish was interrupted by a restart go back on the queue."""
    from app.db import db
    from app.hedera import publisher

    await asyncio.sleep(5)
    try:
        rows = await db().select(
            "cards", [("hcs_status", "in.(pending,failed)"), ("order", "created_at.desc"), ("limit", "50")], columns="id"
        )
    except Exception:  # noqa: BLE001
        return
    for row in rows:
        publisher.enqueue(row["id"])


app = FastAPI(title="Conduence mobile API", version="0.1.0", lifespan=lifespan)


@app.exception_handler(DBError)
async def db_error(_: Request, exc: DBError) -> JSONResponse:
    logger.warning("db error: %s", exc)
    status = exc.status if 400 <= exc.status < 600 else 500
    if status in {401, 403}:
        status = 500  # our service key was refused; not the caller's fault
    return JSONResponse(status_code=status, content={"detail": str(exc)})


for module in (meta, onboarding, cards, trading, agent, social, internal):
    app.include_router(module.router)
