"""The agent's two workers, on one model (gpt-6-sol, high reasoning effort).

1. Research worker (``app.agent.research``): woken by
   - a news event  -> discovers markets and commits 3-4 cards;
   - a right swipe -> researches the trade and refines memory, thesis and preferences.
   Passes (left swipes) and scrolling never wake it and never touch memory.
2. Book worker (``app.trading.watcher``): prices open positions and exits on take
   profit, stop loss, time limit or resolution. It never opens positions.

Wakes run in this API process today. ``dispatch`` is the single seam to move
them into a sandbox (e.g. Blaxel) later without changing callers.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from app.agent import matcher
from app.agent.research import learn, news
from app.store import agent_run
from app.tasks import spawn

logger = logging.getLogger(__name__)


def harness_enabled() -> bool:
    return os.getenv("RESEARCH_HARNESS", "1").strip().lower() not in {"0", "false", "no"}


async def news_wake(event: dict[str, Any]) -> list[dict[str, Any]]:
    """Research worker, news wake. Falls back to the one-call matcher when the harness is off."""
    if not harness_enabled():
        return await matcher.match_event(event)
    async with agent_run(event["user_id"], "research_news", event["id"]) as run:
        cards, audit = await news.run(event)
        run["summary"] = f"{len(cards)} markets for: {(event.get('headline') or '')[:120]}"
        run["output"] = {"cards": [c["id"] for c in cards], "audit": audit}
    return cards


# -- right-swipe wakes: one in flight per user, later swipes coalesce --------------

_running: set[str] = set()
_pending: dict[str, list[tuple[str, str | None]]] = {}


def right_swipe(user_id: str, card_id: str, position_id: str | None) -> None:
    """Queue a right-swipe wake. Swipes during a running wake are learned from together next."""
    _pending.setdefault(user_id, []).append((card_id, position_id))
    if user_id not in _running:
        _running.add(user_id)
        spawn(_drain(user_id), name=f"learn-{user_id}")


async def _drain(user_id: str) -> None:
    try:
        while _pending.get(user_id):
            batch = _pending.pop(user_id)
            cards = list(dict.fromkeys(c for c, _ in batch))
            positions = [p for _, p in batch if p]
            try:
                async with agent_run(user_id, "research_right_swipe", ",".join(cards)[:200]) as run:
                    audit = await learn.run(user_id, cards, positions)
                    run["summary"] = audit.get("learned") or audit.get("skipped") or "memory refined"
                    run["output"] = audit
            except Exception:  # noqa: BLE001 - logged by agent_run; keep draining
                logger.exception("right-swipe wake failed for %s", user_id)
            await asyncio.sleep(0)
    finally:
        _running.discard(user_id)
