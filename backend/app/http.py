"""One shared async HTTP client for public APIs (Gamma, CLOB, Data API, Firecrawl...)."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

_client: httpx.AsyncClient | None = None

USER_AGENT = "conduence-mobile/0.1"


def client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(20.0, connect=10.0),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            limits=httpx.Limits(max_connections=40, max_keepalive_connections=20),
            follow_redirects=True,
        )
    return _client


async def aclose() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


async def get_json(url: str, *, params: Any = None, timeout: float | None = None) -> Any:
    resp = await client().get(url, params=params, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


async def post_json(url: str, body: Any, *, timeout: float | None = None, headers: dict | None = None) -> Any:
    resp = await client().post(url, json=body, timeout=timeout, headers=headers)
    resp.raise_for_status()
    return resp.json()


class TTLCache:
    """Small async memo: one in-flight fetch per key, values kept ``ttl_s`` seconds."""

    def __init__(self, ttl_s: float, max_items: int = 512) -> None:
        self._ttl = ttl_s
        self._max = max_items
        self._values: dict[str, tuple[float, Any]] = {}
        self._inflight: dict[str, asyncio.Future] = {}

    def peek(self, key: str) -> Any | None:
        hit = self._values.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        return None

    def put(self, key: str, value: Any) -> None:
        if len(self._values) >= self._max:
            oldest = min(self._values, key=lambda k: self._values[k][0])
            self._values.pop(oldest, None)
        self._values[key] = (time.monotonic() + self._ttl, value)

    async def get(self, key: str, fetch: Callable[[], Awaitable[Any]]) -> Any:
        hit = self.peek(key)
        if hit is not None:
            return hit
        pending = self._inflight.get(key)
        if pending is not None:
            return await asyncio.shield(pending)
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        self._inflight[key] = future
        try:
            value = await fetch()
        except BaseException as exc:
            future.set_exception(exc)
            future.exception()  # mark retrieved so a lone failure does not warn
            raise
        else:
            self.put(key, value)
            future.set_result(value)
            return value
        finally:
            self._inflight.pop(key, None)
