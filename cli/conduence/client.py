"""Async client for the Conduence API (the same endpoints the web app used)."""
from __future__ import annotations

from typing import Any

import httpx

from . import config


class ApiError(Exception):
    def __init__(self, message: str, status: int = 0, code: str | None = None, field: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.field = field


class Client:
    def __init__(self, base: str | None = None, token: str | None = None) -> None:
        self.base = (base or config.api_url()).rstrip("/")
        self.token = token if token is not None else config.load().get("token")
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=5.0))

    async def aclose(self) -> None:
        await self._http.aclose()

    async def call(self, method: str, path: str, body: Any = None, params: dict[str, Any] | None = None) -> Any:
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        try:
            res = await self._http.request(method, f"{self.base}{path}", json=body, params=params, headers=headers)
        except httpx.HTTPError as exc:
            raise ApiError(f"Cannot reach the Conduence API at {self.base} ({exc.__class__.__name__}).") from exc
        try:
            data = res.json()
        except ValueError:
            data = None
        if res.status_code >= 400:
            detail = data.get("detail") if isinstance(data, dict) else None
            if isinstance(detail, list):
                detail = "; ".join(str(d.get("msg")) for d in detail if isinstance(d, dict))
            raise ApiError(
                str(detail or f"Request failed ({res.status_code})"),
                res.status_code,
                data.get("code") if isinstance(data, dict) else None,
                data.get("field") if isinstance(data, dict) else None,
            )
        return data

    # -- account ----------------------------------------------------------
    async def health(self) -> Any:
        return await self.call("GET", "/api/health")

    async def server_config(self) -> Any:
        return await self.call("GET", "/api/config")

    async def register(self, display_name: str | None) -> Any:
        return await self.call("POST", "/api/cli/register", {"display_name": display_name})

    async def me(self) -> Any:
        return await self.call("GET", "/api/me")

    # -- onboarding -------------------------------------------------------
    async def categories(self) -> list[dict[str, Any]]:
        return (await self.call("GET", "/api/onboarding/categories"))["categories"]

    async def topics(self, tag: str, exclude: list[str] | None = None) -> Any:
        return await self.call("GET", "/api/onboarding/topics", params={"tag": tag, "exclude": ",".join(exclude or [])})

    async def complete_onboarding(self, categories: list[str], topics: list[dict[str, Any]], stake: float, max_stake: float) -> Any:
        body = {"categories": categories, "topics": topics, "risk": {"stake_usd": stake, "max_stake_usd": max_stake}}
        return await self.call("POST", "/api/onboarding/complete", body)

    async def onboarding_status(self) -> Any:
        return await self.call("GET", "/api/onboarding/status")

    # -- stack ------------------------------------------------------------
    async def feed(self, mode: str, focus_event_id: str | None = None) -> Any:
        params = {"mode": mode}
        if focus_event_id:
            params["focus_event_id"] = focus_event_id
        return await self.call("GET", "/api/feed", params=params)

    async def history(self, card_id: str) -> list[float]:
        return (await self.call("GET", f"/api/cards/{card_id}/history"))["prices"]

    async def pass_card(self, card_id: str, mode: str) -> Any:
        return await self.call("POST", f"/api/cards/{card_id}/swipe", {"direction": "left", "mode": mode})

    async def undo_pass(self, card_id: str) -> Any:
        return await self.call("DELETE", f"/api/cards/{card_id}/swipe")

    async def save(self, card_id: str, saved: bool) -> Any:
        return await self.call("POST", f"/api/cards/{card_id}/save", {"saved": saved})

    async def reasoning(self, card_id: str) -> Any:
        return await self.call("GET", f"/api/cards/{card_id}/reasoning", params={"verify": 1})

    # -- trading ----------------------------------------------------------
    async def quote(self, card_id: str, mode: str, custom: dict[str, Any]) -> Any:
        return await self.call("POST", f"/api/cards/{card_id}/quote", {"mode": mode, **custom})

    async def confirm(self, quote_id: str) -> Any:
        return (await self.call("POST", f"/api/quotes/{quote_id}/confirm"))["position"]

    async def cancel_quote(self, quote_id: str) -> Any:
        return await self.call("POST", f"/api/quotes/{quote_id}/cancel")

    async def positions(self, status: str = "open") -> Any:
        return await self.call("GET", "/api/positions", params={"status": status})

    async def close_position(self, position_id: str) -> Any:
        return (await self.call("POST", f"/api/positions/{position_id}/close"))["position"]

    async def wallet(self) -> Any:
        return await self.call("GET", "/api/wallet")

    async def setup_wallet(self) -> Any:
        return await self.call("POST", "/api/wallet/setup")

    # -- agent ------------------------------------------------------------
    async def agent(self) -> Any:
        return await self.call("GET", "/api/agent")

    async def patch_agent(self, **values: Any) -> Any:
        return await self.call("PATCH", "/api/agent", values)

    async def simulate(self, headline: str | None) -> Any:
        return await self.call("POST", "/api/agent/simulate", {"headline": headline} if headline else {})

    async def notifications(self) -> Any:
        return await self.call("GET", "/api/notifications")

    # -- people (Remix) -----------------------------------------------------
    async def people(self, q: str = "") -> list[dict[str, Any]]:
        return (await self.call("GET", "/api/people", params={"q": q}))["people"]

    async def follow(self, user_id: str, on: bool = True) -> Any:
        return await self.call("POST" if on else "DELETE", f"/api/follow/{user_id}")
