"""The watcher's record of tickets it is holding back for a related ticket.

`queue_watcher._hold_for_pending_siblings` holds a queued ticket while a
sibling its merged PR names is still on its way, so the two are planned
together. Until 2026-12-11 that hold recorded nothing ("the next sweep
re-checks"), which only works while the ticket stays in the queue: SK-3261
was held at 12:19 and 12:26, moved to In Testing at 12:31, left the queue,
and no sweep ever looked at it again. Meanwhile ``fetch-plan.sh`` said "no
plan posted, generated or generating", which was false: it was held on
purpose.

One document per ticket (``_id`` = key), written on every hold and deleted
when the ticket is planned or the hold ends in the queue. A record past its
``expires_at`` is no longer a hold (``live_plan`` stops reporting it), but it
is kept as evidence that the ticket was held: the In Testing sweep plans a
ticket that left the queue mid-hold, expired or not.

Not a ``ticket_holds`` row: that collection is a *person* parking a ticket,
which the watcher obeys; this is the watcher's own wait, which it ends.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from motor.motor_asyncio import AsyncIOMotorDatabase

from src.app.db.base import utcnow

COLLECTION = "watcher_related_holds"


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


async def record(
    db: AsyncIOMotorDatabase,
    *,
    ticket_key: str,
    waiting_for: list[str],
    group_keys: list[str],
    wait_minutes: int,
    now: datetime | None = None,
) -> dict:
    """Record (or refresh) a hold. Returns the stored document.

    ``since`` and ``expires_at`` are set by the first hold and kept by the
    sweeps that repeat it, so the deadline does not move: the watcher holds
    for at most ``wait_minutes`` after the ticket entered the queue, and the
    first hold is the nearest moment to that this side can see. A record
    whose hold already expired (the ticket went back and came round again)
    starts over.
    """
    key = ticket_key.upper()
    now = now or utcnow()
    coll = db[COLLECTION]
    existing = await coll.find_one({"_id": key})
    since = _aware(existing.get("since")) if existing else None
    expires = _aware(existing.get("expires_at")) if existing else None
    if since is None or expires is None or expires <= now:
        since, expires = now, now + timedelta(minutes=wait_minutes)
    doc = {
        "_id": key,
        "ticket_key": key,
        "since": since,
        "expires_at": expires,
        "waiting_for": sorted({k.upper() for k in waiting_for}),
        "group_keys": sorted({k.upper() for k in group_keys}),
        "updated_at": now,
    }
    await coll.replace_one({"_id": key}, doc, upsert=True)
    return doc


async def get(db: AsyncIOMotorDatabase, *, ticket_key: str) -> dict | None:
    """The record for ``ticket_key``, expired or not, or None."""
    return await db[COLLECTION].find_one({"_id": ticket_key.upper()})


async def get_active(
    db: AsyncIOMotorDatabase, *, ticket_key: str, now: datetime | None = None
) -> dict | None:
    """The record for ``ticket_key`` while its hold still stands, else None."""
    doc = await get(db, ticket_key=ticket_key)
    if doc is None:
        return None
    expires = _aware(doc.get("expires_at"))
    if expires is None or expires <= (now or utcnow()):
        return None
    return doc


async def clear(db: AsyncIOMotorDatabase, *, ticket_keys) -> int:
    """Delete the records for ``ticket_keys``. Returns how many were removed."""
    keys = [str(k).upper() for k in ticket_keys]
    if not keys:
        return 0
    result = await db[COLLECTION].delete_many({"_id": {"$in": keys}})
    return result.deleted_count


async def purge_older_than(db: AsyncIOMotorDatabase, *, days: int,
                           now: datetime | None = None) -> int:
    """Drop records whose hold ended more than ``days`` ago.

    A ticket that left the queue for anywhere but testing (back to In
    Progress, closed) is never planned or released, so its record would
    otherwise sit forever.
    """
    cutoff = (now or utcnow()) - timedelta(days=days)
    result = await db[COLLECTION].delete_many({"expires_at": {"$lt": cutoff}})
    return result.deleted_count
