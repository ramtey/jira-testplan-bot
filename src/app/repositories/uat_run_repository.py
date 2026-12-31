from __future__ import annotations

from typing import Any

from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo.errors import DuplicateKeyError

from src.app.db import crud
from src.app.db.base import utcnow
from src.app.db.models.case_result import CaseResult
from src.app.db.models.uat_run import ACTIVE_STATUSES, UatRun


class RunRefused(Exception):
    """A run cannot start, or a write cannot be accepted. ``code`` is stable."""

    def __init__(self, code: str, message: str, status: int = 409, **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.extra = extra


class ActiveRunExists(Exception):
    """A ticket already has a run that may still record results."""

    def __init__(self, run_id: int | None) -> None:
        super().__init__(f"run {run_id} is active")
        self.run_id = run_id


async def get(db: AsyncIOMotorDatabase, run_id: int) -> UatRun | None:
    return await crud.get_by_id(db, UatRun, run_id)


async def active_for_ticket(db: AsyncIOMotorDatabase, *, ticket_key: str) -> UatRun | None:
    return await crud.find_one(db, UatRun, {"active_ticket": ticket_key.upper()})


async def list_for_ticket(db: AsyncIOMotorDatabase, *, ticket_key: str, limit: int = 20) -> list[UatRun]:
    return await crud.find_many(
        db, UatRun, {"ticket_key": ticket_key.upper()}, sort=[("_id", -1)], limit=limit
    )


async def create(db: AsyncIOMotorDatabase, run: UatRun) -> UatRun:
    """Insert `run` as the ticket's one active run.

    The check before the insert gives a readable refusal; the unique index on
    ``active_ticket`` is what actually holds when two starts race.
    """
    run.ticket_key = run.ticket_key.upper()
    run.active_ticket = run.ticket_key if run.status in ACTIVE_STATUSES else None
    existing = await active_for_ticket(db, ticket_key=run.ticket_key)
    if existing is not None:
        raise ActiveRunExists(existing.id)
    try:
        return await crud.insert(db, run)
    except DuplicateKeyError:
        existing = await active_for_ticket(db, ticket_key=run.ticket_key)
        raise ActiveRunExists(existing.id if existing else None)


def version(run: UatRun) -> dict:
    # Old documents have no revision. Only the first update can match that state.
    return {"_id": run.id, "plan_id": run.plan_id,
            "revision": run.revision or {"$in": [0, None]}}


async def change(db, run: UatRun, fields: dict, *, expected: dict, session=None) -> None:
    """Compare and set. Never upsert a lost decision or race an accepted result."""
    stamp = utcnow()
    result = await db[UatRun.__collection__].update_one(
        {**version(run), "pending_result": None, **expected},
        {"$set": {**fields, "updated_at": stamp}, "$inc": {"revision": 1}}, session=session)
    if not result.matched_count:
        raise RunRefused("run_changed", f"run {run.id} changed; refresh before retrying")
    run.revision += 1
    run.updated_at = stamp


async def save(db: AsyncIOMotorDatabase, run: UatRun, *, expected_status: str | None = None,
               session=None) -> UatRun:
    """Persist only this revision, releasing the ticket when it stops being active."""
    run.active_ticket = run.ticket_key if run.status in ACTIVE_STATUSES else None
    if run.active_ticket is None and run.finished_at is None:
        run.finished_at = utcnow()
    fields = run.to_doc()
    for name in ("_id", "revision", "alerts"):
        fields.pop(name, None)
    await change(db, run, fields, expected={"status": expected_status} if expected_status else {},
                 session=session)
    return run


async def flush_result(db, run_id: int) -> None:
    """Finish a previously accepted insert, even after a process crash.

    The run holds the exact row (including its allocated id) until it is
    durable. Concurrent flushes can only insert that same row once.
    """
    doc = await db[UatRun.__collection__].find_one({"_id": run_id}, {"pending_result": 1})
    if not (doc and doc.get("pending_result")):
        return
    row = CaseResult.from_doc(doc["pending_result"])
    try:
        await crud.insert(db, row)
    except DuplicateKeyError:
        # A racing flush inserted this row, or another request owns the
        # unique client id. In the latter case let the caller check identity.
        if not await db[CaseResult.__collection__].find_one({"_id": row.id}, {"_id": 1}):
            await _clear_pending(db, run_id, row.id)
            raise
    await _clear_pending(db, run_id, row.id)


async def _clear_pending(db, run_id, result_id):
    await db[UatRun.__collection__].update_one(
        {"_id": run_id, "pending_result._id": result_id}, {"$unset": {"pending_result": ""}})


async def results_for_run(db: AsyncIOMotorDatabase, run_id: int) -> list[CaseResult]:
    """Every result recorded on `run_id`, oldest first."""
    return await crud.find_many(db, CaseResult, {"run_id": run_id}, sort=[("_id", 1)])


async def result_by_client_id(db: AsyncIOMotorDatabase, client_id: str) -> CaseResult | None:
    return await crud.find_one(db, CaseResult, {"client_id": client_id})
