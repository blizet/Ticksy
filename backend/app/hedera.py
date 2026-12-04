"""Agent reasoning on Hedera Consensus Service (HCS).

Each card's full reasoning JSON is canonicalized, zlib-compressed, base64'd and
split into self-describing envelopes (each well under the 1024-byte HCS message
limit). The card stores the topic id and sequence numbers; the reasoning sheet
re-fetches them from the public mirror node and checks the SHA-256 against the
Supabase copy.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import zlib
from typing import Any

from app import http
from app.config import get_settings

logger = logging.getLogger(__name__)

CHUNK_CHARS = 700
MAX_CHUNKS = 20
APP_TAG = "conduence"

MIRROR = {
    "testnet": "https://testnet.mirrornode.hedera.com",
    "mainnet": "https://mainnet.mirrornode.hedera.com",
    "previewnet": "https://previewnet.mirrornode.hedera.com",
}


class HederaError(Exception):
    pass


def canonical_bytes(doc: dict[str, Any]) -> bytes:
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode("utf-8")


def reasoning_sha256(doc: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_bytes(doc)).hexdigest()


def envelope_chunks(card_id: str, doc: dict[str, Any]) -> tuple[str, list[str]]:
    raw = canonical_bytes(doc)
    digest = hashlib.sha256(raw).hexdigest()
    packed = base64.b64encode(zlib.compress(raw, 9)).decode("ascii")
    parts = [packed[i : i + CHUNK_CHARS] for i in range(0, len(packed), CHUNK_CHARS)] or [""]
    if len(parts) > MAX_CHUNKS:
        raise HederaError(f"reasoning needs {len(parts)} messages; the cap is {MAX_CHUNKS}")
    messages = [
        json.dumps(
            {"app": APP_TAG, "v": 1, "card": card_id, "sha256": digest, "part": i + 1, "of": len(parts), "z": part},
            separators=(",", ":"),
        )
        for i, part in enumerate(parts)
    ]
    return digest, messages


def reassemble(envelopes: list[dict[str, Any]]) -> tuple[dict[str, Any], str]:
    """Rebuild the reasoning document; raises if parts are missing or the hash differs."""
    if not envelopes:
        raise HederaError("no messages")
    ordered = sorted(envelopes, key=lambda e: int(e.get("part") or 0))
    total = int(ordered[0].get("of") or 0)
    digest = str(ordered[0].get("sha256") or "")
    if [int(e.get("part") or 0) for e in ordered] != list(range(1, total + 1)):
        raise HederaError("missing or duplicate parts")
    raw = zlib.decompress(base64.b64decode("".join(str(e.get("z") or "") for e in ordered)))
    if hashlib.sha256(raw).hexdigest() != digest:
        raise HederaError("sha256 mismatch")
    return json.loads(raw.decode("utf-8")), digest


def _private_key():
    from hiero_sdk_python import PrivateKey

    s = get_settings()
    raw = s.hedera_private_key
    kind = s.hedera_key_type
    if kind == "ecdsa":
        return PrivateKey.from_string_ecdsa(raw.removeprefix("0x"))
    if kind == "ed25519":
        return PrivateKey.from_string_ed25519(raw.removeprefix("0x"))
    if kind == "der" or raw.startswith("30"):
        return PrivateKey.from_string_der(raw)
    return PrivateKey.from_string(raw)


_client = None


def _hedera_client():
    global _client
    if _client is None:
        from hiero_sdk_python import AccountId, Client, Network

        s = get_settings()
        client = Client(Network(network=s.hedera_network))
        client.set_operator(AccountId.from_string(s.hedera_account_id), _private_key())
        _client = client
    return _client


def _submit_sync(messages: list[str]) -> list[int]:
    from hiero_sdk_python import TopicId, TopicMessageSubmitTransaction

    client = _hedera_client()
    topic = TopicId.from_string(get_settings().hedera_topic_id)
    sequence_numbers: list[int] = []
    for message in messages:
        receipt = (
            TopicMessageSubmitTransaction(topic_id=topic, message=message)
            .freeze_with(client)
            .execute(client, validate_status=True)
        )
        sequence_numbers.append(int(receipt.topic_sequence_number))
    return sequence_numbers


def create_topic_sync(memo: str) -> str:
    from hiero_sdk_python import TopicCreateTransaction

    client = _hedera_client()
    receipt = (
        TopicCreateTransaction(memo=memo[:100])
        .freeze_with(client)
        .execute(client, validate_status=True)
    )
    return str(receipt.topic_id)


def topic_url(topic_id: str, sequence: int | None = None) -> str:
    network = get_settings().hedera_network
    base = f"https://hashscan.io/{network}/topic/{topic_id}"
    return f"{base}/message/{sequence}" if sequence else base


def mirror_url(topic_id: str, sequence: int) -> str:
    network = get_settings().hedera_network
    return f"{MIRROR.get(network, MIRROR['testnet'])}/api/v1/topics/{topic_id}/messages/{sequence}"


async def fetch_envelopes(topic_id: str, sequence_numbers: list[int]) -> list[dict[str, Any]]:
    async def one(seq: int) -> dict[str, Any]:
        data = await http.get_json(mirror_url(topic_id, seq), timeout=15.0)
        decoded = base64.b64decode(str(data.get("message") or "")).decode("utf-8")
        envelope = json.loads(decoded)
        envelope["_consensus_timestamp"] = data.get("consensus_timestamp")
        return envelope

    return list(await asyncio.gather(*(one(s) for s in sequence_numbers)))


async def verify(topic_id: str, sequence_numbers: list[int], expected_sha256: str | None) -> dict[str, Any]:
    try:
        envelopes = await fetch_envelopes(topic_id, sequence_numbers)
        doc, digest = reassemble(envelopes)
    except Exception as exc:  # noqa: BLE001
        return {"verified": False, "error": str(exc)[:200]}
    return {
        "verified": bool(expected_sha256) and digest == expected_sha256,
        "sha256": digest,
        "consensus_timestamp": envelopes[0].get("_consensus_timestamp") if envelopes else None,
        "document": doc,
    }


class Publisher:
    """Serial background publisher: one HCS writer avoids transaction-id clashes."""

    def __init__(self) -> None:
        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="hcs-publisher")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
            self._task = None

    def enqueue(self, card_id: str) -> None:
        self._queue.put_nowait(card_id)

    async def _run(self) -> None:
        while True:
            card_id = await self._queue.get()
            try:
                await publish_card(card_id)
            except Exception:  # noqa: BLE001
                logger.exception("hcs publish failed for card %s", card_id)


async def publish_card(card_id: str) -> None:
    from app.db import db, eq

    settings = get_settings()
    card = await db().one("cards", [("id", eq(card_id))], columns="id,reasoning,hcs_status")
    if not card or card.get("hcs_status") == "published":
        return
    if not settings.hedera_ready:
        await db().update("cards", {"hcs_status": "unconfigured"}, [("id", eq(card_id))])
        return
    doc = card.get("reasoning") or {}
    try:
        digest, messages = envelope_chunks(card_id, doc)
        sequence_numbers = await asyncio.to_thread(_submit_sync, messages)
    except Exception as exc:  # noqa: BLE001
        await db().update("cards", {"hcs_status": "failed", "hcs_error": str(exc)[:300]}, [("id", eq(card_id))])
        raise
    await db().update(
        "cards",
        {
            "hcs_status": "published",
            "hcs_topic_id": settings.hedera_topic_id,
            "hcs_sequence_numbers": sequence_numbers,
            "reasoning_sha256": digest,
            "hcs_error": None,
        },
        [("id", eq(card_id))],
    )


publisher = Publisher()
