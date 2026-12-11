"""Mongo cache of Figma design context, so a design is read once, not per plan.

Why it exists
-------------
Figma bills ``/v1/files`` and ``/v1/files/:key/nodes`` as Tier 1, and a View
or Collab seat gets a Tier 1 budget measured per *month* ("up to 20/month",
with Figma's own examples saying 6, and "may be lower" under load). Every
regeneration and every sibling ticket that links the same file used to spend
one of those reads; on 2026-12-07 the budget ran out with a Retry-After of
372304s (4.3 days) and every plan with a Figma link lost its design context.

Keying
------
One document per (file key, requested node ids). A whole-file read is keyed
``<file_key>|*``. Sibling tickets that link the same frame share an entry.

Freshness
---------
Served without any call to Figma while younger than
``settings.figma_cache_ttl_hours`` (7 days by default). Older than that, the
caller asks ``/v1/files/:key/meta`` — Tier 3, 10/min even on View/Collab
seats — for the file's ``version``; an unchanged version re-stamps the entry
and keeps serving it, so a stable design costs no Tier 1 read at all.

What is never cached
--------------------
Errors. Only a context that was actually read is written. A 429, a 404, a
timeout or a missing token must stay a *miss* — caching it as "no design"
is the bug class this repo keeps rediscovering (see
``memory/transient-failure-stated-as-fact``).

Every function degrades to "no cache" on a database failure; a cache that is
down must cost a read, never the design.
"""

from __future__ import annotations

import logging
from dataclasses import asdict
from datetime import datetime, timezone

from .db.mongo import get_db
from .models import FigmaComponent, FigmaContext, FigmaFrame

logger = logging.getLogger(__name__)

COLLECTION = "figma_design_cache"


def cache_key(file_key: str, node_ids: list[str] | None) -> str:
    nodes = ",".join(sorted(node_ids)) if node_ids else "*"
    return f"{file_key}|{nodes}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_aware(value) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def context_from_dict(data: dict) -> FigmaContext:
    return FigmaContext(
        file_name=data.get("file_name") or "Unknown",
        file_key=data.get("file_key") or "",
        last_modified=data.get("last_modified"),
        frames=[FigmaFrame(**f) for f in (data.get("frames") or [])],
        components=[FigmaComponent(**c) for c in (data.get("components") or [])],
        version=data.get("version"),
        node_ids=data.get("node_ids"),
        node_name=data.get("node_name"),
    )


async def get(file_key: str, node_ids: list[str] | None) -> tuple[FigmaContext, datetime] | None:
    """(context, fetched_at) for a cached read, or None."""
    try:
        doc = await get_db()[COLLECTION].find_one({"_id": cache_key(file_key, node_ids)})
    except Exception as exc:
        logger.warning("figma design cache read failed (%s); reading Figma instead", exc)
        return None
    if not doc or not doc.get("context"):
        return None
    try:
        context = context_from_dict(doc["context"])
    except Exception as exc:
        logger.warning("figma design cache entry %s unreadable (%s)", doc.get("_id"), exc)
        return None
    return context, (_as_aware(doc.get("fetched_at")) or datetime.fromtimestamp(0, timezone.utc))


async def put(context: FigmaContext, node_ids: list[str] | None) -> None:
    """Store a context that was actually read. Never call with a failure."""
    if context is None:
        return
    now = _now()
    try:
        await get_db()[COLLECTION].replace_one(
            {"_id": cache_key(context.file_key, node_ids)},
            {
                "_id": cache_key(context.file_key, node_ids),
                "file_key": context.file_key,
                "node_ids": list(node_ids or []),
                "version": context.version,
                "context": asdict(context),
                "fetched_at": now,
                "verified_at": now,
            },
            upsert=True,
        )
    except Exception as exc:
        logger.warning("figma design cache write failed (%s); next plan reads Figma again", exc)


async def touch(file_key: str, node_ids: list[str] | None) -> None:
    """The file's version is unchanged: restart the entry's TTL."""
    try:
        await get_db()[COLLECTION].update_one(
            {"_id": cache_key(file_key, node_ids)},
            {"$set": {"fetched_at": _now(), "verified_at": _now()}},
        )
    except Exception as exc:
        logger.warning("figma design cache touch failed (%s)", exc)
