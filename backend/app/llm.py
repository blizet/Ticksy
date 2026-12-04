"""gpt-6-sol on Azure AI Foundry (OpenAI-compatible v1 endpoint), JSON-schema outputs only.

No function tools: the agent's tools (market search, news research, smart
money) run deterministically in Python and their results go into the prompt.
That keeps each step one structured call that works with high reasoning effort.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any


from app.config import get_settings

logger = logging.getLogger(__name__)

_client = None


class LLMError(Exception):
    pass


def _get_client():
    global _client
    if _client is None:
        from openai import AsyncOpenAI

        s = get_settings()
        if not s.llm_ready:
            raise LLMError("LLM is not configured (AZURE_AI_FOUNDRY_ENDPOINT / AZURE_AI_FOUNDRY_API_KEY).")
        _client = AsyncOpenAI(
            base_url=s.azure_endpoint,
            api_key=s.azure_api_key,
            # A plain number: openai>=3 ships its own HTTP client and rejects httpx.Timeout objects.
            timeout=float(s.llm_timeout_s),
            max_retries=1,
        )
    return _client


# -- schema helpers ----------------------------------------------------------
# Strict structured outputs need every property required and no extras.

def obj(properties: dict[str, Any], description: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }
    if description:
        out["description"] = description
    return out


def arr(items: dict[str, Any], description: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {"type": "array", "items": items}
    if description:
        out["description"] = description
    return out


def string(description: str = "", enum: list[str] | None = None) -> dict[str, Any]:
    out: dict[str, Any] = {"type": "string"}
    if description:
        out["description"] = description
    if enum:
        out["enum"] = enum
    return out


def number(description: str = "") -> dict[str, Any]:
    return {"type": "number", **({"description": description} if description else {})}


def integer(description: str = "") -> dict[str, Any]:
    return {"type": "integer", **({"description": description} if description else {})}


def boolean(description: str = "") -> dict[str, Any]:
    return {"type": "boolean", **({"description": description} if description else {})}


async def complete_json(
    *,
    system: str,
    user: str,
    schema: dict[str, Any],
    name: str,
    max_completion_tokens: int | None = None,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """One structured completion. Returns the parsed object or raises ``LLMError``."""
    s = get_settings()
    client = _get_client()
    messages = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    kwargs: dict[str, Any] = {
        "model": s.llm_model,
        "messages": messages,
        "max_completion_tokens": max_completion_tokens or s.llm_max_completion_tokens,
        "reasoning_effort": reasoning_effort or s.llm_reasoning_effort,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": name, "strict": True, "schema": schema},
        },
    }
    started = time.monotonic()
    try:
        resp = await client.chat.completions.create(**kwargs)
    except Exception as exc:  # noqa: BLE001
        status = getattr(exc, "status_code", None)
        if status == 400 and "response_format" in str(exc):
            # Deployment without strict schema support: fall back to JSON mode.
            kwargs["response_format"] = {"type": "json_object"}
            kwargs["messages"] = [
                {"role": "system", "content": system + "\n\nReply with one JSON object matching this JSON Schema:\n" + json.dumps(schema)},
                {"role": "user", "content": user},
            ]
            try:
                resp = await client.chat.completions.create(**kwargs)
            except Exception as exc2:  # noqa: BLE001
                raise LLMError(f"LLM call failed: {exc2}") from exc2
        else:
            raise LLMError(f"LLM call failed: {exc}") from exc
    choice = resp.choices[0] if resp.choices else None
    text = (choice.message.content if choice and choice.message else "") or ""
    refusal = getattr(choice.message, "refusal", None) if choice and choice.message else None
    if refusal:
        raise LLMError(f"LLM refused: {refusal}")
    if not text.strip():
        reason = choice.finish_reason if choice else "no choice"
        raise LLMError(f"LLM returned no content (finish_reason={reason}); raise LLM_MAX_COMPLETION_TOKENS.")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LLMError(f"LLM returned invalid JSON: {text[:200]}") from exc
    logger.info("llm %s ok in %.1fs", name, time.monotonic() - started)
    if not isinstance(parsed, dict):
        raise LLMError("LLM returned a non-object")
    return parsed
