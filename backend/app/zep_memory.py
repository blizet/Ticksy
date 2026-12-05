"""Zep: the agent's memory layer, written the way the main Conduence worker reads it.

One memory graph per agent, exactly like the main app:
  Zep user   sb-<user_id>-orchestrator-graph-<graph_id>   (app/graph/identity.py)
  thread     <zep user>-memory
Writes are user messages on that thread with ``metadata.source`` set. The worker
(orchestrator/loop/memory.py) pins every episode whose source is "", "teaching"
or "thesis" into every stage of every wake as taught truth, and Zep extracts the
entities and edges (STANCE, INFLUENCES, ...) from them with the project ontology.

Same Zep project as the main app (the ontology is already set there). Users are
created with ``disable_default_ontology=True`` like main.
"""
from __future__ import annotations

import logging
from typing import Any

from app.config import get_settings

logger = logging.getLogger(__name__)

TAUGHT_SOURCES = {"", "teaching", "thesis"}
MAX_MESSAGE_CHARS = 2000  # stay well under Zep's per-message limit
BATCH = 20

_client = None


class ZepUnavailable(RuntimeError):
    pass


def client():
    global _client
    s = get_settings()
    if not s.zep_ready:
        raise ZepUnavailable("ZEP_API_KEY is not set.")
    if _client is None:
        from zep_cloud.client import AsyncZep

        _client = AsyncZep(api_key=s.zep_api_key, timeout=20)
    return _client


def graph_user_id(user_id: str, graph_id: str) -> str:
    return f"sb-{user_id}-orchestrator-graph-{graph_id}"


def thread_id_for(zep_user_id: str) -> str:
    return f"{zep_user_id}-memory"


def _status(exc: Exception) -> int:
    return int(getattr(exc, "status_code", 0) or 0)


async def ensure_graph(user_id: str, graph_id: str, *, name: str = "") -> tuple[str, str]:
    """Create (or adopt) the agent's Zep user and its memory thread. Idempotent."""
    from zep_cloud.core.api_error import ApiError

    z = client()
    zep_user_id = graph_user_id(user_id, graph_id)
    first, _, last = (name or "Conduence").partition(" ")
    try:
        await z.user.add(user_id=zep_user_id, first_name=first[:60] or "Conduence", last_name=last[:60] or None,
                         disable_default_ontology=True)
    except ApiError as exc:
        if _status(exc) not in (400, 409):
            raise
        await z.user.update(zep_user_id, disable_default_ontology=True)
    thread_id = thread_id_for(zep_user_id)
    try:
        await z.thread.get(thread_id, lastn=1)
    except ApiError as exc:
        if _status(exc) != 404:
            raise
        await z.thread.create(thread_id=thread_id, user_id=zep_user_id)
    return zep_user_id, thread_id


def _chunks(text: str) -> list[str]:
    text = " ".join(str(text or "").split())
    if len(text) <= MAX_MESSAGE_CHARS:
        return [text] if text else []
    out, rest = [], text
    while rest:
        cut = rest.rfind(". ", 0, MAX_MESSAGE_CHARS)
        cut = cut + 1 if cut > MAX_MESSAGE_CHARS // 2 else MAX_MESSAGE_CHARS
        out.append(rest[:cut].strip())
        rest = rest[cut:].strip()
    return out


async def teach(thread_id: str, texts: list[str], *, source: str = "teaching", kind: str = "") -> int:
    """Write memories the worker treats as taught truth. Returns messages written."""
    if source not in TAUGHT_SOURCES - {""}:
        raise ValueError(f"source must be one of {sorted(TAUGHT_SOURCES - {''})}")
    from zep_cloud import Message

    meta: dict[str, Any] = {"source": source}
    if kind:
        meta["kind"] = kind  # ours (onboarding / trade / preference); the worker ignores it
    messages = [Message(role="user", content=part, metadata=meta) for t in texts for part in _chunks(t)]
    z = client()
    for i in range(0, len(messages), BATCH):
        await z.thread.add_messages(thread_id, messages=messages[i : i + BATCH])
    return len(messages)


async def teachings(zep_user_id: str, *, lastn: int = 200) -> list[dict[str, Any]]:
    """Recent taught episodes, oldest first (what the in-process harness pins in local mode)."""
    z = client()
    resp = await z.graph.episode.get_by_user_id(zep_user_id, lastn=lastn)
    out = []
    for ep in resp.episodes or []:
        meta = ep.metadata or {}
        source = str(meta.get("source") or "")
        if source not in TAUGHT_SOURCES:
            continue
        out.append({"content": ep.content or "", "source": source, "kind": meta.get("kind") or "", "created_at": ep.created_at})
    out.sort(key=lambda e: str(e.get("created_at") or ""))
    return out
