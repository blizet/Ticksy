"""Calls into the main event-dispatcher (same headers as main's app/fleet/ingestion_client.py).

The Blaxel private gateway strips ``Authorization``, so the dispatcher token also
rides in ``X-Conduence-Auth`` and the gateway gets ``X-Blaxel-Authorization``.
"""
from __future__ import annotations

import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)


class DispatcherError(RuntimeError):
    pass


def _headers() -> dict[str, str]:
    s = get_settings()
    headers = {"Content-Type": "application/json"}
    if s.blaxel_gateway_token:
        headers["X-Blaxel-Authorization"] = f"Bearer {s.blaxel_gateway_token}"
        if s.blaxel_workspace:
            headers["X-Blaxel-Workspace"] = s.blaxel_workspace
    if s.event_dispatcher_auth_token:
        headers["Authorization"] = f"Bearer {s.event_dispatcher_auth_token}"
        headers["X-Conduence-Auth"] = f"Bearer {s.event_dispatcher_auth_token}"
    return headers


async def _post(path: str, body: dict[str, Any], *, timeout: float = 10.0) -> dict[str, Any]:
    base = get_settings().event_dispatcher_url
    if not base:
        raise DispatcherError("EVENT_DISPATCHER_URL is not set.")
    async with httpx.AsyncClient(timeout=timeout) as http:
        res = await http.post(f"{base}{path}", headers=_headers(), json=body)
    if res.status_code >= 400:
        raise DispatcherError(f"dispatcher {path} -> {res.status_code}: {res.text[:200]}")
    try:
        return res.json()
    except ValueError:
        return {}


async def reload() -> dict[str, Any]:
    """Re-hydrate routes, configs and books from Supabase now (else within ROUTE_RECONCILE_SECONDS)."""
    return await _post("/state/refresh", {"action": "reload"}, timeout=30.0)


async def agent_status(agent_id: str, status: str) -> dict[str, Any]:
    return await _post("/state/refresh", {"action": "agent_status", "agent_id": agent_id, "agent_status": status})


async def remove_agent(agent_id: str) -> dict[str, Any]:
    return await _post("/state/refresh", {"action": "remove_agent", "agent_id": agent_id})


async def push_positions(agent_id: str, user_id: str, open_positions: list[dict[str, Any]]) -> bool:
    """Replace the agent's book in the dispatcher (it rides in every wake envelope)."""
    body = {
        "agent_id": agent_id,
        "user_id": user_id,
        "open_positions": open_positions,
        # Strictly increasing and above the hydrate's millisecond config versions, like main's outbox.
        "position_version": time.time_ns(),
    }
    try:
        res = await _post("/internal/positions", body)
    except (DispatcherError, httpx.HTTPError) as exc:
        logger.warning("positions push failed for %s: %s", agent_id, exc)
        return False
    return bool(res.get("ok", True))


async def inject_event(provider_strategy_id: int, *, headline: str, url: str | None = None, name: str = "") -> dict[str, Any]:
    """Fire a NewsLiquid-shaped ``strategy.triggered`` frame through the dispatcher (POST /events/trigger).

    The envelope's headline is ``params.text`` (wake_envelope.build_envelope), and the
    event id is derived from ``params.id``, so each injection is a distinct event.
    """
    params = {
        "id": f"sim-{uuid.uuid4().hex[:20]}",
        "text": headline[:500],
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "strategy": {"id": int(provider_strategy_id), "name": name or "simulated"},
    }
    if url:
        params["link"] = url
    return await _post("/events/trigger", {"params": params}, timeout=15.0)
