"""Start the local API on demand, so `conduence` is the only command you run."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

from . import config


def backend_dir() -> Path | None:
    explicit = os.getenv("CONDUENCE_BACKEND_DIR")
    candidates = [Path(explicit)] if explicit else []
    candidates.append(Path(__file__).resolve().parents[2] / "backend")  # repo checkout: cli/ next to backend/
    for path in candidates:
        if (path / "app" / "main.py").exists():
            return path
    return None


def _python(backend: Path) -> str:
    for rel in ("Scripts/python.exe", "bin/python"):
        exe = backend / ".venv" / rel
        if exe.exists():
            return str(exe)
    return sys.executable


def is_up(api: str, timeout: float = 1.5) -> bool:
    try:
        return httpx.get(f"{api}/api/health", timeout=timeout).status_code == 200
    except httpx.HTTPError:
        return False


def _local(api: str) -> tuple[str, int] | None:
    url = httpx.URL(api)
    if url.host in {"127.0.0.1", "localhost"}:
        return url.host, url.port or 80
    return None


def ensure(api: str, wait_s: float = 40.0) -> str:
    """Return "" when the API is reachable, else a reason it could not be started."""
    if is_up(api):
        return ""
    local = _local(api)
    if not local:
        return f"The API at {api} is not responding."
    backend = backend_dir()
    if not backend:
        return f"No API at {api}, and no backend/ folder to start one from (set CONDUENCE_BACKEND_DIR)."
    config.HOME.mkdir(parents=True, exist_ok=True)
    log = open(config.BACKEND_LOG, "ab")  # noqa: SIM115 - handed to the child process
    cmd = [_python(backend), "-m", "uvicorn", "app.main:app", "--host", local[0], "--port", str(local[1])]
    kwargs: dict = {"cwd": str(backend), "stdout": log, "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)  # noqa: S603 - fixed argv
    config.BACKEND_PID.write_text(str(proc.pid), encoding="utf-8")
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if proc.poll() is not None:
            return f"The API exited on startup; see {config.BACKEND_LOG}."
        if is_up(api):
            return ""
        time.sleep(0.5)
    return f"The API did not come up within {int(wait_s)}s; see {config.BACKEND_LOG}."


def stop() -> str:
    try:
        pid = int(config.BACKEND_PID.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "No API started by conduence is recorded."
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, check=False)  # noqa: S603,S607
    else:
        import signal

        try:
            os.killpg(pid, signal.SIGTERM)
        except OSError:
            pass
    config.BACKEND_PID.unlink(missing_ok=True)
    return f"Stopped the API (pid {pid})."
