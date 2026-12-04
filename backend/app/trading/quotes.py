"""Quote math. Pure: the route supplies the card, the live book and the user's edits."""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from app.polymarket.clob import Book, estimate_buy

MIN_STAKE_USD = 1.0
MAX_TIME_LIMIT_H = 24 * 30
SLIPPAGE_TICKS = 2


class QuoteError(Exception):
    def __init__(self, code: str, message: str, field: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.field = field


@dataclass
class Overrides:
    entry_price: float | None = None
    target_price: float | None = None
    stop_loss: float | None = None
    time_limit_hours: int | None = None
    stake_usd: float | None = None

    @property
    def any(self) -> bool:
        return any(v is not None for v in asdict(self).values())


@dataclass
class QuoteDraft:
    order_kind: str
    entry_price: float
    best_ask: float
    est_avg_price: float
    est_shares: float
    max_price: float | None
    stake_usd: float
    target_price: float
    stop_loss: float
    time_limit_hours: int
    tp_mode: str
    customized: bool
    potential_profit: float
    loss_at_stop: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def round_to_tick(price: float, tick: float, mode: str = "nearest") -> float:
    steps = price / tick
    if mode == "down":
        steps = math.floor(steps + 1e-9)
    elif mode == "up":
        steps = math.ceil(steps - 1e-9)
    else:
        steps = round(steps)
    decimals = max(2, len(f"{tick:.6f}".rstrip("0").split(".")[-1]))
    return round(steps * tick, decimals)


def floor2(value: float) -> float:
    return math.floor(value * 100 + 1e-9) / 100


def _hours_until(end_date: Any) -> float | None:
    if not end_date:
        return None
    try:
        end = end_date if isinstance(end_date, datetime) else datetime.fromisoformat(str(end_date).replace("Z", "+00:00"))
    except ValueError:
        return None
    hours = (end - datetime.now(timezone.utc)).total_seconds() / 3600
    return hours if hours > 0 else None  # past end date: the market is awaiting resolution


def build_quote(
    *,
    card: dict[str, Any],
    book: Book,
    overrides: Overrides,
    max_stake_usd: float,
) -> QuoteDraft:
    tick = float(card.get("tick_size") or book.tick_size or 0.01)
    min_size = float(card.get("min_size") or book.min_order_size or 5)
    stake = float(overrides.stake_usd if overrides.stake_usd is not None else card["stake_usd"])
    target = float(overrides.target_price if overrides.target_price is not None else card["target_price"])
    stop = float(overrides.stop_loss if overrides.stop_loss is not None else card["stop_loss"])
    hours = int(overrides.time_limit_hours if overrides.time_limit_hours is not None else card["time_limit_hours"])

    if not MIN_STAKE_USD <= stake <= max_stake_usd:
        raise QuoteError("stake", f"Stake must be between ${MIN_STAKE_USD:.0f} and ${max_stake_usd:.0f}.", "stake_usd")
    if not 1 <= hours <= MAX_TIME_LIMIT_H:
        raise QuoteError("time_limit", "Time limit must be between 1 hour and 30 days.", "time_limit_hours")
    left = _hours_until(card.get("end_date"))
    if left is not None and hours > left:
        raise QuoteError(
            "time_limit", f"The market closes in about {max(1, int(left))}h; shorten the time limit.", "time_limit_hours"
        )

    best_ask = book.best_ask
    if best_ask is None:
        raise QuoteError("no_liquidity", "Nobody is selling this outcome right now.")

    customized_entry = overrides.entry_price is not None
    if customized_entry and float(overrides.entry_price) < best_ask - 1e-9:
        price = round_to_tick(float(overrides.entry_price), tick, "down")
        if price < tick:
            raise QuoteError("entry", "Entry price is too low.", "entry_price")
        shares = floor2(stake / price)
        if shares < min_size:
            raise QuoteError(
                "min_size",
                f"At {price * 100:.1f}¢ ${stake:.2f} buys {shares:g} shares; this market's minimum is {min_size:g}. "
                f"Raise the stake to ${math.ceil(min_size * price * 100) / 100:.2f}.",
                "stake_usd",
            )
        kind, est_avg, max_price = "limit", price, None
    else:
        est = estimate_buy(book, stake)
        if est is None or not est.complete:
            raise QuoteError("thin_book", "Not enough offers on the book to fill this stake now; lower it.", "stake_usd")
        price = best_ask
        est_avg = est.avg_price
        shares = floor2(est.shares)
        max_price = min(0.99, round_to_tick(max(est.worst_price, best_ask) + SLIPPAGE_TICKS * tick, tick, "up"))
        kind = "market"

    target = round_to_tick(target, tick)
    stop = round_to_tick(stop, tick)
    if not tick <= stop < est_avg:
        raise QuoteError("stop_loss", f"Stop loss must sit below the entry ({est_avg * 100:.1f}¢).", "stop_loss")
    if not est_avg < target <= 1 - tick:
        raise QuoteError("target", f"Take profit must sit above the entry ({est_avg * 100:.1f}¢).", "target_price")

    return QuoteDraft(
        order_kind=kind,
        entry_price=price,
        best_ask=best_ask,
        est_avg_price=round(est_avg, 6),
        est_shares=shares,
        max_price=max_price,
        stake_usd=round(stake, 2),
        target_price=target,
        stop_loss=stop,
        time_limit_hours=hours,
        tp_mode="resting" if shares >= min_size else "watched",
        customized=overrides.any,
        potential_profit=round(shares * target - stake, 2),
        loss_at_stop=round(stake - shares * stop, 2),
    )
