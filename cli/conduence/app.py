"""The Conduence terminal app: swipe Polymarket ideas while your coding agent works."""
from __future__ import annotations

import asyncio
import time
from typing import Any

from rich.markup import escape
from rich.table import Table
from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.message import Message
from textual.containers import Center, Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen, Screen
from textual.widgets import (
    DataTable,
    Footer,
    Input,
    Label,
    LoadingIndicator,
    SelectionList,
    Static,
    TabbedContent,
    TabPane,
)
from textual.widgets.selection_list import Selection

from . import card as cardview
from . import config, fmt, qr, server
from .client import ApiError, Client

MAX_TOPICS = 5
MAX_MARKETS = 10
FEED_REFRESH_S = 12


# ---------------------------------------------------------------- helpers


def _price(text: str) -> float | None:
    """Accept 42, 42c, 42¢ or 0.42 and return a 0-1 price."""
    raw = text.strip().lower().rstrip("¢c").strip()
    if not raw:
        return None
    value = float(raw)
    return value / 100 if value > 1 else value


def _num(text: str) -> float | None:
    raw = text.strip().lstrip("$").rstrip("hH").strip()
    return float(raw) if raw else None


class Banner(Static):
    """One line at the top: who you are, your P&L and what your coding agent is doing."""

    DEFAULT_CSS = "Banner { height: 1; padding: 0 1; background: $boost; }"


# ---------------------------------------------------------------- modals


class NameScreen(ModalScreen[str]):
    DEFAULT_CSS = """
    NameScreen { align: center middle; }
    NameScreen > Vertical { width: 64; height: auto; border: round $accent; padding: 1 2; background: $surface; }
    """

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static("[b]Welcome to Conduence[/b]\n\nYour agent reads the news, finds Polymarket markets that move on it, "
                         "and deals them to you as cards. Swipe while your code compiles.\n")
            yield Label("What should people call you? (shown in Remix)")
            yield Input(placeholder="your name", id="name", max_length=60)
            yield Static("[dim]Enter to continue[/dim]")

    @on(Input.Submitted)
    def done(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())


class TextPrompt(ModalScreen[str | None]):
    DEFAULT_CSS = """
    TextPrompt { align: center middle; }
    TextPrompt > Vertical { width: 72; height: auto; border: round $accent; padding: 1 2; background: $surface; }
    """
    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel")]

    def __init__(self, title: str, hint: str, placeholder: str = "") -> None:
        super().__init__()
        self._title, self._hint, self._placeholder = title, hint, placeholder

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(f"[b]{self._title}[/b]\n[dim]{self._hint}[/dim]\n")
            yield Input(placeholder=self._placeholder)

    @on(Input.Submitted)
    def done(self, event: Input.Submitted) -> None:
        self.dismiss(event.value.strip())


class EditModal(ModalScreen[dict | None]):
    """Row 4 of the card: your own entry, stake and exits."""

    DEFAULT_CSS = """
    EditModal { align: center middle; }
    EditModal > Vertical { width: 70; height: auto; border: round $accent; padding: 1 2; background: $surface; }
    EditModal Horizontal { height: 3; }
    EditModal Label { width: 22; padding-top: 1; }
    EditModal Input { width: 1fr; }
    """
    BINDINGS = [Binding("escape", "dismiss(None)", "Cancel")]

    def __init__(self, n: dict[str, float], mode: str) -> None:
        super().__init__()
        self.n, self.mode = n, mode

    def compose(self) -> ComposeResult:
        n = self.n
        with Vertical():
            yield Static(f"[b]Your numbers[/b]  [dim]now {fmt.cents(n['current'])} · blank keeps the agent's value[/dim]\n")
            fields = [
                ("entry", "Limit price (¢)", f"{n['entry'] * 100:g}", self.mode != "remix"),
                ("stake", "Stake ($)", f"{n['stake']:g}", True),
                ("target", "Take profit (¢)", f"{n['target'] * 100:g}", True),
                ("stop", "Stop loss (¢)", f"{n['stop'] * 100:g}", True),
                ("hours", "Time limit (hours)", f"{n['hours']:g}", True),
            ]
            for key, label, value, enabled in fields:
                with Horizontal():
                    yield Label(label)
                    yield Input(value=value, id=f"f-{key}", disabled=not enabled)
            yield Static("[dim]Enter to save · Esc to cancel[/dim]", id="err")

    @on(Input.Submitted)
    def save(self) -> None:
        def val(key: str) -> str:
            return self.query_one(f"#f-{key}", Input).value

        try:
            out: dict[str, Any] = {}
            entry = _price(val("entry"))
            if self.mode != "remix" and entry is not None and abs(entry - self.n["entry"]) > 1e-9:
                out["entry_price"] = round(entry, 4)
            for key, field, parse in (
                ("stake", "stake_usd", _num),
                ("target", "target_price", _price),
                ("stop", "stop_loss", _price),
                ("hours", "time_limit_hours", _num),
            ):
                value = parse(val(key))
                if value is not None and abs(value - self.n[key]) > 1e-9:
                    out[field] = int(value) if field == "time_limit_hours" else round(value, 4)
        except ValueError:
            self.query_one("#err", Static).update("[red]Numbers only, e.g. 42 for 42¢[/red]")
            return
        self.dismiss(out)


class QuoteModal(ModalScreen[dict | None]):
    """A right swipe: a live quote from the order book, confirmed with Enter."""

    DEFAULT_CSS = """
    QuoteModal { align: center middle; }
    QuoteModal > Vertical { width: 72; height: auto; border: thick $success; padding: 1 2; background: $surface; }
    """
    BINDINGS = [Binding("enter", "confirm", "Place order"), Binding("escape", "cancel", "Cancel")]

    def __init__(self, client: Client, card: dict[str, Any], mode: str, custom: dict[str, Any]) -> None:
        super().__init__()
        self.client, self.card, self.mode, self.custom = client, card, mode, custom
        self.quote: dict[str, Any] | None = None
        self.deadline = 0.0
        self.busy = False

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(f"[b]{escape(self.card['market']['title'])}[/b] · {self.card['market']['outcome']}", id="qt")
            yield Static("Getting a live quote from the order book…", id="qbody")
            yield Static("", id="qfoot")

    def on_mount(self) -> None:
        self.fetch()
        self.set_interval(0.5, self.tick)

    @work(exclusive=True)
    async def fetch(self) -> None:
        try:
            self.quote = await self.client.quote(self.card["id"], self.mode, self.custom)
        except ApiError as exc:
            self.query_one("#qbody", Static).update(f"[red]{escape(str(exc))}[/red]")
            self.query_one("#qfoot", Static).update("[dim]Esc to go back[/dim]")
            return
        q = self.quote
        self.deadline = time.time() + float(q.get("ttl_s") or 20)
        t = Table.grid(padding=(0, 2))
        t.add_column(style="dim")
        t.add_column()
        kind = "Limit" if q["order_kind"] != "market" else "Market"
        t.add_row("Order", f"{kind} buy · {q['outcome']} · est. avg {fmt.cents(q['est_avg_price'], 1)}")
        t.add_row("Stake", f"${q['stake_usd']:.2f} → ~{q['est_shares']:.1f} shares")
        t.add_row("Take profit", f"[green]{fmt.cents(q['target_price'])}[/green]  win ≈ {fmt.usd(q['potential_profit'], True)}")
        t.add_row("Stop loss", f"[red]{fmt.cents(q['stop_loss'])}[/red]  lose ≈ {fmt.usd(-abs(q['loss_at_stop']), True)}")
        t.add_row("Time limit", fmt.hours(q["time_limit_hours"]))
        paper = q.get("trading_mode") != "live"
        t.add_row("Mode", "[yellow]Paper trade (no real money)[/yellow]" if paper else "[b red]LIVE order with your wallet[/b red]")
        self.query_one("#qbody", Static).update(t)

    def tick(self) -> None:
        if not self.quote or self.busy:
            return
        left = self.deadline - time.time()
        if left <= 0:
            self.query_one("#qfoot", Static).update("[yellow]Quote expired: press r for a fresh one · Esc to go back[/yellow]")
            return
        self.query_one("#qfoot", Static).update(f"\n[b green]Enter[/b green] place order   [b]Esc[/b] cancel   [dim]expires in {left:.0f}s[/dim]")

    def on_key(self, event: events.Key) -> None:
        if event.key == "r" and self.quote and time.time() > self.deadline:
            self.quote = None
            self.query_one("#qbody", Static).update("Refreshing the quote…")
            self.fetch()

    async def action_confirm(self) -> None:
        if not self.quote or self.busy or time.time() > self.deadline:
            return
        self.busy = True
        self.query_one("#qfoot", Static).update("Placing the order…")
        try:
            position = await self.client.confirm(self.quote["id"])
        except ApiError as exc:
            self.busy = False
            self.query_one("#qfoot", Static).update(f"[red]{escape(str(exc))}[/red]")
            return
        self.dismiss(position)

    async def action_cancel(self) -> None:
        if self.quote and not self.busy:
            try:
                await self.client.cancel_quote(self.quote["id"])
            except ApiError:
                pass
        self.dismiss(None)


class ReasoningModal(ModalScreen[None]):
    DEFAULT_CSS = """
    ReasoningModal { align: center middle; }
    ReasoningModal > Vertical { width: 90%; height: 85%; border: round $accent; padding: 1 2; background: $surface; }
    """
    BINDINGS = [Binding("escape,r,q", "dismiss(None)", "Close")]

    def __init__(self, client: Client, card: dict[str, Any]) -> None:
        super().__init__()
        self.client, self.card = client, card

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static(f"[b]Why the agent picked this[/b] · {escape(self.card['market']['title'])}")
            with VerticalScroll():
                yield Static("Loading the reasoning and checking it against Hedera…", id="rbody")
            yield Static("[dim]Esc to close · click links to open them[/dim]")

    def on_mount(self) -> None:
        self.load()

    @work
    async def load(self) -> None:
        try:
            data = await self.client.reasoning(self.card["id"])
        except ApiError as exc:
            self.query_one("#rbody", Static).update(f"[red]{escape(str(exc))}[/red]")
            return
        r = data.get("reasoning") or {}
        h = data.get("hedera") or {}
        out = Text()
        ev = self.card.get("event") or {}
        if ev.get("headline"):
            out.append_text(Text.from_markup(f"📰 {fmt.link(ev.get('url'), escape(ev['headline']))}\n\n"))
        if isinstance(r, dict):
            for key, value in r.items():
                if value in (None, "", [], {}):
                    continue
                out.append(key.replace("_", " ").title() + "\n", style="bold cyan")
                if isinstance(value, list):
                    for item in value:
                        out.append(f"  • {item if not isinstance(item, dict) else ', '.join(f'{k}: {v}' for k, v in item.items())}\n")
                elif isinstance(value, dict):
                    for k, v in value.items():
                        out.append(f"  {k}: {v}\n")
                else:
                    out.append(f"  {value}\n")
                out.append("\n")
        elif r:
            out.append(str(r) + "\n\n")
        out.append("Hedera Consensus Service\n", style="bold cyan")
        if h.get("topic_id"):
            out.append_text(Text.from_markup(
                f"  Topic {h['topic_id']} · messages {', '.join(map(str, h.get('sequence_numbers') or [])) or '—'}\n"
                f"  {fmt.link(h.get('hashscan_url'), 'Open on HashScan ↗')}\n"
                f"  sha256 {h.get('sha256') or '—'}\n"
            ))
            v = h.get("verification") or {}
            if v:
                ok = v.get("ok") or v.get("verified") or v.get("match")
                out.append("  ✓ On-chain copy matches this reasoning\n" if ok else f"  ✗ Could not verify: {v.get('error') or 'mismatch'}\n",
                           style="green" if ok else "red")
        else:
            out.append(f"  {h.get('status') or 'not published'} {h.get('error') or ''}\n", style="dim")
        self.query_one("#rbody", Static).update(out)


class PeopleModal(ModalScreen[None]):
    """Find people to follow; their agents' picks fill Remix."""

    DEFAULT_CSS = """
    PeopleModal { align: center middle; }
    PeopleModal > Vertical { width: 90; height: 80%; border: round $accent; padding: 1 2; background: $surface; }
    PeopleModal DataTable { height: 1fr; }
    """
    BINDINGS = [Binding("escape", "dismiss(None)", "Close"), Binding("f", "follow", "Follow / unfollow")]

    def __init__(self, client: Client) -> None:
        super().__init__()
        self.client = client
        self.people: list[dict[str, Any]] = []

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static("[b]People[/b]  [dim]Follow someone and their agent's picks show up in Remix[/dim]")
            yield Input(placeholder="search by name or @handle, Enter")
            yield DataTable(cursor_type="row", zebra_stripes=True)
            yield Static("[dim]↑↓ select · f follow/unfollow · Esc close[/dim]")

    def on_mount(self) -> None:
        self.query_one(DataTable).add_columns("", "Name", "Handle", "Followers", "Picks", "Topics")
        self.search("")

    @on(Input.Submitted)
    def submitted(self, event: Input.Submitted) -> None:
        self.search(event.value)
        self.query_one(DataTable).focus()

    @work(exclusive=True)
    async def search(self, q: str) -> None:
        try:
            self.people = await self.client.people(q)
        except ApiError as exc:
            self.notify(str(exc), severity="error")
            return
        table = self.query_one(DataTable)
        table.clear()
        for p in self.people:
            table.add_row(
                "★" if p["following"] else "",
                p.get("display_name") or "—",
                f"@{p.get('handle')}",
                str(p["stats"]["followers"]),
                str(p["stats"]["picks"]),
                ", ".join(p.get("topics") or [])[:40],
            )

    async def action_follow(self) -> None:
        table = self.query_one(DataTable)
        if not self.people or table.cursor_row >= len(self.people):
            return
        p = self.people[table.cursor_row]
        try:
            await self.client.follow(p["user_id"], not p["following"])
        except ApiError as exc:
            self.notify(str(exc), severity="error")
            return
        p["following"] = not p["following"]
        table.update_cell_at((table.cursor_row, 0), "★" if p["following"] else "")
        self.notify(f"{'Following' if p['following'] else 'Unfollowed'} @{p.get('handle')}")


# ---------------------------------------------------------------- onboarding


class OnboardingScreen(Screen[None]):
    """Reverse umbrella: categories → topics → (drill down) → markets, then stake."""

    DEFAULT_CSS = """
    OnboardingScreen { padding: 1 2; }
    #ob-title { height: auto; margin-bottom: 1; }
    #ob-list { height: 1fr; border: round $accent; }
    #ob-hint { height: auto; margin-top: 1; }
    #ob-stake Horizontal { height: 3; }
    #ob-stake Label { width: 30; padding-top: 1; }
    #ob-steps { height: 1fr; }
    """
    BINDINGS = [
        Binding("enter", "next", "Next", priority=True),
        Binding("d", "drill", "Drill down"),
        Binding("backspace", "back", "Up a level"),
    ]

    def __init__(self, client: Client) -> None:
        super().__init__()
        self.client = client
        self.stage = "categories"
        self.categories: list[dict[str, Any]] = []
        self.chosen_cats: list[str] = []
        self.cat_index = 0
        self.picks: dict[str, dict[str, Any]] = {}  # selection id -> topic payload
        self.options: dict[str, dict[str, Any]] = {}  # current list's id -> topic payload
        self.trail: list[tuple[str, str]] = []  # (slug, label) drilled path inside a category

    def compose(self) -> ComposeResult:
        yield Static("", id="ob-title")
        yield SelectionList[str](id="ob-list")
        with Vertical(id="ob-stake"):
            with Horizontal():
                yield Label("Default stake per trade ($)")
                yield Input("10", id="stake")
            with Horizontal():
                yield Label("Max stake per trade ($)")
                yield Input("50", id="max")
        yield Static("", id="ob-steps")
        yield Static("", id="ob-hint")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#ob-stake").display = False
        self.query_one("#ob-steps").display = False
        self.load_categories()

    def _title(self, title: str, hint: str) -> None:
        self.query_one("#ob-title", Static).update(title)
        self.query_one("#ob-hint", Static).update(hint)

    def _counts(self) -> tuple[int, int]:
        markets = sum(1 for t in self.picks.values() if t["kind"] == "event")
        return len(self.picks) - markets, markets

    @work
    async def load_categories(self) -> None:
        try:
            self.categories = await self.client.categories()
        except ApiError as exc:
            self._title("[red]Could not load categories[/red]", escape(str(exc)))
            return
        sl = self.query_one("#ob-list", SelectionList)
        sl.clear_options()
        for c in self.categories:
            sl.add_option(Selection(f"{c['label']}  [dim]{c.get('blurb', '')}[/dim]", c["slug"]))
        self._title(
            "[b]1/3 · What do you follow?[/b]  Start broad; we'll narrow it down.  [dim](no sports or esports)[/dim]",
            "[dim]Space to select · Enter to continue[/dim]",
        )
        sl.highlighted = 0
        sl.focus()

    @work(exclusive=True)
    async def load_topics(self) -> None:
        slug = self.chosen_cats[self.cat_index]
        cat = next(c for c in self.categories if c["slug"] == slug)
        tag = self.trail[-1][0] if self.trail else slug
        path = [cat["label"], *(label for _, label in self.trail)]
        self._title(f"[b]2/3 · {' › '.join(path)}[/b]", "Loading what's trading on Polymarket…")
        sl = self.query_one("#ob-list", SelectionList)
        sl.clear_options()
        try:
            data = await self.client.topics(tag)
        except ApiError as exc:
            self._title(f"[b]2/3 · {' › '.join(path)}[/b]", f"[red]{escape(str(exc))}[/red]  [dim]Enter to skip[/dim]")
            return
        self.options = {}
        for chip in data.get("chips") or []:
            key = f"tag:{chip['slug']}"
            self.options[key] = {"label": chip["label"], "kind": "tag", "slug": chip["slug"], "category": slug,
                                 "path": [*path, chip["label"]][:6], "tags": [chip["label"]]}
            ex = (chip.get("examples") or [""])[0]
            sl.add_option(Selection(f"🏷  {chip['label']}  [dim]{chip.get('event_count', 0)} markets · ${fmt.compact(chip.get('volume_24h'))} 24h · {escape(ex)[:50]}[/dim]",
                                    key, key in self.picks))
        for ev in data.get("events") or []:
            key = f"event:{ev.get('slug')}"
            self.options[key] = {"label": ev["title"][:120], "kind": "event", "slug": ev.get("slug"), "category": slug,
                                 "path": path[:6], "tags": (ev.get("tags") or [])[:8]}
            sl.add_option(Selection(f"📈 {escape(ev['title'])}  [dim]${fmt.compact(ev.get('volume_24h'))} 24h[/dim]", key, key in self.picks))
        self._refresh_hint()
        if sl.option_count:
            sl.highlighted = 0
        sl.focus()

    def _refresh_hint(self) -> None:
        topics, markets = self._counts()
        slug = self.chosen_cats[self.cat_index]
        cat = next(c for c in self.categories if c["slug"] == slug)
        path = [cat["label"], *(label for _, label in self.trail)]
        self._title(
            f"[b]2/3 · {' › '.join(path)}[/b]  [dim]category {self.cat_index + 1} of {len(self.chosen_cats)}[/dim]",
            f"🏷 topics become news triggers ({topics}/{MAX_TOPICS}) · 📈 markets are watched ({markets}/{MAX_MARKETS})\n"
            "[dim]Space select · d drill into a topic · Backspace up · Enter next[/dim]",
        )

    @on(SelectionList.SelectionToggled)
    def toggled(self, event: SelectionList.SelectionToggled) -> None:
        if self.stage != "topics":
            return
        key = event.selection.value
        sl = self.query_one("#ob-list", SelectionList)
        if key in self.picks:
            self.picks.pop(key)
        else:
            topic = self.options[key]
            topics, markets = self._counts()
            if (topic["kind"] == "event" and markets >= MAX_MARKETS) or (topic["kind"] != "event" and topics >= MAX_TOPICS):
                sl.deselect(key)
                self.notify(f"Up to {MAX_MARKETS if topic['kind'] == 'event' else MAX_TOPICS} of those.", severity="warning")
                return
            self.picks[key] = topic
        self._refresh_hint()

    def action_drill(self) -> None:
        if self.stage != "topics":
            return
        sl = self.query_one("#ob-list", SelectionList)
        if sl.highlighted is None:
            return
        key = sl.get_option_at_index(sl.highlighted).value
        topic = self.options.get(key)
        if not topic or topic["kind"] != "tag" or len(self.trail) >= 3:
            return
        self.trail.append((topic["slug"], topic["label"]))
        self.load_topics()

    def action_back(self) -> None:
        if self.stage == "topics" and self.trail:
            self.trail.pop()
            self.load_topics()

    async def action_next(self) -> None:
        if self.stage == "categories":
            self.chosen_cats = list(self.query_one("#ob-list", SelectionList).selected)
            if not self.chosen_cats:
                self.notify("Pick at least one category.", severity="warning")
                return
            self.chosen_cats = self.chosen_cats[:6]
            self.stage, self.cat_index, self.trail = "topics", 0, []
            self.load_topics()
        elif self.stage == "topics":
            if self.trail:
                self.trail.pop()
                self.load_topics()
                return
            if self.cat_index + 1 < len(self.chosen_cats):
                self.cat_index += 1
                self.load_topics()
                return
            self.stage = "stake"
            self.query_one("#ob-list").display = False
            self.query_one("#ob-stake").display = True
            topics, markets = self._counts()
            self._title(
                f"[b]3/3 · How much per trade?[/b]  [dim]{topics} topics, {markets} markets picked[/dim]",
                "[dim]Trades are paper by default. Enter to build your agent.[/dim]",
            )
            self.query_one("#stake", Input).focus()
        elif self.stage == "stake":
            try:
                stake = float(self.query_one("#stake", Input).value or 10)
                max_stake = float(self.query_one("#max", Input).value or 50)
            except ValueError:
                self.notify("Stake must be a number.", severity="error")
                return
            try:
                await self.client.complete_onboarding(self.chosen_cats, list(self.picks.values()), stake, max(stake, max_stake))
            except ApiError as exc:
                self.notify(str(exc), severity="error", timeout=10)
                return
            self.stage = "building"
            self.query_one("#ob-stake").display = False
            self.query_one("#ob-steps").display = True
            self._title("[b]Building your agent[/b]", "[dim]Researching your topics, writing triggers, opening a wallet… (about a minute)[/dim]")
            self.set_interval(2, self.poll)
        elif self.stage == "done":
            self.app.post_message(Ready())

    @work(exclusive=True)
    async def poll(self) -> None:
        if self.stage != "building":
            return
        try:
            st = await self.client.onboarding_status()
        except ApiError:
            return
        icon = {"done": "[green]✓[/green]", "running": "[yellow]●[/yellow]", "error": "[red]✗[/red]"}
        lines = [f" {icon.get(s['status'], '[dim]○[/dim]')} {s['label']}  [dim]{escape(s.get('detail') or '')}[/dim]" for s in st.get("steps") or []]
        self.query_one("#ob-steps", Static).update("\n".join(lines))
        if st.get("status") == "done":
            self.stage = "done"
            self._title("[b green]Your agent is live.[/b green]", "Press Enter to see your first cards.")
        elif st.get("status") == "error":
            self.stage = "stake"
            self.query_one("#ob-steps").display = False
            self.query_one("#ob-stake").display = True
            self._title("[b red]Building failed[/b red]", f"{escape(st.get('error') or '')}\n[dim]Enter to try again[/dim]")


# ---------------------------------------------------------------- funding


class FundScreen(Screen[None]):
    DEFAULT_CSS = """
    FundScreen { align: center middle; }
    FundScreen > Vertical { width: auto; height: auto; padding: 1 2; border: round $accent; }
    #qr { width: auto; }
    """
    BINDINGS = [Binding("enter,s,escape", "go", "Continue"), Binding("c", "copy", "Copy address")]

    def __init__(self, client: Client) -> None:
        super().__init__()
        self.client = client
        self.address = ""

    def compose(self) -> ComposeResult:
        with Vertical():
            yield Static("[b]Fund your agent[/b]", id="ftitle")
            yield Center(Static("Opening your wallet…", id="qr"))
            yield Static("", id="finfo")
            yield Static("[dim]Enter to start swiping · c copy address[/dim]")

    def on_mount(self) -> None:
        self.refresh_wallet()
        self.set_interval(6, self.refresh_wallet)

    @work(exclusive=True)
    async def refresh_wallet(self) -> None:
        try:
            w = await self.client.wallet()
        except ApiError as exc:
            self.query_one("#qr", Static).update(f"[red]{escape(str(exc))}[/red]")
            return
        paper = w.get("trading_mode") != "live"
        if not w.get("deposit_wallet"):
            if w.get("status") in (None, "pending", "error") and w.get("privy_configured"):
                try:
                    await self.client.setup_wallet()
                except ApiError:
                    pass
            msg = w.get("error") or ("Privy is not configured on this server." if not w.get("privy_configured") else "Creating your Privy wallet…")
            self.query_one("#qr", Static).update(escape(msg))
            if paper:
                self.query_one("#finfo", Static).update("[yellow]Paper trading is on: you can swipe and trade without funding.[/yellow]")
            return
        if self.address != w["deposit_wallet"]:
            self.address = w["deposit_wallet"]
            self.query_one("#qr", Static).update(qr.render(self.address))
        bal = w.get("pusd_balance")
        info = Text()
        info.append(f"\n{self.address}\n", style="bold")
        info.append(f"Send {w.get('collateral', 'pUSD')} on {w.get('network', 'Polygon')} to this address. ", style="dim")
        info.append(f"Balance: {fmt.usd(bal) if bal is not None else '—'}\n", style="bold green" if bal else "dim")
        if paper:
            info.append("Paper trading is on: trades are simulated until the server switches to live.", style="yellow")
        self.query_one("#finfo", Static).update(info)

    def action_copy(self) -> None:
        if self.address:
            self.app.copy_to_clipboard(self.address)
            self.notify("Address copied")

    def action_go(self) -> None:
        config.save(funded_seen=True)
        self.app.post_message(Ready())


# ---------------------------------------------------------------- main


class CardView(Static, can_focus=True):
    """The top card of the stack. Left-click passes, right-click trades."""

    DEFAULT_CSS = "CardView { height: auto; padding: 0 1; }"

    def on_mouse_down(self, event: events.MouseDown) -> None:
        if event.button == 1:
            self.post_message(Swipe("left"))
        elif event.button == 3:
            self.post_message(Swipe("right"))


class Swipe(Message):
    def __init__(self, direction: str) -> None:
        super().__init__()
        self.direction = direction


class Ready(Message):
    """Onboarding or funding finished: show the stack."""


class StackPane(Vertical):
    """For You and Remix share this: a LIFO stack that finishes a news group before the next."""

    DEFAULT_CSS = """
    StackPane { height: 1fr; }
    StackPane > VerticalScroll { height: 1fr; }
    StackPane .status { height: auto; padding: 0 1; color: $text-muted; }
    """

    def __init__(self, client: Client, mode: str, **kw: Any) -> None:
        super().__init__(**kw)
        self.client, self.mode = client, mode
        self.cards: list[dict[str, Any]] = []
        self.custom: dict[str, dict[str, Any]] = {}
        self.history: dict[str, list[float]] = {}
        self.last_pass: dict[str, Any] | None = None
        self.default_stake = 10.0
        self.extra: dict[str, Any] = {}
        self.busy = False

    def compose(self) -> ComposeResult:
        yield Static("", classes="status")
        with VerticalScroll():
            yield CardView("Dealing cards…")

    def on_mount(self) -> None:
        self.reload()
        self.set_interval(FEED_REFRESH_S, self.reload)

    @property
    def top(self) -> dict[str, Any] | None:
        return self.cards[0] if self.cards else None

    @work(exclusive=True, group="feed")
    async def reload(self) -> None:
        top = self.top
        try:
            data = await self.client.feed(self.mode, (top or {}).get("event", {}).get("id") if self.mode == "for_you" else None)
        except ApiError as exc:
            self.query_one(".status", Static).update(f"[red]{escape(str(exc))}[/red]")
            return
        cards = data.get("cards") or []
        if top:  # never yank the card you're looking at
            same = next((c for c in cards if c["id"] == top["id"]), None)
            if same:
                cards = [same, *(c for c in cards if c["id"] != top["id"])]
        new = len({c["id"] for c in cards} - {c["id"] for c in self.cards})
        if self.cards and new:
            self.app.bell()
            self.notify(f"{new} new card{'s' if new > 1 else ''} from the news", timeout=4)
        self.cards = cards
        self.extra = data
        self.paint()

    def _group(self, card: dict[str, Any]) -> tuple[int, int] | None:
        eid = card.get("event", {}).get("id")
        group = [c for c in self.cards if c.get("event", {}).get("id") == eid]
        if len(group) < 2 and not card.get("group"):
            return None
        g = card.get("group") or {}
        total = int(g.get("size") or len(group))
        return max(0, total - len(group)), total

    def paint(self) -> None:
        view = self.query_one(CardView)
        status = self.query_one(".status", Static)
        top = self.top
        if not top:
            if self.mode == "remix":
                n = self.extra.get("following", 0)
                view.update(Text.from_markup(
                    "\n[b]Remix is empty.[/b]\n\nRemix deals you picks from agents you follow"
                    f"{' (you follow ' + str(n) + ')' if n else ''}.\n\nPress [b]/[/b] to find people to follow."
                ))
            else:
                pending = self.extra.get("pending_events") or []
                lines = ["\n[b]You're all caught up.[/b]\n"]
                if pending:
                    lines.append("Your agent is reading: " + "; ".join(escape(p.get("headline") or "") for p in pending[:2]))
                lines.append("New cards arrive as the news breaks. Meanwhile:")
                lines.append("  [b]Tab[/b] → Remix (friends' picks)   [b]n[/b] → feed the agent a headline   [b]/[/b] → find people")
                view.update(Text.from_markup("\n".join(lines)))
            status.update(f"{len(self.cards)} cards")
            return
        if top["id"] not in self.history:
            self.load_history(top["id"])
        view.update(cardview.render(
            top, mode=self.mode, custom=self.custom.get(top["id"], {}), default_stake=self.default_stake,
            history=self.history.get(top["id"]), position=self._group(top),
        ))
        ev = top.get("event") or {}
        headline = f"📰 {fmt.link(ev.get('url'), escape(ev.get('headline') or ''))}" if ev.get("headline") else ""
        status.update(Text.from_markup(f"{headline}\n[dim]{len(self.cards)} in stack · ← pass · → trade · e edit · r reasoning · s save · z undo · m open market[/dim]"))

    @work(group="history")
    async def load_history(self, card_id: str) -> None:
        try:
            self.history[card_id] = await self.client.history(card_id)
        except ApiError:
            self.history[card_id] = []
        if self.top and self.top["id"] == card_id:
            self.paint()

    # -- actions --------------------------------------------------------
    async def swipe_left(self) -> None:
        top = self.top
        if not top or self.busy:
            return
        self.cards.pop(0)
        self.last_pass = top
        self.paint()
        try:
            await self.client.pass_card(top["id"], self.mode)
        except ApiError as exc:
            self.notify(str(exc), severity="error")

    async def undo(self) -> None:
        card = self.last_pass
        if not card:
            return
        self.last_pass = None
        try:
            await self.client.undo_pass(card["id"])
        except ApiError as exc:
            self.notify(str(exc), severity="error")
            return
        self.cards.insert(0, card)
        self.paint()

    def swipe_right(self) -> None:
        top = self.top
        if not top or self.busy:
            return

        def done(position: dict | None) -> None:
            if not position:
                return
            if self.cards and self.cards[0]["id"] == top["id"]:
                self.cards.pop(0)
            self.paint()
            self.notify(f"✓ {position.get('status', 'open').title()}: {top['market']['outcome']} on {top['market']['title'][:50]}\n🧠 Your agent is learning from this trade…", timeout=6)
            self.app.refresh_banner()

        self.app.push_screen(QuoteModal(self.client, top, self.mode, self.custom.get(top["id"], {})), done)

    def edit(self) -> None:
        top = self.top
        if not top:
            return
        n = cardview.numbers(top, self.custom.get(top["id"], {}), self.mode, self.default_stake)

        def done(values: dict | None) -> None:
            if values is None:
                return
            mine = self.custom.setdefault(top["id"], {})
            mine.update(values)
            self.paint()

        self.app.push_screen(EditModal(n, self.mode), done)

    def reset(self) -> None:
        if self.top:
            self.custom.pop(self.top["id"], None)
            self.paint()

    async def toggle_save(self) -> None:
        top = self.top
        if not top:
            return
        try:
            await self.client.save(top["id"], not top.get("saved"))
        except ApiError as exc:
            self.notify(str(exc), severity="error")
            return
        top["saved"] = not top.get("saved")
        self.paint()

    async def follow_author(self) -> None:
        who = (self.top or {}).get("suggested_by") or {}
        if not who.get("user_id"):
            return
        try:
            await self.client.follow(who["user_id"], True)
            self.notify(f"Following @{who.get('handle')}")
        except ApiError as exc:
            self.notify(str(exc), severity="error")


class PositionsPane(Vertical):
    DEFAULT_CSS = """
    PositionsPane { height: 1fr; }
    PositionsPane DataTable { height: 1fr; }
    PositionsPane #psum { height: auto; padding: 0 1; }
    """

    def __init__(self, client: Client, **kw: Any) -> None:
        super().__init__(**kw)
        self.client = client
        self.rows: list[dict[str, Any]] = []
        self.armed: str | None = None

    def compose(self) -> ComposeResult:
        yield Static("", id="psum")
        yield DataTable(cursor_type="row", zebra_stripes=True)

    def on_mount(self) -> None:
        self.query_one(DataTable).add_columns("Market", "Side", "Status", "Entry", "Now", "TP / SL", "Stake", "P&L", "Opened")
        self.reload()
        self.set_interval(15, self.reload)

    @work(exclusive=True, group="positions")
    async def reload(self) -> None:
        try:
            data = await self.client.positions("all")
        except ApiError as exc:
            self.query_one("#psum", Static).update(f"[red]{escape(str(exc))}[/red]")
            return
        self.rows = data.get("positions") or []
        s = data.get("summary") or {}
        wr = s.get("win_rate")
        self.query_one("#psum", Static).update(Text.from_markup(
            f"[b]{s.get('open', 0)} open[/b] · unrealized {fmt.usd(s.get('unrealized_pnl'), True)} · realized {fmt.usd(s.get('realized_pnl'), True)}"
            f"{' · win rate ' + str(round(wr * 100)) + '%' if wr is not None else ''} · [dim]{s.get('trading_mode', '')} · x x to close the selected position[/dim]"
        ))
        table = self.query_one(DataTable)
        row = table.cursor_row
        table.clear()
        for p in self.rows:
            pnl = p.get("unrealized_pnl") if p["status"] in {"open", "closing"} else p.get("realized_pnl")
            color = "green" if (pnl or 0) >= 0 else "red"
            table.add_row(
                (p.get("title") or p.get("condition_id", ""))[:44],
                p.get("outcome", ""),
                p["status"],
                fmt.cents(p.get("entry_price") or p.get("avg_price")),
                fmt.cents(p.get("last_price") or p.get("exit_price")),
                f"{fmt.cents(p.get('target_price'))} / {fmt.cents(p.get('stop_loss'))}",
                fmt.usd(p.get("stake_usd")),
                Text(fmt.usd(pnl, True) if pnl is not None else "—", style=color),
                fmt.ago(p.get("created_at")),
            )
        if self.rows:
            table.move_cursor(row=min(row, len(self.rows) - 1))

    async def close_selected(self) -> None:
        table = self.query_one(DataTable)
        if not self.rows:
            return
        p = self.rows[min(table.cursor_row, len(self.rows) - 1)]
        if p["status"] not in {"open", "pending", "closing"}:
            self.notify("That position is already closed.")
            return
        if self.armed != p["id"]:
            self.armed = p["id"]
            self.notify(f"Press x again to close {p.get('outcome')} on {(p.get('title') or '')[:40]}", timeout=4)
            return
        self.armed = None
        try:
            await self.client.close_position(p["id"])
            self.notify("Position closed")
        except ApiError as exc:
            self.notify(str(exc), severity="error")
        self.reload()


class AgentPane(VerticalScroll):
    def __init__(self, client: Client, **kw: Any) -> None:
        super().__init__(**kw)
        self.client = client
        self.agent: dict[str, Any] | None = None

    def compose(self) -> ComposeResult:
        yield Static("Loading your agent…", id="abody")

    def on_mount(self) -> None:
        self.reload()
        self.set_interval(10, self.reload)

    @work(exclusive=True, group="agent")
    async def reload(self) -> None:
        try:
            data = await self.client.agent()
        except ApiError as exc:
            self.query_one("#abody", Static).update(f"[red]{escape(str(exc))}[/red]")
            return
        a = data.get("agent")
        self.agent = a
        if not a:
            self.query_one("#abody", Static).update("No agent yet.")
            return
        out = Text()
        active = a.get("status") == "active"
        out.append(f"{a.get('name') or 'Your agent'}  ", style="bold")
        out.append("● active" if active else "❚❚ paused", style="green" if active else "yellow")
        out.append(f"   stake ${a.get('stake_usd')} · max ${a.get('max_stake_usd')} · memory {data['memory']['nodes']} nodes / {data['memory']['edges']} links\n", style="dim")
        if a.get("thesis"):
            out.append("\nThesis  ", style="bold cyan")
            out.append(f"{a['thesis']}\n", style="italic")
        if a.get("preferences"):
            out.append("\nWhat it learned from your trades\n", style="bold cyan")
            out.append(f"{a['preferences']}\n")
        out.append("\nNews triggers\n", style="bold cyan")
        for t in data.get("triggers") or []:
            out.append(f"  {'●' if t.get('enabled') else '○'} {t.get('name')}", style="" if t.get("enabled") else "dim")
            out.append(f"  {t.get('topic') or ''}\n", style="dim")
        out.append("\nRecent news it read\n", style="bold cyan")
        for e in data.get("events") or []:
            mark = {"matched": "✓", "no_match": "·", "error": "✗"}.get(e.get("status"), "…")
            line = f"  {mark} {fmt.ago(e.get('received_at')):>9}  "
            out.append(line, style="dim")
            out.append_text(Text.from_markup(fmt.link(e.get("url"), escape((e.get("headline") or "")[:90]))))
            out.append(f"  {e['cards']} cards\n" if e.get("cards") else f"  {e.get('no_match_reason') or e.get('status') or ''}\n", style="dim")
        out.append("\np pause/resume · n feed it a headline", style="dim")
        self.query_one("#abody", Static).update(out)

    async def toggle(self) -> None:
        if not self.agent:
            return
        status = "paused" if self.agent.get("status") == "active" else "active"
        try:
            await self.client.patch_agent(status=status)
            self.notify(f"Agent {status}")
        except ApiError as exc:
            self.notify(str(exc), severity="error")
        self.reload()


class MainScreen(Screen[None]):
    BINDINGS = [
        Binding("left,h", "swipe('left')", "Pass"),
        Binding("right,l", "swipe('right')", "Trade"),
        Binding("e", "edit", "Edit"),
        Binding("r", "reasoning", "Reasoning"),
        Binding("s", "save", "Save", show=False),
        Binding("z", "undo", "Undo pass"),
        Binding("u", "reset", "Reset numbers", show=False),
        Binding("m", "market", "Open market", show=False),
        Binding("f", "follow", "Follow", show=False),
        Binding("slash", "people", "People"),
        Binding("n", "simulate", "Feed news"),
        Binding("p", "pause", "Pause agent", show=False),
        Binding("x", "close", "Close pos.", show=False),
        Binding("w", "fund", "Wallet"),
        Binding("1", "tab('stack')", "Stack", show=False),
        Binding("2", "tab('remix')", "Remix", show=False),
        Binding("3", "tab('positions')", "Positions", show=False),
        Binding("4", "tab('agent')", "Agent", show=False),
    ]

    def __init__(self, client: Client, me: dict[str, Any]) -> None:
        super().__init__()
        self.client, self.me = client, me

    def compose(self) -> ComposeResult:
        yield Banner("", id="banner")
        with TabbedContent(initial="stack"):
            with TabPane("For You", id="stack"):
                yield StackPane(self.client, "for_you", id="for_you")
            with TabPane("Remix", id="remix"):
                yield StackPane(self.client, "remix", id="remix_stack")
            with TabPane("Positions", id="positions"):
                yield PositionsPane(self.client)
            with TabPane("Agent", id="agent"):
                yield AgentPane(self.client)
        yield Footer()

    _seen_notes: set[str] | None = None

    @work(exclusive=True, group="notes")
    async def poll_notes(self) -> None:
        """Toast what the agent learned from your right swipes."""
        try:
            notes = (await self.client.notifications()).get("notifications") or []
        except ApiError:
            return
        learned = [n for n in notes if n.get("kind") == "learned"]
        if self._seen_notes is None:
            self._seen_notes = {n["id"] for n in learned}
            return
        for n in reversed(learned):
            if n["id"] not in self._seen_notes:
                self._seen_notes.add(n["id"])
                self.notify(f"🧠 {n.get('title')}", title="Your agent learned", timeout=10)

    def on_mount(self) -> None:
        self.poll_notes()
        self.set_interval(8, self.poll_notes)
        stake = float((self.me.get("agent") or {}).get("stake_usd") or self.me.get("features", {}).get("default_stake_usd") or 10)
        for pane in self.query(StackPane):
            pane.default_stake = stake
        self.query_one("#for_you", StackPane).query_one(CardView).focus()

    @property
    def tab(self) -> str:
        return self.query_one(TabbedContent).active

    def stack(self) -> StackPane | None:
        return {"stack": self.query_one("#for_you", StackPane), "remix": self.query_one("#remix_stack", StackPane)}.get(self.tab)

    @on(Swipe)
    async def on_swipe(self, message: Swipe) -> None:
        await self.action_swipe(message.direction)

    @on(TabbedContent.TabActivated)
    def tab_changed(self) -> None:
        pane = self.stack()
        if pane:
            pane.paint()

    async def action_swipe(self, direction: str) -> None:
        pane = self.stack()
        if not pane:
            return
        if direction == "left":
            await pane.swipe_left()
            if self.tab == "stack" and not pane.cards:
                remix = self.query_one("#remix_stack", StackPane)
                if remix.cards:
                    self.notify("Stack empty: switched to Remix", timeout=3)
                    self.query_one(TabbedContent).active = "remix"
        else:
            pane.swipe_right()

    def action_edit(self) -> None:
        if pane := self.stack():
            pane.edit()

    def action_reset(self) -> None:
        if pane := self.stack():
            pane.reset()

    def action_reasoning(self) -> None:
        pane = self.stack()
        if pane and pane.top:
            self.app.push_screen(ReasoningModal(self.client, pane.top))

    async def action_save(self) -> None:
        if pane := self.stack():
            await pane.toggle_save()

    async def action_undo(self) -> None:
        if pane := self.stack():
            await pane.undo()

    def action_market(self) -> None:
        pane = self.stack()
        url = ((pane.top or {}).get("market") or {}).get("url") if pane else None
        if url:
            self.app.open_url(url)

    async def action_follow(self) -> None:
        if pane := self.stack():
            await pane.follow_author()

    def action_people(self) -> None:
        self.app.push_screen(PeopleModal(self.client))

    def action_simulate(self) -> None:
        async def fire(headline: str | None) -> None:
            if headline is None:
                return
            try:
                await self.client.simulate(headline or None)
            except ApiError as exc:
                self.notify(str(exc), severity="error", timeout=8)
                return
            self.notify("Your agent is reading it. Cards land here in about a minute.", timeout=6)

        self.app.push_screen(
            TextPrompt("Feed your agent a headline", "Type a headline, or leave it blank for the freshest story on your topics.",
                       "e.g. Fed signals a cut in December"),
            lambda h: self.run_worker(fire(h)),
        )

    async def action_pause(self) -> None:
        if self.tab == "agent":
            await self.query_one(AgentPane).toggle()

    async def action_close(self) -> None:
        if self.tab == "positions":
            await self.query_one(PositionsPane).close_selected()

    def action_fund(self) -> None:
        self.app.push_screen(FundScreen(self.client))

    def action_tab(self, tab: str) -> None:
        self.query_one(TabbedContent).active = tab


# ---------------------------------------------------------------- app


class ConduenceApp(App[None]):
    TITLE = "Conduence"
    CSS = """
    Screen { background: $background; }
    #boot { align: center middle; }
    """
    BINDINGS = [Binding("q", "quit", "Quit"), Binding("ctrl+c", "quit", "Quit", show=False, priority=True)]

    def __init__(self, api: str | None = None) -> None:
        super().__init__()
        self.api = (api or config.api_url()).rstrip("/")
        self.client = Client(self.api)
        self.me: dict[str, Any] = {}
        self.summary = ""
        self._agent_state = ""

    def compose(self) -> ComposeResult:
        with Vertical(id="boot"):
            yield LoadingIndicator()
            yield Center(Static("Starting Conduence…", id="boot-msg"))

    def on_mount(self) -> None:
        self.boot()
        self.set_interval(2, self.heartbeat)
        self.set_interval(20, self.refresh_banner)

    def say(self, msg: str) -> None:
        try:
            self.query_one("#boot-msg", Static).update(msg)
        except Exception:  # noqa: BLE001 - boot screen already gone
            pass

    @work(exclusive=True, group="boot")
    async def boot(self) -> None:
        self.say(f"Connecting to {self.api}…")
        reason = await asyncio.to_thread(server.ensure, self.api)
        if reason:
            self.say(f"[red]{escape(reason)}[/red]\n\n[dim]q to quit[/dim]")
            return
        try:
            cfg = await self.client.server_config()
        except ApiError as exc:
            self.say(f"[red]{escape(str(exc))}[/red]")
            return
        missing = [k for k in cfg.get("missing_keys") or [] if k.startswith("SUPABASE")]
        if missing:
            self.say(f"[red]The API needs a database.[/red]\nSet {', '.join(missing)} in backend/.env, then run [b]conduence server stop[/b] and start again.\n\n[dim]q to quit[/dim]")
            return
        if not self.client.token:
            name = await self.push_screen_wait(NameScreen())
            try:
                reg = await self.client.register(name or None)
            except ApiError as exc:
                self.say(f"[red]{escape(str(exc))}[/red]")
                return
            config.save(token=reg["token"], user_id=reg["user_id"], api=self.api)
            self.client.token = reg["token"]
        try:
            self.me = await self.client.me()
        except ApiError as exc:
            if exc.status == 401:
                config.save(token=None)
                self.say("[red]Your saved login was rejected by this server.[/red] Run [b]conduence logout[/b] and start again.")
            else:
                self.say(f"[red]{escape(str(exc))}[/red]")
            return
        self.route()

    def route(self) -> None:
        profile = self.me.get("profile") or {}
        if profile.get("onboarding_status") != "done":
            self.push_screen(OnboardingScreen(self.client))
        elif not config.load().get("funded_seen"):
            self.push_screen(FundScreen(self.client))
        else:
            self.show_main()

    def show_main(self) -> None:
        while len(self.screen_stack) > 1:
            self.pop_screen()
        self.push_screen(MainScreen(self.client, self.me))
        self.refresh_banner()

    @on(Ready)
    async def handle_ready(self) -> None:
        try:
            self.me = await self.client.me()
        except ApiError:
            pass
        if not config.load().get("funded_seen"):
            while len(self.screen_stack) > 1:
                self.pop_screen()
            self.push_screen(FundScreen(self.client))
        else:
            self.show_main()

    def heartbeat(self) -> None:
        config.beat()
        state = config.code_agent()
        key = f"{state.get('state')}:{state.get('at')}"
        if key != self._agent_state:
            first = not self._agent_state
            self._agent_state = key
            if not first and state.get("state") == "done":
                self.bell()
                self.notify("✅ Your coding agent finished. Back to work!", timeout=10, severity="warning")
            self.paint_banner()

    @work(exclusive=True, group="banner")
    async def refresh_banner(self) -> None:
        if not self.client.token:
            return
        try:
            data = await self.client.positions("open")
        except ApiError:
            return
        s = data.get("summary") or {}
        self.summary = f"{s.get('open', 0)} open · {fmt.usd(s.get('unrealized_pnl'), True)} · {s.get('trading_mode', '')}"
        self.paint_banner()

    def paint_banner(self) -> None:
        try:
            banner = self.screen.query_one("#banner", Banner)
        except Exception:  # noqa: BLE001 - not on the main screen
            return
        profile = self.me.get("profile") or {}
        state = config.code_agent()
        agent = ""
        if state.get("state") == "working":
            mins = int((time.time() - float(state.get("at") or time.time())) // 60)
            agent = f"[yellow]⟳ coding agent working{f' {mins}m' if mins else ''}[/yellow]"
        elif state.get("state") == "done":
            agent = "[green]✓ coding agent done[/green]"
        banner.update(Text.from_markup(
            f"[b cyan]Conduence[/b cyan]  @{profile.get('handle') or '—'}  ·  {self.summary}   {agent}"
        ))

    async def on_unmount(self) -> None:
        await self.client.aclose()
