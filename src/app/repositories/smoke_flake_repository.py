"""Smoke-flake signatures and sightings (n35), in Mongo.

* ``smoke_flake_signatures``: one document per signature (``_id`` is the
  12-hex signature): what it is (suite, test, device, reason, title, a sample
  of the raw text), when it was first and last seen, and a person's call on it
  (``known`` True/False/None, ``ticket``, ``note``).
* ``smoke_flake_events``: one document per sighting (``_id`` =
  ``<signature>|<source ref>``), so feeding the same Slack message twice
  counts it once.

Plain documents, like ``escaped_bug_repository``: the service owns the shapes.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pymongo import ASCENDING, DESCENDING
from pymongo.errors import DuplicateKeyError

SIGNATURES = "smoke_flake_signatures"
EVENTS = "smoke_flake_events"


async def ensure_indexes(db) -> None:
    await db[EVENTS].create_index([("signature", ASCENDING), ("at", DESCENDING)])
    await db[EVENTS].create_index([("at", DESCENDING)])


async def get_signature(db, sig: str) -> dict | None:
    return await db[SIGNATURES].find_one({"_id": sig})


async def find_signature(db, prefix: str) -> dict | None:
    """By full signature, or by a unique prefix of at least 4 characters."""
    doc = await get_signature(db, prefix)
    if doc or len(prefix) < 4:
        return doc
    found = await db[SIGNATURES].find({"_id": {"$regex": f"^{prefix}"}}).to_list(length=2)
    return found[0] if len(found) == 1 else None


async def add_event(db, event: dict) -> bool:
    """True when the sighting is new; False when it was already stored."""
    try:
        await ensure_indexes(db)
    except Exception:  # an index is an optimisation; never block a write on it
        pass
    try:
        await db[EVENTS].insert_one(event)
        return True
    except DuplicateKeyError:
        return False


async def upsert_signature(db, sig: str, fields: dict[str, Any], *, at: datetime) -> dict:
    await db[SIGNATURES].update_one(
        {"_id": sig},
        {"$set": fields, "$min": {"first_seen": at}, "$max": {"last_seen": at},
         "$setOnInsert": {"known": None, "ticket": None, "note": None}},
        upsert=True)
    return await get_signature(db, sig)


async def set_fields(db, sig: str, fields: dict[str, Any]) -> None:
    await db[SIGNATURES].update_one({"_id": sig}, {"$set": fields})


def _aware(t: datetime) -> datetime:
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


async def event_times(db, sig: str) -> list[datetime]:
    cur = db[EVENTS].find({"signature": sig}, {"at": 1}).sort("at", ASCENDING)
    return [_aware(e["at"]) for e in await cur.to_list(length=None)]


async def counts_since(db, since: datetime) -> dict[str, int]:
    out: dict[str, int] = {}
    async for e in db[EVENTS].find({"at": {"$gte": since}}, {"signature": 1}):
        out[e["signature"]] = out.get(e["signature"], 0) + 1
    return out
