"""Privy REST transport for server wallets (ported from Conduence).

Keys are generated in Privy's TEE and never leave it. We sign requests with the
app's P-256 authorization key over an RFC 8785-equivalent canonical payload; the
official client cannot (no authorization signature, non-JCS canonicalizer).
Numerics in a signed body must be strings: ``canonicalize`` refuses floats and
oversized ints instead of risking an unattributable 401.
"""
from __future__ import annotations

import base64
import json
import uuid
from typing import Any

import httpx

PRIVY_API_BASE = "https://api.privy.io"
_AUTH_KEY_PREFIX = "wallet-auth:"
_MAX_EXACT_INT = 2**53 - 1
_SIGNED_HEADER_KEYS = ("privy-app-id", "privy-idempotency-key", "privy-request-expiry")


class PrivyError(Exception):
    pass


def _reject_uncanonical(value: Any, path: str) -> None:
    if isinstance(value, bool) or value is None or isinstance(value, str):
        return
    if isinstance(value, int):
        if abs(value) > _MAX_EXACT_INT:
            raise PrivyError(f"{path}: integer exceeds 2^53-1; pass it as a string")
        return
    if isinstance(value, float):
        raise PrivyError(f"{path}: floats are not canonicalization-safe; pass a string")
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise PrivyError(f"{path}: object keys must be strings")
            _reject_uncanonical(item, f"{path}.{key}")
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _reject_uncanonical(item, f"{path}[{index}]")
        return
    raise PrivyError(f"{path}: {type(value).__name__} is not JSON-serializable")


def canonicalize(payload: Any) -> str:
    _reject_uncanonical(payload, "payload")
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def signed_headers(*, app_id: str, idempotency_key: str | None = None) -> dict[str, str]:
    out = {"privy-app-id": app_id}
    if idempotency_key:
        out["privy-idempotency-key"] = idempotency_key
    return out


def build_authorization_payload(*, method: str, url: str, body: Any, headers: dict[str, str]) -> dict[str, Any]:
    unknown = sorted(set(headers) - set(_SIGNED_HEADER_KEYS))
    if unknown:
        raise PrivyError(f"headers {unknown} may not appear in the authorization payload")
    return {"version": 1, "method": method.upper(), "url": url.rstrip("/"), "body": body, "headers": headers}


def load_authorization_key(raw: str) -> Any:
    from cryptography.hazmat.primitives import serialization

    text = str(raw or "").strip()
    if not text:
        raise PrivyError("PRIVY_AUTHORIZATION_KEY is not set")
    if text.startswith(_AUTH_KEY_PREFIX):
        text = text[len(_AUTH_KEY_PREFIX) :]
    if "-----BEGIN" in text:
        pem = text.encode()
    else:
        pem = (
            "-----BEGIN PRIVATE KEY-----\n"
            + "\n".join(text[i : i + 64] for i in range(0, len(text), 64))
            + "\n-----END PRIVATE KEY-----\n"
        ).encode()
    try:
        return serialization.load_pem_private_key(pem, password=None)
    except Exception as exc:  # noqa: BLE001
        raise PrivyError("PRIVY_AUTHORIZATION_KEY could not be parsed") from exc


def public_key_b64(raw_authorization_key: str) -> str:
    """SPKI DER, base64: the form Privy expects for key quorums and key owners."""
    from cryptography.hazmat.primitives import serialization

    key = load_authorization_key(raw_authorization_key)
    der = key.public_key().public_bytes(
        encoding=serialization.Encoding.DER, format=serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return base64.b64encode(der).decode("ascii")


def sign_authorization(payload: dict[str, Any], private_key: Any) -> str:
    """ECDSA P-256 over SHA-256, DER-encoded, base64."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec

    der = private_key.sign(canonicalize(payload).encode("utf-8"), ec.ECDSA(hashes.SHA256()))
    return base64.b64encode(der).decode("ascii")


def new_idempotency_key() -> str:
    # Fresh per attempt: Privy caches 5xx against a key for 24h.
    return str(uuid.uuid4())


class PrivyClient:
    """Synchronous on purpose: the Polymarket SDK calls the signer synchronously."""

    def __init__(self, *, app_id: str, app_secret: str, authorization_key: str, timeout_s: float = 15.0) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
        self._auth_key_raw = authorization_key
        self._auth_key: Any | None = None
        self._http = httpx.Client(timeout=timeout_s)

    def close(self) -> None:
        self._http.close()

    def _key(self) -> Any:
        if self._auth_key is None:
            self._auth_key = load_authorization_key(self._auth_key_raw)
        return self._auth_key

    def _basic(self) -> str:
        return base64.b64encode(f"{self._app_id}:{self._app_secret}".encode()).decode("ascii")

    def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        url = f"{PRIVY_API_BASE}{path}"
        idem = new_idempotency_key()
        payload_headers = signed_headers(app_id=self._app_id, idempotency_key=idem)
        payload = build_authorization_payload(method="POST", url=url, body=body, headers=payload_headers)
        wire = {
            "Authorization": f"Basic {self._basic()}",
            "Content-Type": "application/json",
            "privy-authorization-signature": sign_authorization(payload, self._key()),
            **payload_headers,
        }
        try:
            resp = self._http.post(url, content=canonicalize(body).encode("utf-8"), headers=wire)
        except httpx.HTTPError as exc:
            raise PrivyError(f"Privy request to {path} failed: {exc}") from exc
        return self._parse(resp, path)

    @staticmethod
    def _parse(resp: httpx.Response, path: str) -> dict[str, Any]:
        try:
            parsed = resp.json()
        except Exception:  # noqa: BLE001
            parsed = None
        if resp.status_code >= 400:
            detail = str(parsed.get("error") or parsed.get("message") or parsed) if isinstance(parsed, dict) else ""
            raise PrivyError(f"Privy {resp.status_code} on {path}: {detail or '<no body>'}")
        if not isinstance(parsed, dict):
            raise PrivyError(f"Privy returned a non-object body for {path}")
        return parsed

    def secp256k1_sign(self, wallet_id: str, digest: bytes) -> str:
        if len(digest) != 32:
            raise PrivyError(f"expected a 32-byte digest, got {len(digest)}")
        parsed = self._post(
            f"/v1/wallets/{wallet_id}/rpc",
            {"method": "secp256k1_sign", "params": {"hash": "0x" + digest.hex()}},
        )
        data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
        signature = str(data.get("signature") or "")
        if not signature:
            raise PrivyError("Privy returned no signature")
        return signature

    def create_key_quorum(self, *, public_keys: list[str], display_name: str = "") -> dict[str, Any]:
        body: dict[str, Any] = {"authorization_threshold": 1, "public_keys": list(public_keys)}
        if display_name:
            body["display_name"] = display_name
        return self._post("/v1/key_quorums", body)

    def create_wallet(self, *, external_id: str, owner_quorum_id: str = "") -> dict[str, Any]:
        """An Ethereum wallet owned by our key quorum (or directly by our authorization key)."""
        body: dict[str, Any] = {"chain_type": "ethereum", "external_id": external_id}
        if owner_quorum_id:
            body["owner_id"] = owner_quorum_id
        else:
            body["owner"] = {"public_key": public_key_b64(self._auth_key_raw)}
        return self._post("/v1/wallets", body)

    def get(self, path: str) -> dict[str, Any]:
        try:
            resp = self._http.get(
                f"{PRIVY_API_BASE}{path}",
                headers={"Authorization": f"Basic {self._basic()}", "privy-app-id": self._app_id},
            )
        except httpx.HTTPError as exc:
            raise PrivyError(f"Privy request to {path} failed: {exc}") from exc
        return self._parse(resp, path)
