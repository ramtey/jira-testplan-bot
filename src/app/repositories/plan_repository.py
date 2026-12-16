from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import ASCENDING, DESCENDING

from src.app.db import crud
from src.app.db.base import utcnow
from src.app.db.models.plan import GeneratedPlan, PlanFormat, PlanTestCase
from src.app.db.models.run import Run, RunStatus, RunType
from src.app.db.mongo import transaction

_TEST_PLAN_RUN_TYPES = (RunType.test_plan, RunType.test_plan_multi)

# The SQL version expressed this as a join against `runs`. Mongo has no join in
# the query language, so the equivalent is: resolve the matching run ids first,
# then filter plans by `run_id: {$in: ...}`. Two round trips instead of one, but
# `runs` is small and indexed on `ticket_keys`, and it keeps the intent readable
# next to the original.
_SUCCESSFUL_TEST_PLAN_RUN = {
    "status": RunStatus.ok.value,
    "run_type": {"$in": [t.value for t in _TEST_PLAN_RUN_TYPES]},
}


async def _run_ids_for_ticket(
    db: AsyncIOMotorDatabase,
    ticket_key: str,
    *,
    successful_only: bool = True,
    single_ticket_only: bool = False,
) -> list[int]:
    """Ids of runs whose `ticket_keys` array contains `ticket_key`.

    `single_ticket_only` keeps the ticket's own runs and drops the group
    (batch) runs that also cover it.

    An array-membership match is the one place Mongo is a straight improvement
    here: `{"ticket_keys": key}` matches an element directly, where Postgres
    needed the `@>` containment operator over a text[] column.
    """
    filter_: dict = {"ticket_keys": ticket_key}
    if successful_only:
        filter_.update(_SUCCESSFUL_TEST_PLAN_RUN)
    else:
        filter_["run_type"] = {"$in": [t.value for t in _TEST_PLAN_RUN_TYPES]}
    if single_ticket_only:
        # `ticket_keys.1` exists exactly when the array has a second element.
        filter_["ticket_keys.1"] = {"$exists": False}
    cursor = db[Run.__collection__].find(filter_, {"_id": 1})
    return [d["_id"] for d in await cursor.to_list(length=None)]


async def save_with_cases(
    db: AsyncIOMotorDatabase,
    *,
    run_id: int,
    format: PlanFormat,
    body: str,
    cases: Iterable[tuple[str, str, str | None]],
    version: int = 1,
    previous_plan_id: int | None = None,
) -> GeneratedPlan:
    cases_list = list(cases)
    plan = GeneratedPlan(
        run_id=run_id,
        format=format,
        body=body,
        case_count=len(cases_list),
        version=version,
        previous_plan_id=previous_plan_id,
    )
    async with transaction() as session:
        await crud.insert(db, plan, session=session)
        for position, (title, body_text, category) in enumerate(cases_list):
            await crud.insert(
                db,
                PlanTestCase(
                    plan_id=plan.id,
                    position=position,
                    title=title[:512],
                    body=body_text,
                    category=category,
                ),
                session=session,
            )
    return plan


async def find_latest_plan_for_ticket(
    db: AsyncIOMotorDatabase,
    *,
    ticket_key: str,
    exclude_run_id: int | None = None,
    own_only: bool = False,
) -> GeneratedPlan | None:
    """Return the most recent successful test-plan GeneratedPlan whose run touched
    `ticket_key`, or None.

    `own_only` skips group (batch) plans covering the ticket. The version
    chain needs it: a group plan is not v1 of a member's or host's own plan
    (SK-3416's own plan 902 was saved as v2 of group plan 901)."""
    run_ids = await _run_ids_for_ticket(db, ticket_key, single_ticket_only=own_only)
    if exclude_run_id is not None:
        run_ids = [r for r in run_ids if r != exclude_run_id]
    if not run_ids:
        return None
    return await crud.find_one(
        db,
        GeneratedPlan,
        {"run_id": {"$in": run_ids}},
        sort=[("created_at", DESCENDING)],
    )


async def find_plans_for_tickets(
    db: AsyncIOMotorDatabase,
    *,
    ticket_keys: Iterable[str],
    exclude_plan_id: int | None = None,
    limit: int = 25,
) -> list[tuple[GeneratedPlan, list[str]]]:
    """Every stored test plan that touched any of `ticket_keys`, newest first,
    paired with its own run's ticket keys.

    The run's keys travel with the plan because `build_progress_key` needs them:
    a plan's key is its *own* run's ticket order, not the caller's. Used by
    `mark_carryover` to work out which stored plan a given orphaned progress row
    was recorded against, which is the only way to say what `edge_cases:3` meant
    when it was ticked.
    """
    keys = [k for k in ticket_keys if k]
    if not keys:
        return []
    runs = await crud.find_many(
        db,
        Run,
        {"ticket_keys": {"$in": keys}, **_SUCCESSFUL_TEST_PLAN_RUN},
        sort=[("created_at", DESCENDING)],
    )
    if not runs:
        return []
    runs_by_id = {run.id: run for run in runs}
    plans = await crud.find_many(
        db,
        GeneratedPlan,
        {"run_id": {"$in": list(runs_by_id)}},
        sort=[("created_at", DESCENDING)],
    )
    out: list[tuple[GeneratedPlan, list[str]]] = []
    for plan in plans:
        if exclude_plan_id is not None and plan.id == exclude_plan_id:
            continue
        run = runs_by_id.get(plan.run_id)
        if run is None:
            continue
        out.append((plan, list(run.ticket_keys or [])))
        if len(out) >= limit:
            break
    return out


async def list_runs_with_plans_by_ticket(
    db: AsyncIOMotorDatabase,
    *,
    ticket_key: str,
    limit: int = 20,
) -> list[dict]:
    """Return run+plan summary rows for every successful test-plan run that
    touched `ticket_key`, newest first. Lightweight payload for the history banner."""
    runs = await crud.find_many(
        db,
        Run,
        {"ticket_keys": ticket_key, **_SUCCESSFUL_TEST_PLAN_RUN},
        sort=[("created_at", DESCENDING)],
    )
    if not runs:
        return []

    plans = await crud.find_many(
        db, GeneratedPlan, {"run_id": {"$in": [r.id for r in runs]}}
    )
    plans_by_run: dict[int, list[GeneratedPlan]] = {}
    for plan in plans:
        plans_by_run.setdefault(plan.run_id, []).append(plan)

    # The SQL applied LIMIT after the join, so a run with two plans consumed two
    # rows of the budget. Build the joined pairs in run order, then truncate, so
    # the banner shows the same entries it did on Postgres.
    rows: list[dict] = []
    for run in runs:
        for plan in plans_by_run.get(run.id, []):
            rows.append(
                {
                    "run_id": run.id,
                    "run_type": run.run_type.value,
                    "created_at": run.created_at.isoformat() if run.created_at else None,
                    "model": run.model,
                    "ticket_keys": list(run.ticket_keys or []),
                    # Which door the run came through and, for a batch, which
                    # ticket carries it: together they mark a group plan the
                    # watcher formed (related_tickets.is_watcher_group).
                    "trigger": run.trigger,
                    "batch_host_key": run.batch_host_key,
                    "plan_id": plan.id,
                    "case_count": plan.case_count,
                    "version": plan.version,
                    "previous_plan_id": plan.previous_plan_id,
                    "jira_comment_id": plan.jira_comment_id,
                    "posted_at": plan.posted_at.isoformat() if plan.posted_at else None,
                }
            )
            if len(rows) >= limit:
                return rows
    return rows


async def list_live_plans_for_ticket(
    db: AsyncIOMotorDatabase,
    *,
    ticket_key: str,
) -> list[tuple[Run, GeneratedPlan]]:
    """The plans currently live in Jira for `ticket_key`, newest post first.

    "Live" is `jira_comment_id` being set, which `mark_plan_posted_to_jira`
    keeps true of at most one plan per comment slot. So this is at most two
    rows: the ticket's own plan and a batch plan covering it. A newer
    regeneration nobody posted is deliberately absent — the tester is working
    from the comment, not from the bot's latest draft.

    Not built on `list_runs_with_plans_by_ticket`: that one stops at 20 rows,
    and a ticket regenerated often enough would push its live plan past them.
    """
    runs = await crud.find_many(
        db, Run, {"ticket_keys": ticket_key, **_SUCCESSFUL_TEST_PLAN_RUN}
    )
    if not runs:
        return []
    runs_by_id = {r.id: r for r in runs}
    plans = await crud.find_many(
        db,
        GeneratedPlan,
        {"run_id": {"$in": list(runs_by_id)}, "jira_comment_id": {"$ne": None}},
        sort=[("posted_at", DESCENDING)],
    )
    return [(runs_by_id[p.run_id], p) for p in plans]


async def get_run_for_plan(
    db: AsyncIOMotorDatabase, *, plan_id: int
) -> Run | None:
    """The run that produced `plan_id`, or None if either is missing.

    The caller needs two things off it that only the run knows: how many
    tickets the plan covers (so it can tell a batch plan from a single-ticket
    one without being told by the client) and which ticket was chosen to host
    the batch comment.
    """
    plan = await crud.get_by_id(db, GeneratedPlan, plan_id)
    if plan is None:
        return None
    return await crud.get_by_id(db, Run, plan.run_id)


async def _run_ids_for_ticket_in_scope(
    db: AsyncIOMotorDatabase,
    ticket_key: str,
    *,
    batch: bool,
) -> list[int]:
    """Run ids touching `ticket_key` whose breadth matches `batch`.

    A run covering several tickets produced a batch plan; a run covering one
    produced that ticket's own plan. The two now occupy different Jira comment
    slots, so "which plan is live here" has to be answered per slot — see
    `mark_plan_posted_to_jira`.

    Derived from `ticket_keys` rather than `run_type`, because the multi-ticket
    path records `RunType.test_plan` too: `test_plan_multi` exists in the enum
    but `generate_multi` does not use it, so run_type would misclassify every
    batch run ever recorded.
    """
    filter_: dict = {
        "ticket_keys": ticket_key,
        "run_type": {"$in": [t.value for t in _TEST_PLAN_RUN_TYPES]},
    }
    # `ticket_keys.1` exists exactly when the array has a second element.
    filter_["ticket_keys.1"] = {"$exists": batch}
    cursor = db[Run.__collection__].find(filter_, {"_id": 1})
    return [d["_id"] for d in await cursor.to_list(length=None)]


async def mark_plan_posted_to_jira(
    db: AsyncIOMotorDatabase,
    *,
    plan_id: int,
    ticket_key: str,
    jira_comment_id: str,
    batch: bool = False,
) -> None:
    """Mark `plan_id` as the version currently live in Jira for `ticket_key`,
    and clear the same fields on every other plan in the same comment slot.

    Posting is update-in-place on Jira's side, so at most one plan per slot can
    be "live" at a time — superseded versions must be cleared, not kept.

    `batch` says which slot. It matters because a ticket can now carry both its
    own plan and a batch plan covering it, in two separate comments. Clearing
    across both — which is what this did when every plan shared one slot —
    would blank the single-ticket plan's `jira_comment_id` the moment a batch
    plan was posted, so its badge would read "Not live in Jira" while its
    comment sat on the ticket, unchanged and perfectly live.

    The clear and the set run in one transaction where the deployment supports it
    (Atlas does). On a standalone dev Mongo they are two statements, and a crash
    between them would briefly leave the ticket with no live plan — recoverable by
    re-posting, and the reason the local dev target is a replica set too.
    """
    now = utcnow()
    run_ids = await _run_ids_for_ticket_in_scope(db, ticket_key, batch=batch)

    async with transaction() as session:
        if run_ids:
            await db[GeneratedPlan.__collection__].update_many(
                {
                    "_id": {"$ne": plan_id},
                    "jira_comment_id": {"$ne": None},
                    "run_id": {"$in": run_ids},
                },
                {"$set": {"jira_comment_id": None, "posted_at": None, "updated_at": now}},
                session=session,
            )
        await db[GeneratedPlan.__collection__].update_one(
            {"_id": plan_id},
            {
                "$set": {
                    "jira_comment_id": jira_comment_id,
                    "posted_at": now,
                    "updated_at": now,
                }
            },
            session=session,
        )


async def update_plan_body(
    db: AsyncIOMotorDatabase,
    *,
    plan_id: int,
    body: str,
) -> None:
    """Rewrite a stored plan's body in place: same id, same version.

    Only for edits that keep every case where it is (the post-time PR state
    refresh, src/app/pr_state_recheck.py): the progress key fingerprints the
    section counts, and a body with cases added or moved would silently
    misattach the marks recorded against this plan.
    """
    await db[GeneratedPlan.__collection__].update_one(
        {"_id": plan_id}, {"$set": {"body": body, "updated_at": utcnow()}}
    )


async def get_plan_with_cases(
    db: AsyncIOMotorDatabase,
    *,
    plan_id: int,
) -> tuple[GeneratedPlan, list[PlanTestCase]] | None:
    plan = await crud.get_by_id(db, GeneratedPlan, plan_id)
    if plan is None:
        return None
    cases = await crud.find_many(
        db,
        PlanTestCase,
        {"plan_id": plan_id},
        sort=[("position", ASCENDING)],
    )
    return plan, cases


async def find_last_test_plan_attempt_at(
    db: AsyncIOMotorDatabase,
    *,
    ticket_key: str,
) -> datetime | None:
    """When a test plan was last *attempted* for `ticket_key`, success or not.

    Distinct from ``list_runs_with_plans_by_ticket``, which inner-joins
    GeneratedPlan and so only ever sees runs that produced a plan. The
    queue watcher needs failed attempts too: a ticket whose generation
    times out every cycle would otherwise be retried forever, and each
    retry costs a full Opus call.
    """
    run = await crud.find_one(
        db,
        Run,
        {
            "ticket_keys": ticket_key,
            "run_type": {"$in": [t.value for t in _TEST_PLAN_RUN_TYPES]},
        },
        sort=[("created_at", DESCENDING)],
    )
    return run.created_at if run else None


async def find_test_plan_attempts_since(
    db: AsyncIOMotorDatabase,
    *,
    ticket_key: str,
    since: datetime,
    limit: int = 10,
) -> list[Run]:
    """Test-plan runs for `ticket_key` created at or after `since`, newest first.

    The watcher reads these to tell a transient save failure (SK-3462's run
    1504: a paid plan lost to an aborted Atlas transaction) from a real
    generation failure, so only the latter starts the full retry cooldown.
    """
    return await crud.find_many(
        db,
        Run,
        {
            "ticket_keys": ticket_key,
            "run_type": {"$in": [t.value for t in _TEST_PLAN_RUN_TYPES]},
            "created_at": {"$gte": since},
        },
        sort=[("created_at", DESCENDING)],
        limit=limit,
    )


async def has_successful_test_plan(
    db: AsyncIOMotorDatabase,
    *,
    ticket_key: str,
) -> bool:
    """Whether `ticket_key` already has a stored plan worth reusing.

    A plan with no cases does not count. The document's existence is what the
    watcher's never-regenerate guard keys off, so an empty plan would retire
    the ticket from unattended generation forever while giving the tester
    nothing to test — the plan they'd inherit is a header and no cases.

    Empty plans are real: the pipeline quarantines ungrounded cases out of
    the graded sections (``quarantine_ungrounded_cases``), and a plan whose
    every case was quarantined persists as zero cases. Test runs that
    reached the old Postgres database before ``tests/conftest.py`` blocked
    them left zero-case plans on live tickets too.
    """
    run_ids = await _run_ids_for_ticket(db, ticket_key)
    if not run_ids:
        return False
    doc = await db[GeneratedPlan.__collection__].find_one(
        {"run_id": {"$in": run_ids}, "case_count": {"$gt": 0}}, {"_id": 1}
    )
    return doc is not None


async def has_successful_batch_plan(
    db: AsyncIOMotorDatabase,
    *,
    ticket_keys: list[str],
) -> bool:
    """Whether a stored plan already covers exactly this set of tickets.

    The batch counterpart of `has_successful_test_plan`. That one asks about a
    ticket, and a ticket in a batch usually has its own plan too — asking it
    would refuse every batch whose host was ever planned alone. This asks about
    the batch: a multi-ticket run over the same keys, in any order.
    """
    keys = [k.upper() for k in ticket_keys]
    cursor = db[Run.__collection__].find(
        {
            "ticket_keys": {"$all": keys, "$size": len(keys)},
            **_SUCCESSFUL_TEST_PLAN_RUN,
        },
        {"_id": 1},
    )
    run_ids = [d["_id"] for d in await cursor.to_list(length=None)]
    if not run_ids:
        return False
    doc = await db[GeneratedPlan.__collection__].find_one(
        {"run_id": {"$in": run_ids}, "case_count": {"$gt": 0}}, {"_id": 1}
    )
    return doc is not None
