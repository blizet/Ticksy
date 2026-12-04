"""Per-user Privy server wallet, created during onboarding, and its pUSD balance."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from app.config import get_settings
from app.db import db, eq

logger = logging.getLogger(__name__)

PUSD = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
_BALANCE_OF = "0x70a08231"
_DECIMALS = "0x313ce567"
_decimals_cache: int | None = None


async def get_wallet(user_id: str) -> dict[str, Any] | None:
    return await db().one("user_wallets", [("user_id", eq(user_id))])


async def _save(user_id: str, values: dict[str, Any]) -> dict[str, Any]:
    rows = await db().insert("user_wallets", {"user_id": user_id, **values}, upsert=True, on_conflict="user_id")
    return rows[0] if rows else {"user_id": user_id, **values}


def _privy():
    from app.trading.privy import PrivyClient

    s = get_settings()
    return PrivyClient(app_id=s.privy_app_id, app_secret=s.privy_app_secret, authorization_key=s.privy_authorization_key)


def _create_or_find_sync(user_id: str, quorum_id: str) -> dict[str, Any]:
    from app.trading.privy import PrivyError

    privy = _privy()
    try:
        try:
            return privy.create_wallet(external_id=user_id, owner_quorum_id=quorum_id)
        except PrivyError as exc:
            # A retried onboarding already made it: external_id is unique per app.
            if "409" in str(exc) or "external" in str(exc).lower():
                return privy.get(f"/v1/wallets/ext_wal_{user_id}")
            raise
    finally:
        privy.close()


async def provision_wallet(user_id: str) -> dict[str, Any]:
    """Create the Privy wallet, then deploy the Deposit Wallet and approvals. Idempotent."""
    s = get_settings()
    existing = await get_wallet(user_id) or {}
    if existing.get("status") == "ready":
        return existing
    if not s.privy_ready:
        return await _save(user_id, {"status": "unconfigured", "error": "Privy keys are not configured; paper trading only."})
    wallet = existing
    if not existing.get("privy_wallet_id"):
        try:
            created = await asyncio.to_thread(_create_or_find_sync, user_id, s.privy_owner_quorum_id)
        except Exception as exc:  # noqa: BLE001
            return await _save(user_id, {"status": "failed", "error": f"Privy wallet: {exc}"[:400]})
        wallet = await _save(
            user_id,
            {
                "privy_wallet_id": created.get("id"),
                "signer_address": created.get("address"),
                "owner_quorum_id": s.privy_owner_quorum_id or None,
                "status": "created",
                "error": None,
            },
        )
    if not s.builder_ready:
        return await _save(
            user_id, {"status": "created", "error": "Polymarket Builder API key missing: Deposit Wallet not deployed yet."}
        )
    from app.trading.runtime import runtime

    try:
        deposit = await runtime.run(wallet, lambda client: client.setup_trading_approvals())
    except Exception as exc:  # noqa: BLE001
        logger.exception("deposit wallet setup failed for %s", user_id)
        return await _save(user_id, {"status": "created", "error": f"Deposit Wallet setup: {exc}"[:400]})
    return await _save(user_id, {"deposit_wallet": deposit, "status": "ready", "error": None})


async def _eth_call(to: str, data: str) -> str:
    url = get_settings().polygon_rpc_url
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            url, json={"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": to, "data": data}, "latest"]}
        )
    payload = resp.json()
    if "error" in payload:
        raise RuntimeError(str(payload["error"]))
    return str(payload.get("result") or "0x0")


async def pusd_balance(address: str | None) -> float | None:
    global _decimals_cache
    if not address:
        return None
    try:
        if _decimals_cache is None:
            _decimals_cache = int(await _eth_call(PUSD, _DECIMALS), 16) or 6
        data = _BALANCE_OF + address.lower().removeprefix("0x").rjust(64, "0")
        raw = int(await _eth_call(PUSD, data), 16)
        return raw / (10**_decimals_cache)
    except Exception as exc:  # noqa: BLE001
        logger.warning("pUSD balance read failed: %s", exc)
        return None
