"""The agent's two workers, on one model (gpt-6-sol, high reasoning effort).

FLEET MODE (default when the dispatcher is configured; see FLEET.md): both workers are the
main Conduence images (event-dispatcher + orchestrator-worker), this module is not used,
and app/routes/internal.py is their control plane. What follows is LOCAL MODE, the
in-process port used for offline development.

1. Research worker (``app.agent.research``): woken by a news event; discovers the
   markets it moves and commits 3-4 cards (Load Context -> Reasoning -> Decision -> Commit).
2. Book worker (``app.trading.watcher``): prices open positions and exits on take
   profit, stop loss, time limit or resolution. It never opens positions.

Memory is not a worker's job: a right swipe goes straight to Shape
(``app.agent.shape``), the backend model that distills the card into memory.
Passes and scrolling never reach memory.
"""
from __future__ import annotations

import logging
import os
from typing import Any

from app.agent import matcher
from app.agent.research import news
from app.store import agent_run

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
