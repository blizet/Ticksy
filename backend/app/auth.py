"""Supabase access-token verification (ported from Conduence, trimmed).

The browser signs in with Supabase and sends the access token as a Bearer
header. HS256 tokens verify against the legacy JWT secret; RS256/ES256 tokens
against the project's JWKS.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Any

from fastapi import HTTPException, Request

from app.config import get_settings

_JWT_LEEWAY_S = 30
_jwks_client = None


class AuthError(Exception):
    pass


@dataclass(frozen=True)
class AuthedUser:
    user_id: str
    email: str | None = None
    display_name: str | None = None
    claims: dict[str, Any] = field(default_factory=dict, repr=False)


def auth_enabled() -> bool:
    """Accounts need the database; CLI device tokens are signed by this server."""
    return get_settings().db_ready


CLI_AUDIENCE = "conduence-cli"


def _cli_secret() -> str:
    """CLI_TOKEN_SECRET, or a stable secret derived from the service-role key."""
    import hashlib

    s = get_settings()
    explicit = os.getenv("CLI_TOKEN_SECRET", "").strip()
    if explicit:
        return explicit
    return hashlib.sha256(f"conduence-cli:{s.supabase_service_role_key}".encode()).hexdigest()


def issue_cli_token(user_id: str, display_name: str | None = None) -> str:
    import jwt

    claims = {"sub": user_id, "aud": CLI_AUDIENCE, "name": display_name or "", "iat": int(time.time())}
    return jwt.encode(claims, _cli_secret(), algorithm="HS256")


def public_auth_config() -> dict[str, Any]:
    s = get_settings()
    return {
        "enabled": auth_enabled(),
        "supabase_url": s.supabase_url or None,
        "supabase_anon_key": s.supabase_anon_key or None,
    }


def _jwks():
    global _jwks_client
    if _jwks_client is None:
        import jwt

        url = get_settings().supabase_url
        if not url:
            raise AuthError("SUPABASE_URL is not configured.")
        _jwks_client = jwt.PyJWKClient(f"{url}/auth/v1/.well-known/jwks.json", cache_keys=True, lifespan=3600)
    return _jwks_client


def _decode(token: str) -> dict[str, Any]:
    import jwt

    alg = str(jwt.get_unverified_header(token).get("alg") or "")
    if alg == "HS256" and jwt.decode(token, options={"verify_signature": False}).get("aud") == CLI_AUDIENCE:
        return jwt.decode(token, _cli_secret(), algorithms=["HS256"], audience=CLI_AUDIENCE)
    if alg == "HS256":
        secret = get_settings().supabase_jwt_secret
        if not secret:
            raise AuthError("Token is HS256 but SUPABASE_JWT_SECRET is not set.")
        return jwt.decode(token, secret, algorithms=["HS256"], audience="authenticated", leeway=_JWT_LEEWAY_S)
    key = _jwks().get_signing_key_from_jwt(token)
    return jwt.decode(token, key.key, algorithms=["RS256", "ES256"], audience="authenticated", leeway=_JWT_LEEWAY_S)


def verify_token(token: str) -> AuthedUser:
    token = (token or "").strip()
    if not token:
        raise AuthError("Missing access token.")
    try:
        claims = _decode(token)
    except AuthError:
        raise
    except Exception as exc:  # noqa: BLE001 - PyJWT raises many subclasses
        raise AuthError(f"Invalid access token: {exc}") from exc
    sub = str(claims.get("sub") or "").strip()
    if not sub:
        raise AuthError("Token has no subject.")
    meta = claims.get("user_metadata") or {}
    name = str(
        claims.get("name")
        or meta.get("full_name")
        or meta.get("name")
        or " ".join(p for p in [meta.get("first_name"), meta.get("last_name")] if p)
        or ""
    ).strip()
    return AuthedUser(
        user_id=sub,
        email=str(claims.get("email") or "").strip() or None,
        display_name=name or None,
        claims=claims,
    )


async def current_user(request: Request) -> AuthedUser:
    if not auth_enabled():
        raise HTTPException(503, "Authentication is not configured on the server.")
    header = request.headers.get("Authorization") or ""
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    try:
        return verify_token(token)
    except AuthError as exc:
        raise HTTPException(401, str(exc)) from exc
