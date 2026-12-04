"""Smart money: which of a market's top holders are top-PnL traders, and recent flow.

Polymarket Data API v2 (v1 is retired):
  /v2/leaderboard?timePeriod=month&orderBy=PNL&limit=500  -> data[{rank,user_id,pnl,volume,user_name}]
  /v2/holders?condition=<cid>&limit=N                       -> data[{token_id, holders[{proxy_wallet,amount,outcome_index,name,pseudonym}]}]
  /v2/trades?condition=<cid>&limit=N                        -> data[{proxy_wallet,side,size,price,timestamp,outcome,outcome_index}]
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

from app import http

DATA = "https://data-api.polymarket.com"

_lb_cache = http.TTLCache(ttl_s=1800)
_holders_cache = http.TTLCache(ttl_s=300)
_trades_cache = http.TTLCache(ttl_s=120)


def _rows(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        rows = payload.get("data")
        return rows if isinstance(rows, list) else []
    return payload if isinstance(payload, list) else []


def _f(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


async def leaderboard() -> dict[str, dict[str, Any]]:
    """Top monthly-PnL traders keyed by lowercase wallet."""

    async def fetch() -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        params: dict[str, Any] = {"timePeriod": "month", "orderBy": "PNL", "limit": 500}
        for _ in range(2):  # up to 1000 traders
            payload = await http.get_json(f"{DATA}/v2/leaderboard", params=params)
            for row in _rows(payload):
                wallet = str(row.get("user_id") or row.get("proxy_wallet") or "").lower()
                if wallet:
                    out[wallet] = {
                        "rank": int(row.get("rank") or 0),
                        "name": str(row.get("user_name") or "")[:40],
                        "pnl": _f(row.get("pnl")),
                        "volume": _f(row.get("volume")),
                    }
            cursor = ((payload or {}).get("pagination") or {}).get("next_cursor") if isinstance(payload, dict) else None
            if not cursor:
                break
            params = {"timePeriod": "month", "orderBy": "PNL", "limit": 500, "cursor": cursor}
        return out

    return await _lb_cache.get("month", fetch)


async def holders(condition_id: str, limit: int = 25) -> list[dict[str, Any]]:
    async def fetch() -> list[dict[str, Any]]:
        return _rows(await http.get_json(f"{DATA}/v2/holders", params={"condition": condition_id, "limit": limit}))

    return await _holders_cache.get(f"{condition_id}:{limit}", fetch)


async def trades(condition_id: str, limit: int = 200) -> list[dict[str, Any]]:
    async def fetch() -> list[dict[str, Any]]:
        return _rows(await http.get_json(f"{DATA}/v2/trades", params={"condition": condition_id, "limit": limit}))

    return await _trades_cache.get(f"{condition_id}:{limit}", fetch)


def _display_name(row: dict[str, Any], board: dict[str, Any] | None) -> str:
    name = str((board or {}).get("name") or row.get("name") or row.get("pseudonym") or "").strip()
    if not name or name.lower().startswith("0x"):
        wallet = str(row.get("proxy_wallet") or "")
        return f"{wallet[:6]}…{wallet[-4:]}" if wallet else "trader"
    return name[:24]


def summarize(
    outcomes: list[str],
    holder_groups: list[dict[str, Any]],
    trade_rows: list[dict[str, Any]],
    board: dict[str, dict[str, Any]],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Pure: turn holders + trades + leaderboard into the card's smart-money row."""
    now = now or time.time()
    sides: list[dict[str, Any]] = [
        {"outcome": name, "smart_count": 0, "smart_shares": 0.0, "holder_shares": 0.0, "top": []} for name in outcomes
    ]
    seen: set[tuple[str, int]] = set()
    for group in holder_groups:
        for row in group.get("holders") or []:
            idx = int(row.get("outcome_index") if row.get("outcome_index") is not None else -1)
            if not 0 <= idx < len(sides):
                continue
            wallet = str(row.get("proxy_wallet") or "").lower()
            if (wallet, idx) in seen:
                continue
            seen.add((wallet, idx))
            shares = _f(row.get("amount"))
            sides[idx]["holder_shares"] += shares
            entry = board.get(wallet)
            if entry:
                sides[idx]["smart_count"] += 1
                sides[idx]["smart_shares"] += shares
                sides[idx]["top"].append(
                    {"name": _display_name(row, entry), "rank": entry["rank"], "pnl": round(entry["pnl"]), "shares": round(shares)}
                )
    for side in sides:
        side["top"] = sorted(side["top"], key=lambda t: t["rank"] or 10**9)[:3]
        side["smart_shares"] = round(side["smart_shares"], 1)
        side["holder_shares"] = round(side["holder_shares"], 1)

    flow = {name: {"buy_usd": 0.0, "sell_usd": 0.0} for name in outcomes}
    smart_trades = 0
    recent = 0
    for row in trade_rows:
        ts = _f(row.get("timestamp"))
        if ts > 1e12:
            ts /= 1000.0
        if ts and now - ts > 86400:
            continue
        idx = row.get("outcome_index")
        name = outcomes[int(idx)] if idx is not None and 0 <= int(idx) < len(outcomes) else str(row.get("outcome") or "")
        if name not in flow:
            continue
        usd = _f(row.get("size")) * _f(row.get("price"))
        recent += 1
        key = "buy_usd" if str(row.get("side") or "").upper() == "BUY" else "sell_usd"
        flow[name][key] += usd
        if str(row.get("proxy_wallet") or "").lower() in board:
            smart_trades += 1
    for name in flow:
        flow[name] = {k: round(v, 2) for k, v in flow[name].items()}

    total_smart = sum(s["smart_shares"] for s in sides)
    lean, strength = None, 0.0
    if total_smart > 0:
        best = max(sides, key=lambda s: s["smart_shares"])
        lean, strength = best["outcome"], round(best["smart_shares"] / total_smart, 2)

    counted = [s for s in sides if s["smart_count"]]
    if not counted:
        summary = "No top-1000 traders among the largest holders"
    else:
        parts = [f"{s['smart_count']} on {s['outcome']} ({_compact(s['smart_shares'])} sh)" for s in counted]
        summary = "Top traders: " + " · ".join(parts)
    net = {name: round(v["buy_usd"] - v["sell_usd"], 2) for name, v in flow.items()}
    return {
        "lean": lean,
        "lean_strength": strength,
        "summary": summary,
        "sides": sides,
        "flow_24h": {"by_outcome": flow, "net_usd": net, "trades": recent, "smart_trades": smart_trades},
        "as_of": datetime.now(timezone.utc).isoformat(),
    }


def _compact(value: float) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return f"{value:.0f}"


async def smart_money(condition_id: str, outcomes: list[str]) -> dict[str, Any]:
    """Live smart-money snapshot for one market. Never raises; degrades to an empty row."""
    try:
        board = await leaderboard()
    except Exception:  # noqa: BLE001
        board = {}
    try:
        groups = await holders(condition_id)
    except Exception:  # noqa: BLE001
        groups = []
    try:
        rows = await trades(condition_id)
    except Exception:  # noqa: BLE001
        rows = []
    return summarize(outcomes, groups, rows, board)
