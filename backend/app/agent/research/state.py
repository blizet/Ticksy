"""Wake budget and state: what one wake has spent and gathered."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any


def _env_int(name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(os.getenv(name, default))))
    except ValueError:
        return default


@dataclass
class WakeBudget:
    """Provider calls, dispatched tools and a monotonic deadline (harness caps)."""

    max_llm_calls: int = field(default_factory=lambda: _env_int("RESEARCH_MAX_LLM_CALLS", 8, 3, 24))
    max_tool_calls: int = field(default_factory=lambda: _env_int("RESEARCH_MAX_TOOL_CALLS", 30, 6, 80))
    deadline_s: int = field(default_factory=lambda: _env_int("RESEARCH_WAKE_DEADLINE_S", 420, 60, 900))
    reserved_llm_calls: int = 1  # the final Decision always gets its call
    llm_calls: int = 0
    tool_calls: int = 0
    started: float = field(default_factory=time.monotonic)

    @property
    def elapsed_s(self) -> float:
        return time.monotonic() - self.started

    def can_gather(self) -> bool:
        return (
            self.llm_calls + self.reserved_llm_calls + 1 < self.max_llm_calls
            and self.tool_calls < self.max_tool_calls
            and self.elapsed_s < self.deadline_s * 0.7
        )

    def can_call_llm(self) -> bool:
        return self.llm_calls < self.max_llm_calls and self.elapsed_s < self.deadline_s

    def exhausted_reason(self) -> str | None:
        if self.llm_calls + self.reserved_llm_calls + 1 >= self.max_llm_calls:
            return "model-call budget spent"
        if self.tool_calls >= self.max_tool_calls:
            return "tool budget spent"
        if self.elapsed_s >= self.deadline_s * 0.7:
            return "wake deadline near"
        return None

    def snapshot(self) -> dict[str, Any]:
        return {
            "llm_calls": self.llm_calls,
            "tool_calls": self.tool_calls,
            "elapsed_s": round(self.elapsed_s, 1),
            "caps": {"llm": self.max_llm_calls, "tools": self.max_tool_calls, "deadline_s": self.deadline_s},
        }


@dataclass
class MarketRegistry:
    """Every market a tool surfaced. First-seen prices are immutable; nothing is ever removed."""

    rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    first_seen: dict[str, list[float | None]] = field(default_factory=dict)
    found_by: dict[str, str] = field(default_factory=dict)

    def record(self, market: dict[str, Any], source: str) -> bool:
        cid = market["condition_id"]
        new = cid not in self.rows
        if new:
            self.first_seen[cid] = list(market.get("prices") or [])
            self.found_by[cid] = source
            self.rows[cid] = market
        else:
            self.rows[cid] = {**self.rows[cid], **{k: v for k, v in market.items() if v is not None}}
        return new


@dataclass
class WakeState:
    kind: str
    user_id: str
    agent: dict[str, Any]
    memory: dict[str, Any]
    budget: WakeBudget = field(default_factory=WakeBudget)
    markets: MarketRegistry = field(default_factory=MarketRegistry)
    evidence: list[dict[str, Any]] = field(default_factory=list)
    done_calls: set[str] = field(default_factory=set)
    trail: list[dict[str, Any]] = field(default_factory=list)  # audited stage log
    dropped: list[dict[str, Any]] = field(default_factory=list)
    request: str | None = None  # what Reasoning/Decision said is missing
    context_passes: int = 0
    reason_laps: int = 0

    def log(self, stage: str, **data: Any) -> None:
        self.trail.append({"stage": stage, "t": round(self.budget.elapsed_s, 2), **data})

    def audit(self) -> dict[str, Any]:
        return {
            "wake": self.kind,
            "budget": self.budget.snapshot(),
            "context_passes": self.context_passes,
            "markets_seen": len(self.markets.rows),
            "evidence": len(self.evidence),
            "stages": self.trail[-12:],
            "dropped": self.dropped[:20],
        }
