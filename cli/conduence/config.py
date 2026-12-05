"""Local state in ~/.conduence: the device token, API address and coding-agent status."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

HOME = Path(os.getenv("CONDUENCE_HOME") or Path.home() / ".conduence")
CONFIG = HOME / "config.json"
AGENT_STATE = HOME / "code_agent.json"
HEARTBEAT = HOME / "tui.heartbeat"
BACKEND_LOG = HOME / "backend.log"
BACKEND_PID = HOME / "backend.pid"
# The Ticksy API every install uses. People create an account on it; nobody configures it.
DEFAULT_API = "https://conduence-api.xh10jb5s0mn06.us-east-1.cs.amazonlightsail.com"


def _read(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write(path: Path, data: dict[str, Any]) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(path)
    if path == CONFIG:
        try:
            os.chmod(path, 0o600)  # the device token is a credential
        except OSError:
            pass


def load() -> dict[str, Any]:
    return _read(CONFIG)


def save(**values: Any) -> dict[str, Any]:
    data = {**load(), **values}
    _write(CONFIG, data)
    return data


def api_url() -> str:
    # CONDUENCE_API (or --api) is a developer override; a saved address is ignored so every
    # install lands on the hosted backend.
    return (os.getenv("CONDUENCE_API") or DEFAULT_API).rstrip("/")


def logout() -> None:
    data = load()
    for key in ("token", "user_id", "handle"):
        data.pop(key, None)
    _write(CONFIG, data)


# -- coding-agent status, written by Claude Code hooks and read by the TUI ----

def set_code_agent(state: str, detail: str = "") -> None:
    _write(AGENT_STATE, {"state": state, "detail": detail, "at": time.time()})


def code_agent() -> dict[str, Any]:
    return _read(AGENT_STATE)


def beat() -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    HEARTBEAT.write_text(str(time.time()), encoding="utf-8")


def tui_running(max_age_s: float = 6.0) -> bool:
    try:
        return time.time() - float(HEARTBEAT.read_text(encoding="utf-8")) < max_age_s
    except (OSError, ValueError):
        return False
