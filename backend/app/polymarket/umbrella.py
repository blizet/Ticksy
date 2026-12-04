"""Reverse umbrella (from Conduence Brainstorm): broad category -> its busiest sub-topics.

Sample a tag's busiest open events from Gamma, then rank the *other* tags those
events carry by summed 24h volume. Each sub-topic is itself a tag, so the same
step drills down again: Geopolitics -> Iran -> "U.S. x Iran", "Israel x Iran"...
"""
from __future__ import annotations

import re
from typing import Any

from app.polymarket import gamma

#: Onboarding categories. Sports and esports are deliberately absent.
CATEGORIES: list[dict[str, str]] = [
    {
        "slug": "geopolitics",
        "label": "Geopolitics",
        "blurb": "Wars, ceasefires, summits and sanctions",
        "template": "geopolitics-conflict-diplomacy",
    },
    {
        "slug": "politics",
        "label": "Politics",
        "blurb": "Elections, Congress, courts and the White House",
        "template": "us-politics-elections",
    },
    {
        "slug": "economy",
        "label": "Economy",
        "blurb": "The Fed, inflation, tariffs and recession odds",
        "template": "trade-sanctions-tech-policy",
    },
    {
        "slug": "crypto",
        "label": "Crypto",
        "blurb": "ETFs, regulation and token milestones",
        "template": "trade-sanctions-tech-policy",
    },
    {
        "slug": "tech",
        "label": "Tech & AI",
        "blurb": "AI labs, chips, antitrust and launches",
        "template": "trade-sanctions-tech-policy",
    },
    {
        "slug": "finance",
        "label": "Finance",
        "blurb": "Rates, stocks, earnings and IPOs",
        "template": "trade-sanctions-tech-policy",
    },
]
CATEGORY_BY_SLUG = {c["slug"]: c for c in CATEGORIES}

SUBTOPIC_CHIPS = 6
TRENDING_EVENTS = 4
SAMPLE_LIMIT = 100

#: Broad sections: never a sub-topic of anything.
BROAD_TAGS = frozenset(
    {
        "politics", "geopolitics", "crypto", "sports", "tech", "culture", "finance", "economy",
        "world", "business", "science", "pop culture", "pop-culture", "us-current-affairs",
        "u.s. politics", "us politics", "global elections", "world elections",
    }
)
#: Tags that group markets for Polymarket's own pages, not by subject (Conduence list).
GENERIC_TAGS = frozenset(
    {
        "all", "recurring", "featured", "hide from new", "new", "trending", "breaking",
        "earn 4%", "rewards", "daily", "weekly", "monthly", "yearly", "games", "mentions",
        "up or down", "multi strikes", "pre-market", "hit price", "neg risk", "parlays",
        "main election", "token launches", "pre-market tokens", "today", "this week",
    }
)
#: Out of scope for this product.
EXCLUDED_TAGS = frozenset(
    {
        "sports", "esports", "e-sports", "nba", "nfl", "nhl", "mlb", "soccer", "football",
        "basketball", "baseball", "hockey", "tennis", "golf", "ufc", "mma", "boxing", "f1",
        "formula 1", "cricket", "ncaa", "cfb", "cbb", "epl", "premier league", "champions league",
        "la liga", "serie a", "bundesliga", "world cup", "fifa world cup", "olympics", "chess",
        "league of legends", "counter strike", "counter-strike", "cs2", "dota", "dota 2",
        "valorant", "overwatch", "call of duty", "rocket league",
    }
)


def _tags(event: dict[str, Any]) -> list[tuple[str, str]]:
    out = []
    for tag in event.get("tags") or []:
        if not isinstance(tag, dict):
            continue
        label = str(tag.get("label") or "").strip()
        slug = str(tag.get("slug") or "").strip().lower()
        if label and slug:
            out.append((label, slug))
    return out


def is_excluded_event(event: dict[str, Any]) -> bool:
    return any(label.lower() in EXCLUDED_TAGS or slug in EXCLUDED_TAGS for label, slug in _tags(event))


def _volume(event: dict[str, Any]) -> float:
    try:
        return float(event.get("volume24hr") or 0)
    except (TypeError, ValueError):
        return 0.0


def _generic(label_key: str, slug: str) -> bool:
    """Page-grouping tags, including the rotating "Earn N%" promo tag."""
    if label_key in GENERIC_TAGS or slug in GENERIC_TAGS:
        return True
    return label_key.startswith("earn ") or slug.startswith("earn-")


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def rank_subtopics(
    events: list[dict[str, Any]],
    *,
    parent: str,
    exclude: set[str] | frozenset[str] = frozenset(),
    limit: int = SUBTOPIC_CHIPS,
) -> list[dict[str, Any]]:
    """The parent tag's most traded sub-topics, by summed 24h volume of their events."""
    skip = BROAD_TAGS | GENERIC_TAGS | EXCLUDED_TAGS | {parent.lower()} | {e.lower() for e in exclude}
    volumes: dict[str, float] = {}
    counts: dict[str, int] = {}
    labels: dict[str, str] = {}
    slugs: dict[str, str] = {}
    examples: dict[str, list[tuple[float, str]]] = {}
    for event in events:
        if is_excluded_event(event):
            continue
        volume = _volume(event)
        seen: set[str] = set()
        for label, slug in _tags(event):
            key = label.lower()
            if key in skip or slug in skip or key in seen or _generic(key, slug):
                continue
            seen.add(key)
            counts[key] = counts.get(key, 0) + 1
            volumes[key] = volumes.get(key, 0.0) + volume
            labels.setdefault(key, label)
            slugs.setdefault(key, slug)
            examples.setdefault(key, []).append((volume, str(event.get("title") or "")))
    ranked = sorted(
        (key for key, count in counts.items() if count >= 2),
        key=lambda key: (-volumes[key], -counts[key], key),
    )
    # "U.S. x Iran" sits inside "Iran": picking Iran already covers it, so its
    # slot goes to another topic (drilling into Iran surfaces it).
    chosen: list[str] = []
    for key in ranked:
        words = _words(key)
        if any(_words(kept) <= words for kept in chosen):
            continue
        chosen.append(key)
        if len(chosen) >= limit:
            break
    return [
        {
            "label": labels[key],
            "slug": slugs[key],
            "event_count": counts[key],
            "volume_24h": round(volumes[key], 2),
            "examples": [title for _, title in sorted(examples[key], key=lambda x: -x[0])[:2] if title],
        }
        for key in chosen
    ]


def trending_events(events: list[dict[str, Any]], *, limit: int = TRENDING_EVENTS) -> list[dict[str, Any]]:
    out = []
    for event in sorted(events, key=_volume, reverse=True):
        if is_excluded_event(event) or not event.get("title"):
            continue
        out.append(
            {
                "title": str(event["title"]),
                "slug": event.get("slug"),
                "volume_24h": round(_volume(event), 2),
                "image": event.get("image") or event.get("icon"),
                "tags": [
                    label
                    for label, slug in _tags(event)
                    if slug not in BROAD_TAGS and not _generic(label.lower(), slug)
                ][:4],
            }
        )
        if len(out) >= limit:
            break
    return out


async def topics(tag_slug: str, *, exclude: list[str] | None = None) -> dict[str, Any]:
    """Chips and trending events under one tag (cached by the Gamma layer)."""
    tag_slug = tag_slug.strip().lower()
    events = await gamma.list_events(tag_slug=tag_slug, limit=SAMPLE_LIMIT)
    exclude_set = {e.strip().lower() for e in exclude or [] if e.strip()}
    label = CATEGORY_BY_SLUG.get(tag_slug, {}).get("label")
    if not label:
        for event in events:
            for tag_label, slug in _tags(event):
                if slug == tag_slug:
                    label = tag_label
                    break
            if label:
                break
    return {
        "tag": tag_slug,
        "label": label or tag_slug.replace("-", " ").title(),
        "chips": rank_subtopics(events, parent=tag_slug, exclude=exclude_set),
        "events": trending_events(events),
        "sampled": len(events),
    }
