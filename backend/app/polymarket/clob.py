"""Polymarket CLOB public reads: order books and price history, plus fill estimates."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from app import http

CLOB = "https://clob.polymarket.com"

_book_cache = http.TTLCache(ttl_s=4)
_history_cache = http.TTLCache(ttl_s=300)


@dataclass
class Book:
    token_id: str
    bids: list[tuple[float, float]] = field(default_factory=list)  # best (highest) first
    asks: list[tuple[float, float]] = field(default_factory=list)  # best (lowest) first
    tick_size: float = 0.01
    min_order_size: float = 5.0
    neg_risk: bool = False
    last_trade: float | None = None

    @property
    def best_bid(self) -> float | None:
        return self.bids[0][0] if self.bids else None

    @property
    def best_ask(self) -> float | None:
        return self.asks[0][0] if self.asks else None

    @property
    def mid(self) -> float | None:
        if self.best_bid is not None and self.best_ask is not None:
            return round((self.best_bid + self.best_ask) / 2, 4)
        return self.best_ask or self.best_bid or self.last_trade

    def to_dict(self, depth: int = 5) -> dict[str, Any]:
        return {
            "token_id": self.token_id,
            "best_bid": self.best_bid,
            "best_ask": self.best_ask,
            "mid": self.mid,
            "tick_size": self.tick_size,
            "min_order_size": self.min_order_size,
            "bids": self.bids[:depth],
            "asks": self.asks[:depth],
        }


def _f(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def parse_book(raw: dict[str, Any]) -> Book:
    bids = sorted(((_f(l.get("price")), _f(l.get("size"))) for l in raw.get("bids") or []), key=lambda x: -x[0])
    asks = sorted(((_f(l.get("price")), _f(l.get("size"))) for l in raw.get("asks") or []), key=lambda x: x[0])
    return Book(
        token_id=str(raw.get("asset_id") or ""),
        bids=[b for b in bids if b[1] > 0],
        asks=[a for a in asks if a[1] > 0],
        tick_size=_f(raw.get("tick_size"), 0.01) or 0.01,
        min_order_size=_f(raw.get("min_order_size"), 5.0) or 5.0,
        neg_risk=bool(raw.get("neg_risk")),
        last_trade=_f(raw.get("last_trade_price"), 0.0) or None,
    )


async def books(token_ids: list[str]) -> dict[str, Book]:
    """Order books for many tokens in one request (cached a few seconds)."""
    ids = [t for t in dict.fromkeys(token_ids) if t]
    out: dict[str, Book] = {}
    missing = []
    for token in ids:
        hit = _book_cache.peek(token)
        if hit is not None:
            out[token] = hit
        else:
            missing.append(token)
    for start in range(0, len(missing), 50):
        chunk = missing[start : start + 50]
        data = await http.post_json(f"{CLOB}/books", [{"token_id": t} for t in chunk])
        for raw in data if isinstance(data, list) else []:
            book = parse_book(raw)
            if book.token_id:
                _book_cache.put(book.token_id, book)
                out[book.token_id] = book
    return out


async def book(token_id: str, *, fresh: bool = False) -> Book:
    if fresh:
        data = await http.get_json(f"{CLOB}/book", params={"token_id": token_id})
        parsed = parse_book(data if isinstance(data, dict) else {})
        parsed.token_id = parsed.token_id or token_id
        _book_cache.put(token_id, parsed)
        return parsed
    found = await books([token_id])
    return found.get(token_id) or Book(token_id=token_id)


async def price_history(token_id: str, *, interval: str = "1w", fidelity: int = 60) -> list[tuple[int, float]]:
    async def fetch() -> list[tuple[int, float]]:
        data = await http.get_json(
            f"{CLOB}/prices-history", params={"market": token_id, "interval": interval, "fidelity": fidelity}
        )
        rows = data.get("history") if isinstance(data, dict) else None
        return [(int(r["t"]), float(r["p"])) for r in rows or [] if "t" in r and "p" in r]

    return await _history_cache.get(f"{token_id}:{interval}:{fidelity}", fetch)


@dataclass(frozen=True)
class FillEstimate:
    avg_price: float
    shares: float
    spent_usd: float
    worst_price: float
    complete: bool


def estimate_buy(book: Book, usd: float, *, limit_price: float | None = None) -> FillEstimate | None:
    """Walk the asks to see what ``usd`` buys now (optionally capped at ``limit_price``)."""
    remaining, shares, spent, worst = usd, 0.0, 0.0, 0.0
    for price, size in book.asks:
        if limit_price is not None and price > limit_price + 1e-9:
            break
        take_usd = min(remaining, price * size)
        if take_usd <= 0:
            break
        shares += take_usd / price
        spent += take_usd
        worst = price
        remaining -= take_usd
        if remaining <= 1e-9:
            break
    if shares <= 0:
        return None
    return FillEstimate(
        avg_price=spent / shares,
        shares=shares,
        spent_usd=spent,
        worst_price=worst,
        complete=remaining <= 1e-6,
    )


def estimate_sell(book: Book, shares: float, *, min_price: float | None = None) -> FillEstimate | None:
    remaining, sold, proceeds, worst = shares, 0.0, 0.0, 0.0
    for price, size in book.bids:
        if min_price is not None and price < min_price - 1e-9:
            break
        take = min(remaining, size)
        sold += take
        proceeds += take * price
        worst = price
        remaining -= take
        if remaining <= 1e-9:
            break
    if sold <= 0:
        return None
    return FillEstimate(
        avg_price=proceeds / sold, shares=sold, spent_usd=proceeds, worst_price=worst, complete=remaining <= 1e-6
    )
