"""Single-document leases keyed by ticket, with no index or backfill needed."""

from __future__ import annotations

from datetime import timedelta

from motor.motor_asyncio import AsyncIOMotorCollection
from pymongo.errors import DuplicateKeyError

from src.app.db.base import utcnow


async def claim(
    collection: AsyncIOMotorCollection, *, ticket_key: str, owner: str, lease_seconds: int
) -> bool:
    """Take an expired lease or create it; a live lease conflicts on unique _id."""
    now = utcnow()
    try:
        await collection.update_one(
            {"_id": ticket_key.upper(), "expires_at": {"$lte": now}},
            {"$set": {"owner": owner, "claimed_at": now,
                      "expires_at": now + timedelta(seconds=lease_seconds)}},
            upsert=True,
        )
    except DuplicateKeyError:
        return False
    return True


async def release(
    collection: AsyncIOMotorCollection, *, ticket_key: str, owner: str,
    cooldown_hours: float = 0,
) -> None:
    """Release only the caller's lease, optionally leaving a retry deadline."""
    holder = {"_id": ticket_key.upper(), "owner": owner}
    if cooldown_hours > 0:
        await collection.update_one(
            holder,
            {"$unset": {"owner": ""}, "$set": {
                "expires_at": utcnow() + timedelta(hours=cooldown_hours),
            }},
        )
    else:
        await collection.delete_one(holder)
