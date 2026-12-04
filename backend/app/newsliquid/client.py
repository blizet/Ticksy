"""NewsLiquid strategy CRUD (create on onboarding, enable/disable from the Agent screen)."""
from __future__ import annotations

from typing import Any

import httpx

from app.config import get_settings
from app.newsliquid.payload import build_strategy_payload


class NewsLiquidError(Exception):
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def _headers() -> dict[str, str]:
    token = get_settings().newsliquid_app_token
    if not token:
        raise NewsLiquidError("NEWSLIQUID_APP_TOKEN is not configured.", 503)
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "Origin": "https://app.newsliquid.com",
        "Referer": "https://app.newsliquid.com/",
        "Accept-Language": "en",
        "X-Language": "en",
    }


async def _post(path: str, body: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
    url = f"{get_settings().newsliquid_api_base}{path}"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(url, headers=_headers(), json=body)
    except httpx.HTTPError as exc:
        raise NewsLiquidError(f"NewsLiquid request failed: {exc}", 502) from exc
    try:
        payload = resp.json()
    except Exception:  # noqa: BLE001
        payload = {}
    if resp.status_code >= 400 or not (isinstance(payload, dict) and payload.get("success")):
        message = str(payload.get("error") or payload.get("message") or "") if isinstance(payload, dict) else ""
        raise NewsLiquidError(message or f"NewsLiquid HTTP {resp.status_code}", resp.status_code)
    data = payload.get("data")
    if not isinstance(data, dict) or data.get("id") is None:
        raise NewsLiquidError("NewsLiquid returned no strategy id.", 502)
    return data


async def create_strategy(*, name: str, description: str, form: dict[str, Any]) -> str:
    payload = build_strategy_payload(name=name, description=description, form=form)
    data = await _post("/news-platform/v2/strategies", payload)
    return str(data["id"])


async def set_enabled(strategy_id: str, enabled: bool) -> None:
    action = "enable" if enabled else "disable"
    await _post(f"/news-platform/v2/strategies/{strategy_id}/{action}", {}, timeout=15.0)


async def delete_strategy(strategy_id: str) -> None:
    url = f"{get_settings().newsliquid_api_base}/news-platform/v2/strategies/{strategy_id}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.delete(url, headers=_headers())
    if resp.status_code >= 400 and resp.status_code != 404:
        raise NewsLiquidError(f"NewsLiquid delete HTTP {resp.status_code}", resp.status_code)
