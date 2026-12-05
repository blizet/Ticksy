from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from app.auth import AuthedUser, current_user, public_auth_config
from app.config import get_settings
from app.store import ensure_profile, get_agent

router = APIRouter()


def features() -> dict[str, Any]:
    s = get_settings()
    return {
        "llm": s.llm_ready,
        "model": s.llm_model,
        "reasoning_effort": s.llm_reasoning_effort,
        "firecrawl": bool(s.firecrawl_api_key),
        "newsliquid": s.newsliquid_ready,
        "news_stream": s.wss_ready and s.enable_news_wss,
        "hedera": s.hedera_ready,
        "hedera_network": s.hedera_network,
        "privy": s.privy_ready,
        "builder": s.builder_ready,
        "trading_mode": s.trading_mode,
        "kill_switch": s.trading_kill_switch,
        "max_stake_usd": s.max_stake_usd,
        "default_stake_usd": s.default_stake_usd,
        "simulate": s.enable_simulate,
        "workers": "fleet" if s.fleet_mode else "local",
        "zep": s.zep_ready,
    }


@router.get("/api/config")
async def config() -> dict[str, Any]:
    s = get_settings()
    missing = s.missing_required()
    return {"ready": not missing, "missing_keys": missing, "auth": public_auth_config(), "features": features()}


@router.get("/api/health")
async def health() -> dict[str, Any]:
    from app.main import stream
    from app.trading.watcher import watcher

    return {
        "ok": True,
        "news_stream": stream.status() if stream else None,
        "watcher": {
            "last_tick_at": watcher.last_tick_at.isoformat() if watcher.last_tick_at else None,
            "last_error": watcher.last_error,
        },
    }


@router.get("/api/me")
async def me(user: AuthedUser = Depends(current_user)) -> dict[str, Any]:
    from app.trading.wallets import get_wallet

    profile = await ensure_profile(user.user_id, display_name=user.display_name, email=user.email)
    agent = await get_agent(user.user_id)
    wallet = await get_wallet(user.user_id)
    return {
        "user_id": user.user_id,
        "email": user.email,
        "profile": profile,
        "agent": agent,
        "wallet": {k: (wallet or {}).get(k) for k in ("status", "deposit_wallet", "signer_address", "error")},
        "features": features(),
    }


class CliRegisterIn(BaseModel):
    display_name: str | None = Field(default=None, max_length=60)


@router.post("/api/cli/register")
async def cli_register(body: CliRegisterIn) -> dict[str, Any]:
    """Create an account for a terminal and return its device token (stored in ~/.conduence)."""
    import os
    import uuid

    from fastapi import HTTPException

    from app.auth import issue_cli_token

    if os.getenv("ALLOW_CLI_REGISTER", "1").strip().lower() in {"0", "false", "no"}:
        raise HTTPException(403, "New terminal accounts are disabled on this server.")
    if not get_settings().db_ready:
        raise HTTPException(503, "The database is not configured (SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY).")
    user_id = str(uuid.uuid4())
    name = (body.display_name or "").strip() or None
    profile = await ensure_profile(user_id, display_name=name)
    return {"user_id": user_id, "token": issue_cli_token(user_id, name), "handle": profile.get("handle")}
