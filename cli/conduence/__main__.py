"""`conduence`: one command to swipe markets while your coding agent works."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import __version__, config, fmt, server

CLAUDE_SETTINGS = Path.home() / ".claude" / "settings.json"
HOOK_MARK = "conduence hook"


# ---------------------------------------------------------------- status


async def _status(api: str) -> int:
    from .client import ApiError, Client

    if not config.load().get("token"):
        print("Not set up yet: run `conduence`.")
        return 1
    client = Client(api)
    try:
        data = await client.positions("open")
        feed = await client.feed("for_you")
    except ApiError as exc:
        print(f"conduence: {exc}")
        return 1
    finally:
        await client.aclose()
    s = data.get("summary") or {}
    cards = len(feed.get("cards") or [])
    print(f"{s.get('open', 0)} open · unrealized {fmt.usd(s.get('unrealized_pnl'), True)} · "
          f"realized {fmt.usd(s.get('realized_pnl'), True)} · {cards} cards waiting · {s.get('trading_mode', '')}")
    return 0


# ---------------------------------------------------------------- hooks


def _command() -> str:
    exe = shutil.which("conduence")
    if exe:
        return f'"{exe}"' if " " in exe else exe
    return f'"{sys.executable}" -m conduence'


def _split_pane() -> bool:
    """Open the TUI next to the coding agent, if the terminal can split."""
    cmd = _command()
    if os.getenv("TMUX") and shutil.which("tmux"):
        subprocess.Popen(["tmux", "split-window", "-h", "-d", "-l", "45%", cmd])  # noqa: S603,S607
        return True
    if os.getenv("WT_SESSION") and shutil.which("wt"):
        subprocess.Popen(["wt", "-w", "0", "split-pane", "-V", "-s", "0.45", "cmd", "/c", cmd])  # noqa: S603,S607
        return True
    return False


def hook(action: str, args: argparse.Namespace) -> int:
    if action == "start":
        # Claude Code sends the hook's JSON on stdin; we don't need it.
        config.set_code_agent("working")
        if config.load().get("token") and not config.load().get("no_autopen") and not config.tui_running():
            _split_pane()
        return 0
    if action == "stop":
        config.set_code_agent("done")
        return 0
    if action == "install":
        return _install_hooks()
    if action == "uninstall":
        return _uninstall_hooks()
    print(f"unknown hook action {action}")
    return 2


def _load_settings() -> dict:
    try:
        return json.loads(CLAUDE_SETTINGS.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def _write_settings(data: dict) -> None:
    CLAUDE_SETTINGS.parent.mkdir(parents=True, exist_ok=True)
    if CLAUDE_SETTINGS.exists():
        backup = CLAUDE_SETTINGS.with_suffix(f".json.bak-{int(time.time())}")
        shutil.copy2(CLAUDE_SETTINGS, backup)
        print(f"Backed up your settings to {backup}")
    CLAUDE_SETTINGS.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _strip(data: dict) -> dict:
    hooks = data.get("hooks") or {}
    for event in list(hooks):
        kept = []
        for group in hooks[event]:
            group = {**group, "hooks": [h for h in group.get("hooks", []) if HOOK_MARK not in str(h.get("command", ""))]}
            if group["hooks"]:
                kept.append(group)
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event)
    if hooks:
        data["hooks"] = hooks
    else:
        data.pop("hooks", None)
    return data


def _install_hooks() -> int:
    try:
        data = _strip(_load_settings())
    except json.JSONDecodeError as exc:
        print(f"{CLAUDE_SETTINGS} is not valid JSON ({exc}); fix it first.")
        return 1
    cmd = _command()
    hooks = data.setdefault("hooks", {})
    hooks.setdefault("UserPromptSubmit", []).append({"hooks": [{"type": "command", "command": f"{cmd} hook start", "timeout": 10}]})
    hooks.setdefault("Stop", []).append({"hooks": [{"type": "command", "command": f"{cmd} hook stop", "timeout": 10}]})
    _write_settings(data)
    print("Installed. When Claude Code starts working, Conduence opens beside it (tmux / Windows Terminal),")
    print("and pings you when the agent is done. Undo with `conduence hook uninstall`.")
    return 0


def _uninstall_hooks() -> int:
    try:
        data = _load_settings()
    except json.JSONDecodeError as exc:
        print(f"{CLAUDE_SETTINGS} is not valid JSON ({exc}).")
        return 1
    _write_settings(_strip(data))
    print("Removed the Conduence hooks from Claude Code.")
    return 0


# ---------------------------------------------------------------- main


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="conduence", description="Swipe Polymarket ideas from the news while your coding agent works.")
    parser.add_argument("--api", help=f"API URL (default {config.DEFAULT_API}, or $CONDUENCE_API)")
    parser.add_argument("--version", action="version", version=f"conduence {__version__}")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("status", help="one line: open positions, P&L and waiting cards (for prompts and status bars)")
    h = sub.add_parser("hook", help="Claude Code integration")
    h.add_argument("action", choices=["install", "uninstall", "start", "stop"])
    s = sub.add_parser("server", help="the local API started by conduence")
    s.add_argument("action", choices=["start", "stop", "log"])
    sub.add_parser("logout", help="forget this terminal's account token")
    args = parser.parse_args(argv)

    if args.api:
        os.environ["CONDUENCE_API"] = args.api
    api = config.api_url()

    if args.cmd == "status":
        return asyncio.run(_status(api))
    if args.cmd == "hook":
        return hook(args.action, args)
    if args.cmd == "server":
        if args.action == "stop":
            print(server.stop())
            return 0
        if args.action == "log":
            print(config.BACKEND_LOG)
            return 0
        reason = server.ensure(api)
        print(reason or f"API is up at {api}")
        return 1 if reason else 0
    if args.cmd == "logout":
        config.logout()
        print("Logged out. Your next `conduence` creates a new account.")
        return 0

    from .app import ConduenceApp

    ConduenceApp(api).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
