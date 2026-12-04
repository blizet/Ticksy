"""NewsLiquid WebSocket consumer: strategy.triggered frames -> the events pipeline.

The socket pushes ``strategy.triggered`` for every strategy owned by the token's
account. We send ``news.unsubscribe`` once after connecting so a leftover feed
subscription does not flood us, and never ``news.subscribe``.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

from app.config import get_settings
from app.newsliquid.payload import stable_event_id

logger = logging.getLogger(__name__)

PING_INTERVAL_S = 30
PING_TIMEOUT_S = 90
OPEN_TIMEOUT_S = 20
MAX_BACKOFF_S = 60

OnTrigger = Callable[[dict[str, Any]], Awaitable[None]]


class NewsLiquidStream:
    def __init__(self, on_trigger: OnTrigger) -> None:
        self._on_trigger = on_trigger
        self._task: asyncio.Task | None = None
        self._seen: OrderedDict[str, float] = OrderedDict()
        self.connected = False
        self.last_frame_at: float | None = None
        self.frames = 0
        self.triggers = 0
        self.last_error: str | None = None

    def status(self) -> dict[str, Any]:
        return {
            "connected": self.connected,
            "frames": self.frames,
            "triggers": self.triggers,
            "last_frame_age_s": round(time.time() - self.last_frame_at, 1) if self.last_frame_at else None,
            "last_error": self.last_error,
        }

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="newsliquid-wss")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None

    def _dedupe(self, key: str) -> bool:
        if key in self._seen:
            return True
        self._seen[key] = time.time()
        while len(self._seen) > 2000:
            self._seen.popitem(last=False)
        return False

    async def _run(self) -> None:
        import websockets

        settings = get_settings()
        url = f"{settings.newsliquid_wss_url}?token={settings.six551_token}"
        backoff = 1.0
        while True:
            try:
                async with websockets.connect(
                    url,
                    ping_interval=PING_INTERVAL_S,
                    ping_timeout=PING_TIMEOUT_S,
                    open_timeout=OPEN_TIMEOUT_S,
                    max_size=4 * 1024 * 1024,
                ) as ws:
                    self.connected = True
                    self.last_error = None
                    backoff = 1.0
                    logger.info("newsliquid wss connected")
                    try:
                        await ws.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "news.unsubscribe", "params": {}}))
                    except Exception as exc:  # noqa: BLE001
                        logger.debug("news.unsubscribe failed: %s", exc)
                    async for message in ws:
                        self.frames += 1
                        self.last_frame_at = time.time()
                        await self._handle(message)
            except asyncio.CancelledError:
                self.connected = False
                raise
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)[:200]
                logger.warning("newsliquid wss dropped: %s", exc)
            self.connected = False
            await asyncio.sleep(backoff + random.random())
            backoff = min(MAX_BACKOFF_S, backoff * 2)

    async def _handle(self, message: Any) -> None:
        try:
            payload = json.loads(message)
        except (TypeError, ValueError):
            return
        if not isinstance(payload, dict) or "result" in payload:
            return  # JSON-RPC replies to our own requests
        if str(payload.get("method") or "") != "strategy.triggered":
            return
        params = payload.get("params")
        if not isinstance(params, dict):
            return
        if self._dedupe(stable_event_id(params)):
            return
        self.triggers += 1
        try:
            await self._on_trigger(params)
        except Exception:  # noqa: BLE001
            logger.exception("strategy.triggered handler failed")
