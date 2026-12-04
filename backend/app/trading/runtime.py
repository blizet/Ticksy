"""Where SDK calls run.

Privy signing is a blocking HTTP call made synchronously inside the SDK's async
code, so trading never runs on the API's event loop. Each user is pinned to one
shard thread with its own loop; clients are cached per user on that shard.
Only SDK work goes in here: database access stays on the main loop.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

from app.config import get_settings

logger = logging.getLogger(__name__)
T = TypeVar("T")


class _Shard:
    def __init__(self, index: int) -> None:
        self.loop = asyncio.new_event_loop()
        self.clients: dict[str, Any] = {}
        self.thread = threading.Thread(target=self._run, name=f"trading-shard-{index}", daemon=True)
        self.thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()


class TradingRuntime:
    def __init__(self, shards: int = 2) -> None:
        self._count = shards
        self._shards: list[_Shard] = []
        self._lock = threading.Lock()

    def _shard(self, user_id: str) -> _Shard:
        with self._lock:
            if not self._shards:
                self._shards = [_Shard(i) for i in range(self._count)]
        index = int(hashlib.sha256(user_id.encode()).hexdigest(), 16) % self._count
        return self._shards[index]

    async def run(self, wallet: dict[str, Any], fn: Callable[[Any], Awaitable[T]]) -> T:
        """Run ``fn(client)`` on the user's shard with their authenticated client."""
        shard = self._shard(str(wallet["user_id"]))
        future = asyncio.run_coroutine_threadsafe(self._call(shard, wallet, fn), shard.loop)
        return await asyncio.wrap_future(future)

    async def _call(self, shard: _Shard, wallet: dict[str, Any], fn: Callable[[Any], Awaitable[T]]) -> T:
        from app.trading.adapter import TradingClient
        from app.trading.privy import PrivyClient
        from app.trading.signer import PrivySigner

        user_id = str(wallet["user_id"])
        client = shard.clients.get(user_id)
        if client is None:
            s = get_settings()
            privy = PrivyClient(
                app_id=s.privy_app_id, app_secret=s.privy_app_secret, authorization_key=s.privy_authorization_key
            )
            signer = PrivySigner(privy, wallet_id=wallet["privy_wallet_id"], address=wallet["signer_address"])
            client = await TradingClient.create(signer)
            shard.clients[user_id] = client
        try:
            return await fn(client)
        except Exception:
            # Drop the session so the next call rebuilds it (expired creds, transport loss).
            stale = shard.clients.pop(user_id, None)
            if stale is not None:
                try:
                    await stale.aclose()
                except Exception:  # noqa: BLE001
                    pass
            raise

    async def aclose(self) -> None:
        for shard in self._shards:
            async def close_all(s: _Shard = shard) -> None:
                for client in list(s.clients.values()):
                    try:
                        await client.aclose()
                    except Exception:  # noqa: BLE001
                        pass
                s.clients.clear()

            try:
                await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(close_all(), shard.loop))
            except Exception:  # noqa: BLE001
                pass
            shard.loop.call_soon_threadsafe(shard.loop.stop)


runtime = TradingRuntime()
