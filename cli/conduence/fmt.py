"""Number and time formatting shared by the screens."""
from __future__ import annotations

from datetime import datetime, timezone

BLOCKS = "▁▂▃▄▅▆▇█"


def cents(price: float | None, digits: int = 0) -> str:
    if price is None:
        return "—"
    value = price * 100
    return f"{value:.{1 if value < 10 and digits == 0 else digits}f}¢"


def usd(value: float | None, signed: bool = False) -> str:
    if value is None:
        return "—"
    sign = ("+" if value >= 0 else "−") if signed else ("−" if value < 0 else "")
    return f"{sign}${abs(value):,.2f}"


def compact(value: float | None) -> str:
    value = value or 0
    if value >= 1e6:
        return f"{value / 1e6:.1f}M"
    if value >= 1e3:
        return f"{value / 1e3:.1f}k"
    return f"{value:.0f}"


def pct(price: float, entry: float) -> str:
    if not entry:
        return ""
    p = (price / entry - 1) * 100
    return f"{'+' if p >= 0 else '−'}{abs(p):.0f}%"


def _parse(iso: str | None) -> datetime | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(str(iso).replace("Z", "+00:00"))
    except ValueError:
        return None


def ago(iso: str | None) -> str:
    when = _parse(iso)
    if not when:
        return ""
    s = max(0.0, (datetime.now(timezone.utc) - when).total_seconds())
    if s < 60:
        return "just now"
    if s < 3600:
        return f"{int(s // 60)}m ago"
    if s < 86400:
        return f"{int(s // 3600)}h ago"
    return f"{int(s // 86400)}d ago"


def hours(h: float | int | None) -> str:
    if not h:
        return "—"
    if h < 48:
        return f"{int(h)}h"
    days = h / 24
    return f"{days:.0f}d" if days == int(days) else f"{days:.1f}d"


def ends(iso: str | None) -> str:
    when = _parse(iso)
    if not when:
        return ""
    h = (when - datetime.now(timezone.utc)).total_seconds() / 3600
    if h <= 0:
        return "awaiting result"
    if h < 48:
        return f"ends in {h:.0f}h"
    if h < 24 * 60:
        return f"ends in {h / 24:.0f}d"
    return f"ends {when:%b %d, %Y}"


def sparkline(values: list[float], width: int = 32) -> str:
    if len(values) < 2:
        return ""
    step = max(1, len(values) // width)
    pts = values[::step][-width:]
    lo, hi = min(pts), max(pts)
    span = (hi - lo) or 1.0
    return "".join(BLOCKS[min(len(BLOCKS) - 1, int((v - lo) / span * (len(BLOCKS) - 1)))] for v in pts)


def link(url: str | None, text: str) -> str:
    """Rich markup for a clickable terminal hyperlink (OSC 8)."""
    if not url:
        return text
    return f"[link={url}]{text}[/link]"
