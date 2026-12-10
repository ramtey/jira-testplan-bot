"""Escaped-bug runs and links (goal N4), in Mongo.

Two collections, both written only by ``services/escaped_bugs.run``:

* ``escaped_bug_runs``: one document per run (``_id`` is the run id, a UTC
  timestamp), with its parameters, headline numbers and what could not be
  read. Kept forever, so this week's numbers can be set beside last week's.
* ``escaped_bug_links``: one document per bug-to-ticket link per run
  (``_id`` = ``<run id>|<bug>|<ticket>``). A later run writes its own rows and
  never rewrites an older run's, so a trend compares like with like.

Plain documents, not ``DocumentBase`` models: nothing else reads them through
the ORM layer, and the shapes are the service's own (``results_slack`` does
the same).
"""

from __future__ import annotations

from typing import Any

from pymongo import ASCENDING, DESCENDING

RUNS = "escaped_bug_runs"
LINKS = "escaped_bug_links"


async def ensure_indexes(db) -> None:
    await db[LINKS].create_index([("run_id", ASCENDING), ("ticket_key", ASCENDING)])
    await db[LINKS].create_index([("bug_key", ASCENDING), ("run_id", DESCENDING)])
    await db[RUNS].create_index([("project", ASCENDING), ("created_at", DESCENDING)])


async def save_run(db, run: dict[str, Any], links: list[dict[str, Any]]) -> None:
    """Insert one run and its links. Re-saving the same run id replaces it."""
    try:
        await ensure_indexes(db)
    except Exception:  # an index is an optimisation; never block a save on it
        pass
    run_id = run["_id"]
    await db[LINKS].delete_many({"run_id": run_id})
    if links:
        await db[LINKS].insert_many([{**link, "_id": f"{run_id}|{link['bug_key']}|{link['ticket_key']}",
                                      "run_id": run_id} for link in links])
    await db[RUNS].replace_one({"_id": run_id}, run, upsert=True)


async def list_runs(db, *, project: str | None = None, limit: int = 20) -> list[dict]:
    q = {"project": project.upper()} if project else {}
    cur = db[RUNS].find(q, {"report_markdown": 0}).sort("created_at", DESCENDING).limit(limit)
    return await cur.to_list(length=limit)


async def get_run(db, run_id: str) -> dict | None:
    return await db[RUNS].find_one({"_id": run_id})


async def latest_run(db, *, project: str | None = None) -> dict | None:
    q = {"project": project.upper()} if project else {}
    return await db[RUNS].find_one(q, sort=[("created_at", DESCENDING)])


async def previous_run(db, run: dict) -> dict | None:
    """The run before `run` for the same project and window start."""
    return await db[RUNS].find_one(
        {"project": run.get("project"), "since": run.get("since"),
         "created_at": {"$lt": run.get("created_at")}},
        sort=[("created_at", DESCENDING)],
    )


async def run_since(db, *, project: str, since: str, saved_at_or_after) -> dict | None:
    """A saved run of this project and window start made at or after
    `saved_at_or_after` (the weekly job's "already ran this week"), else None."""
    return await db[RUNS].find_one(
        {"project": project.upper(), "since": since, "created_at": {"$gte": saved_at_or_after}},
        {"report_markdown": 0}, sort=[("created_at", DESCENDING)])


async def links_for_run(db, run_id: str, *, ticket_key: str | None = None) -> list[dict]:
    q: dict[str, Any] = {"run_id": run_id}
    if ticket_key:
        q["ticket_key"] = ticket_key.upper()
    return await db[LINKS].find(q).sort([("ticket_key", ASCENDING), ("bug_key", ASCENDING)]).to_list(length=None)
