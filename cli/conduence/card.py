"""The five-row market card, rendered with Rich."""
from __future__ import annotations

from typing import Any

from rich.console import Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import fmt


def numbers(card: dict[str, Any], custom: dict[str, Any], mode: str, default_stake: float) -> dict[str, float]:
    """What a right swipe trades with: the user's edits over the agent's numbers."""
    p = card["prices"]
    current = p.get("current") or p.get("agent_entry") or 0.5
    return {
        "current": current,
        "entry": current if mode == "remix" else custom.get("entry_price", current),
        "stake": custom.get("stake_usd", default_stake if mode == "remix" else (card.get("stake_usd") or default_stake)),
        "target": custom.get("target_price", p.get("target") or min(0.99, current + 0.1)),
        "stop": custom.get("stop_loss", p.get("stop_loss") or max(0.01, current - 0.1)),
        "hours": custom.get("time_limit_hours", card.get("time_limit_hours") or 72),
    }


def _smart_money(sm: dict[str, Any] | None, outcome: str) -> Text:
    if not sm or not (sm.get("lean") or sm.get("summary")):
        return Text("🧠 No smart-money signal on this market yet.", style="dim")
    lean = sm.get("lean")
    strength = sm.get("lean_strength") or 0
    with_pick = lean is not None and str(lean).lower() == outcome.lower()
    color = "green" if with_pick else "red"
    filled = round(strength * 12)
    t = Text("🧠 ")
    t.append(f"Smart money {strength * 100:.0f}% {lean} " if lean else "Smart money: no lean ", style="bold")
    if lean:
        t.append("█" * filled, style=color)
        t.append("░" * (12 - filled), style="grey35")
        t.append("  with this pick" if with_pick else "  against this pick", style=f"bold {color}")
    net = (sm.get("flow_24h") or {}).get("net_usd", {}).get(outcome)
    summary = sm.get("summary") or ""
    if net:
        summary += f" · 24h net {'+' if net >= 0 else '−'}${fmt.compact(abs(net))} on {outcome}"
    t.append(f"\n   {summary}", style="dim")
    return t


def render(
    card: dict[str, Any],
    *,
    mode: str,
    custom: dict[str, Any],
    default_stake: float,
    history: list[float] | None = None,
    position: tuple[int, int] | None = None,
) -> Panel:
    m = card["market"]
    ev = card.get("event") or {}
    p = card["prices"]
    n = numbers(card, custom, mode, default_stake)
    outcome = m["outcome"]
    yes = outcome.lower() != "no"

    # Row 1: title + save
    head = Table.grid(expand=True)
    head.add_column(ratio=1)
    head.add_column(justify="right", width=3)
    title = Text(m["title"], style="bold")
    meta = Text()
    meta.append(f" {outcome.upper()} ", style="bold white on green" if yes else "bold white on red")
    if fmt.ends(m.get("end_date")):
        meta.append(f"  ⏱ {fmt.ends(m.get('end_date'))}", style="dim")
    if card.get("confidence") is not None:
        meta.append(f"  {card['confidence'] * 100:.0f}% confident", style="dim")
    head.add_row(Group(title, meta), Text("★" if card.get("saved") else "☆", style="yellow" if card.get("saved") else "dim"))

    # Row 3: the call + current price | exit plan
    cols = Table.grid(expand=True, padding=(0, 2))
    cols.add_column(ratio=3)
    cols.add_column(ratio=2)
    who = card.get("suggested_by") or {}
    label = f"@{who.get('handle')}'s pick" if mode == "remix" and who.get("handle") else "Agent's call"
    left = Text()
    left.append(label.upper() + "\n", style="bold dim")
    if card.get("quote"):
        left.append(f"“{card['quote']}”\n", style="italic")
    left.append("\n")
    left.append(f"{'Picked' if mode == 'remix' else 'Agent'} {fmt.cents(p.get('agent_entry'))}")
    left.append("  ·  ")
    left.append(f"Now {fmt.cents(p.get('current'))}", style="bold cyan")
    left.append("  ·  ")
    left.append(f"Target {fmt.cents(p.get('target'))}")
    limit = mode == "for_you" and n["entry"] < n["current"] - 1e-9
    stake = n["stake"]
    left.append(f"\n{'Your limit ' + fmt.cents(n['entry']) if limit else 'Buy at market'} · ${stake:g}", style="dim")

    right = Text()
    custom_exit = any(k in custom for k in ("target_price", "stop_loss", "time_limit_hours"))
    right.append("EXIT PLAN" + ("  (custom)" if custom_exit else "") + "\n", style="bold dim")
    right.append("Take profit ", style="dim")
    right.append(f"{fmt.cents(n['target'])}", style="bold green")
    right.append(f"  {fmt.pct(n['target'], n['entry'])}\n", style="dim")
    right.append("Stop loss   ", style="dim")
    right.append(f"{fmt.cents(n['stop'])}", style="bold red")
    right.append(f"  {fmt.pct(n['stop'], n['entry'])}\n", style="dim")
    right.append("Time limit  ", style="dim")
    right.append(fmt.hours(n["hours"]), style="bold")
    cols.add_row(left, right)

    # Row 4: customization state
    if custom:
        bits = []
        if "entry_price" in custom:
            bits.append(f"limit {fmt.cents(custom['entry_price'])}")
        if "stake_usd" in custom:
            bits.append(f"stake ${custom['stake_usd']:g}")
        if "target_price" in custom:
            bits.append(f"TP {fmt.cents(custom['target_price'])}")
        if "stop_loss" in custom:
            bits.append(f"SL {fmt.cents(custom['stop_loss'])}")
        if "time_limit_hours" in custom:
            bits.append(f"time {fmt.hours(custom['time_limit_hours'])}")
        row4 = Text(f"✎ Your numbers: {' · '.join(bits)}   (e edit · u reset)", style="cyan")
    else:
        row4 = Text(f"✎ e to customize entry, stake and exits · → quotes at {fmt.cents(n['current'])}", style="dim")

    # Row 5: reasoning on Hedera
    h = card.get("hedera") or {}
    if h.get("status") == "published" and h.get("topic_id"):
        seqs = h.get("sequence_numbers") or []
        row5 = Text.from_markup(
            f"⛓ [green]Reasoning anchored on Hedera[/green] · topic {h['topic_id']} msg #{seqs[0] if seqs else '?'}"
            "  [dim](r to read and verify)[/dim]"
        )
    elif h.get("status") == "pending":
        row5 = Text.from_markup("⛓ [yellow]Anchoring reasoning on Hedera…[/yellow]  [dim](r to read)[/dim]")
    else:
        row5 = Text.from_markup("⛓ [dim]r to read the agent's reasoning[/dim]")

    parts: list[Any] = [head, Text(""), _smart_money(card.get("smart_money"), outcome), Text(""), cols]
    if history and len(history) > 1:
        spark = Text()
        color = "green" if history[-1] >= history[0] else "red"
        spark.append("24h ", style="dim")
        spark.append(fmt.sparkline(history, 40), style=color)
        spark.append(f"  {fmt.cents(history[0])} → {fmt.cents(history[-1])}", style="dim")
        parts += [Text(""), spark]
    parts += [Text(""), row4, row5]

    source = ev.get("source") or "News"
    top = f"📰 {source} · {fmt.ago(ev.get('received_at'))}" if mode == "for_you" or not who else f"🔁 {who.get('display_name') or '@' + str(who.get('handle'))}'s agent"
    if position:
        top += f"  ·  {'●' * (position[0] + 1)}{'○' * max(0, position[1] - position[0] - 1)} {position[0] + 1} of {position[1]}"
    return Panel(
        Group(*parts),
        title=top,
        title_align="left",
        subtitle="[red]◀ left-click / ← pass[/red]   [green]right-click / → trade ▶[/green]",
        border_style="cyan",
        padding=(1, 2),
    )
