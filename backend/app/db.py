"""Supabase PostgREST access with the service role key.

Filters are PostgREST query params: ``[("user_id", eq(uid)), ("order", "created_at.desc")]``.
"""
from __future__ import annotations

import json
import logging
from typing import Any

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

Params = list[tuple[str, str]]


class DBError(Exception):
    def __init__(self, message: str, status: int = 500) -> None:
        super().__init__(message)
        self.status = status


def eq(value: Any) -> str:
    return f"eq.{_scalar(value)}"


def neq(value: Any) -> str:
    return f"neq.{_scalar(value)}"


def gte(value: Any) -> str:
    return f"gte.{_scalar(value)}"


def lt(value: Any) -> str:
    return f"lt.{_scalar(value)}"


def in_(values: list[Any]) -> str:
    quoted = ",".join('"' + str(_scalar(v)).replace('"', '\\"') + '"' for v in values)
    return f"in.({quoted})"


def _scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


class Database:
    def __init__(self, url: str, key: str) -> None:
        headers = {"apikey": key, "Content-Type": "application/json"}
        # New-style secret keys (sb_secret_...) are not JWTs and must not be sent
        # as a bearer token; the gateway maps the apikey header to service_role.
        if key.startswith("eyJ"):
            headers["Authorization"] = f"Bearer {key}"
        self._base = f"{url}/rest/v1"
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=10.0), headers=headers)

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _request(
        self,
        method: str,
        table: str,
        *,
        params: Params | None = None,
        body: Any = None,
        prefer: str | None = None,
    ) -> Any:
        headers = {"Prefer": prefer} if prefer else None
        try:
            resp = await self._http.request(
                method,
                f"{self._base}/{table}",
                params=params or [],
                content=None if body is None else json.dumps(body, default=str),
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise DBError(f"database unreachable: {exc}", 503) from exc
        if resp.status_code >= 400:
            try:
                detail = resp.json()
                message = detail.get("message") or detail.get("hint") or str(detail)
            except Exception:  # noqa: BLE001
                message = resp.text[:300]
            raise DBError(f"{method} {table}: {message}", resp.status_code)
        if not resp.content:
            return None
        return resp.json()

    async def select(self, table: str, params: Params | None = None, *, columns: str = "*") -> list[dict]:
        rows = await self._request("GET", table, params=[("select", columns), *(params or [])])
        return rows or []

    async def one(self, table: str, params: Params | None = None, *, columns: str = "*") -> dict | None:
        rows = await self.select(table, [*(params or []), ("limit", "1")], columns=columns)
        return rows[0] if rows else None

    async def insert(
        self,
        table: str,
        rows: dict | list[dict],
        *,
        upsert: bool = False,
        on_conflict: str | None = None,
        ignore_duplicates: bool = False,
    ) -> list[dict]:
        prefer = ["return=representation"]
        if upsert:
            prefer.append("resolution=ignore-duplicates" if ignore_duplicates else "resolution=merge-duplicates")
        params: Params = [("on_conflict", on_conflict)] if on_conflict else []
        result = await self._request("POST", table, params=params, body=rows, prefer=",".join(prefer))
        return result or []

    async def update(self, table: str, values: dict, params: Params) -> list[dict]:
        if not params:
            raise DBError("refusing an unfiltered update", 400)
        result = await self._request("PATCH", table, params=params, body=values, prefer="return=representation")
        return result or []

    async def delete(self, table: str, params: Params) -> list[dict]:
        if not params:
            raise DBError("refusing an unfiltered delete", 400)
        result = await self._request("DELETE", table, params=params, prefer="return=representation")
        return result or []

    async def rpc(self, fn: str, args: dict[str, Any]) -> Any:
        """Call a Postgres function through PostgREST (``POST /rpc/<fn>``)."""
        return await self._request("POST", f"rpc/{fn}", body=args)

    async def count(self, table: str, params: Params | None = None) -> int:
        try:
            resp = await self._http.request(
                "HEAD",
                f"{self._base}/{table}",
                params=[("select", "*"), *(params or [])],
                headers={"Prefer": "count=exact"},
            )
        except httpx.HTTPError as exc:
            raise DBError(f"database unreachable: {exc}", 503) from exc
        rng = resp.headers.get("content-range", "")
        try:
            return int(rng.rsplit("/", 1)[1])
        except (IndexError, ValueError):
            return 0


_db: Database | None = None


def db() -> Database:
    global _db
    if _db is None:
        settings = get_settings()
        if not settings.db_ready:
            raise DBError("Supabase is not configured (SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY).", 503)
        _db = Database(settings.supabase_url, settings.supabase_service_role_key)
    return _db


async def aclose() -> None:
    global _db
    if _db is not None:
        await _db.aclose()
        _db = None
