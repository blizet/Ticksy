"""Small shared DB helpers: profiles, agents, notifications, run logs."""
from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from app.db import db, eq

logger = logging.getLogger(__name__)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


async def get_profile(user_id: str) -> dict[str, Any] | None:
    return await db().one("profiles", [("user_id", eq(user_id))])


async def ensure_profile(user_id: str, *, display_name: str | None = None, email: str | None = None) -> dict[str, Any]:
    profile = await get_profile(user_id)
    if profile:
        return profile
    base = (display_name or (email or "").split("@")[0] or "trader").strip()
    handle = "".join(ch for ch in base.lower() if ch.isalnum())[:18] or "trader"
    handle = f"{handle}{user_id.replace('-', '')[:4]}"
    rows = await db().insert(
        "profiles",
        {"user_id": user_id, "display_name": display_name or base.title(), "handle": handle},
        upsert=True,
        on_conflict="user_id",
        ignore_duplicates=True,
    )
    return rows[0] if rows else (await get_profile(user_id) or {"user_id": user_id})


async def get_agent(user_id: str) -> dict[str, Any] | None:
    return await db().one("agents", [("user_id", eq(user_id))])


async def notify(user_id: str, kind: str, title: str, body: str = "", ref: dict[str, Any] | None = None) -> None:
    try:
        await db().insert(
            "notifications", {"user_id": user_id, "kind": kind, "title": title[:200], "body": body[:600], "ref": ref or {}}
        )
    except Exception:  # noqa: BLE001
        logger.exception("notification insert failed")


@asynccontextmanager
async def agent_run(user_id: str | None, kind: str, ref: str | None = None):
    """Log one agent step in agent_runs; the body sets ``run['summary']``/``run['output']``."""
    started = time.monotonic()
    run: dict[str, Any] = {"summary": None, "output": None}
    row_id = None
    try:
        rows = await db().insert("agent_runs", {"user_id": user_id, "kind": kind, "ref": ref, "status": "running"})
        row_id = rows[0]["id"] if rows else None
    except Exception:  # noqa: BLE001
        logger.debug("agent_runs insert failed", exc_info=True)
    try:
        yield run
    except Exception as exc:
        if row_id:
            try:
                await db().update(
                    "agent_runs",
                    {
                        "status": "failed",
                        "error": str(exc)[:500],
                        "finished_at": now_iso(),
                        "duration_ms": int((time.monotonic() - started) * 1000),
                    },
                    [("id", eq(row_id))],
                )
            except Exception:  # noqa: BLE001
                pass
        raise
    else:
        if row_id:
            try:
                await db().update(
                    "agent_runs",
                    {
                        "status": "ok",
                        "summary": (run.get("summary") or "")[:500] or None,
                        "output": run.get("output"),
                        "finished_at": now_iso(),
                        "duration_ms": int((time.monotonic() - started) * 1000),
                    },
                    [("id", eq(row_id))],
                )
            except Exception:  # noqa: BLE001
                pass
