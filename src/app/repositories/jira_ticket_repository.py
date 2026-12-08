from __future__ import annotations

from datetime import datetime

from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from src.app.db import crud
from src.app.db.base import utcnow
from src.app.db.models.jira_ticket import JiraTicket


def _project_key_from_ticket(ticket_key: str) -> str:
    return ticket_key.split("-", 1)[0] if "-" in ticket_key else ticket_key


async def get_auto_bug_analysis_dispatched_at(
    db: AsyncIOMotorDatabase, *, ticket_key: str
) -> datetime | None:
    doc = await db[JiraTicket.__collection__].find_one(
        {"ticket_key": ticket_key},
        {"auto_bug_analysis_dispatched_at": 1},
    )
    if doc is None:
        return None
    value = doc.get("auto_bug_analysis_dispatched_at")
    if value is not None and value.tzinfo is None:
        from datetime import timezone

        return value.replace(tzinfo=timezone.utc)
    return value


async def claim_auto_bug_analysis_dispatch(
    db: AsyncIOMotorDatabase, *, ticket_key: str
) -> tuple[datetime, bool]:
    """Stamp the first dispatch atomically and tell the caller whether it won."""
    collection = db[JiraTicket.__collection__]
    now = utcnow()
    # Return the same precision Mongo will return to subsequent callers.
    now = now.replace(microsecond=now.microsecond // 1000 * 1000)
    available = {"ticket_key": ticket_key, "auto_bug_analysis_dispatched_at": None}
    stamp = {"$set": {"auto_bug_analysis_dispatched_at": now}}
    if (await collection.update_one(available, stamp)).matched_count:
        return now, True

    existing = await get_auto_bug_analysis_dispatched_at(db, ticket_key=ticket_key)
    if existing is not None:
        return existing, False
    try:
        await crud.insert(db, JiraTicket(
            ticket_key=ticket_key,
            project_key=_project_key_from_ticket(ticket_key),
            auto_bug_analysis_dispatched_at=now,
        ))
        return now, True
    except DuplicateKeyError:
        # A snapshot or another dispatcher inserted the ticket first.
        if (await collection.update_one(available, stamp)).matched_count:
            return now, True
        existing = await get_auto_bug_analysis_dispatched_at(db, ticket_key=ticket_key)
        if existing is None:
            raise
        return existing, False


async def upsert_snapshot(
    db: AsyncIOMotorDatabase,
    *,
    ticket_key: str,
    issue_type: str | None = None,
    status: str | None = None,
    title: str | None = None,
    parent_key: str | None = None,
) -> JiraTicket:
    now = utcnow()
    fields = {"last_seen_at": now, "updated_at": now}
    fields.update({name: value for name, value in {
        "issue_type": issue_type, "status": status, "title": title, "parent_key": parent_key,
    }.items() if value})
    collection = db[JiraTicket.__collection__]
    selector = {"ticket_key": ticket_key}
    # Snapshot refreshes must never write back a stale dispatch timestamp.
    doc = await collection.find_one_and_update(
        selector, {"$set": fields}, return_document=ReturnDocument.AFTER,
    )
    if doc is None:
        try:
            return await crud.insert(db, JiraTicket(
                ticket_key=ticket_key, project_key=_project_key_from_ticket(ticket_key), **fields,
            ))
        except DuplicateKeyError:
            doc = await collection.find_one_and_update(
                selector, {"$set": fields}, return_document=ReturnDocument.AFTER,
            )
            if doc is None:
                raise
    return JiraTicket.from_doc(doc)
