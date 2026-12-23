"""Retest on re-entry (p3, SK-3504): a failed ticket that comes back to testing gets one fresh run.

``queue_run`` keeps one run per plan version, so once a ticket's run closed
as a fail the sweep never runs that plan again. SK-2994 (2026-12-22): run 288
on plan 965 was closed by pass-ticket (fail) and the ticket went back to In
Progress. The developer merged a new fix (ios-client #205) and moved it back
to Ready To Test; auto-intake took it to In Testing, the plan sweep said
``already_has_plan`` (right: nothing to regenerate), ``queue_run`` found run
288 on plan 965 and returned None, and the dispatcher had nothing due. The
retest would have been started by hand.

Each watcher sweep now looks for such runs and re-queues one, trigger
``retest_reentry``, through ``uat_runs.requeue_run`` when all of these hold:

* the run closed as a fail: ``approved`` with ``review.signoff.outcome``
  ``fail`` (pass-ticket) or a ``fail-to-*`` next step (reviewed in the app),
  within ``UAT_RETEST_MAX_AGE_DAYS``;
* the watcher started it (``trigger`` ``sweep``, ``auto_rebuild`` or
  ``retest_reentry``); a hand-started run stays a person's to repeat;
* the ticket is in testing now (``WATCH_STATUS`` or ``AUTO_POST_STATUS``) and
  its changelog shows it came back: its latest move into a testing status
  from outside testing is after the run closed (a move between the two
  testing statuses is not a re-entry);
* no newer run exists for the ticket (any status) and none is active, and the
  run's plan is still the live one (a new plan version is queued by the
  sweep itself, since ``queue_run`` keeps one run per plan *version*);
* the ticket has fewer than ``UAT_RETEST_MAX_PER_TICKET`` retests already.

The new run reads the ticket's PRs and builds again at its first round
(``route_round``), so a new fix PR is what the build check judges, not the
failed run's. Its ``passes_since`` is the re-entry time: a pass recorded
before then was on the build that failed and does not skip the case.

Dedupe is ``uat_retests``, keyed by the failed run's id: the run is claimed
(state ``queued``, with the re-entry it answers) before the retest is created,
and the retest is a newer run, so the same failed run is never retested
twice. Another retest needs another fail and another re-entry. A row
``{"state": "held", "entry_at": <Jira move time>}`` skips that one re-entry
(a person is retesting by hand); a later re-entry is not held. A refused
re-queue backs the run off for ``REFUSAL_BACKOFF``.

A claim that never got its run is not a retest. If the sweep is cancelled
(``asyncio.CancelledError``) or interrupted while queueing, the claim goes
back to ``watching`` before the exception goes on. If the process died
instead, the row is left ``queued`` with no ``new_run_id``: once it is older
than ``STALE_CLAIM`` and no run has ``requeued_from`` that failed run, it is
*stranded*. A stranded row does not count toward the per-ticket cap and the
next sweep may claim it again (same atomic update, so two sweeps still never
both queue it). A ``queued`` row whose retest run exists keeps counting.

Nothing here writes Jira, Slack, or a Swarm handoff. On by default with
UAT_AUTO_QUEUE (``UAT_RETEST_REENTRY_ENABLED=false`` turns it off). A watcher
``--dry-run`` reads and writes nothing.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from pymongo.errors import DuplicateKeyError

from ..config import settings
from ..db.base import utcnow
from ..db.models.uat_run import UatRun

logger = logging.getLogger(__name__)

RETESTS = "uat_retests"
TRIGGER = "retest_reentry"
SOURCE_TRIGGERS = ("sweep", "auto_rebuild", TRIGGER)
FAIL_NEXT_STEPS = ("fail-to-in-progress", "fail-to-todo")
# Changelog reads per sweep.
MAX_CHECKS_PER_SWEEP = 8
REFUSAL_BACKOFF = timedelta(minutes=30)
# A queued claim with no run after this long was stranded by a dead process.
STALE_CLAIM = timedelta(minutes=15)

STATE_QUEUED = "queued"
STATE_HELD = "held"
STATE_WATCHING = "watching"

SKIP_DISABLED = "disabled"

InTestingFn = Callable[[], Awaitable[set[str]]]
MovesFn = Callable[[str], Awaitable[dict]]
QueueFn = Callable[..., Awaitable["UatRun | None"]]


@dataclass
class RetestResult:
    enabled: bool
    dry_run: bool
    queued: list[tuple[int, int, str]] = field(default_factory=list)  # (failed run, new run, ticket)
    checked: list[tuple[int, str]] = field(default_factory=list)  # (run, what would happen)
    skipped: list[tuple[int, str]] = field(default_factory=list)
    reason: str | None = None
    error: str | None = None

    def log_lines(self) -> list[str]:
        if self.reason == SKIP_DISABLED:
            return []
        out = [f"retest: {key} came back to testing after run {src} failed; queued run {new}"
               for src, new, key in self.queued]
        if self.dry_run:
            out += [f"retest (dry run) run {r}: {what}" for r, what in self.checked]
            out += [f"retest run {r}: skipped ({why})" for r, why in self.skipped]
        if self.error:
            out.append(f"retest: {self.error}")
        return out


def _aware(dt: datetime | None) -> datetime | None:
    if isinstance(dt, datetime) and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def parse_time(value: Any) -> datetime | None:
    """A Jira changelog time (``2026-12-22T16:03:30.196-0800``) or an ISO time, as aware UTC."""
    if isinstance(value, datetime):
        return _aware(value).astimezone(timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    s = value.strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(s, fmt).astimezone(timezone.utc)
        except ValueError:
            pass
    try:
        return _aware(datetime.fromisoformat(s.replace("Z", "+00:00"))).astimezone(timezone.utc)
    except ValueError:
        return None


def testing_statuses() -> set[str]:
    return {s.strip().lower() for s in (settings.watch_status, settings.auto_post_status) if s and s.strip()}


def fail_closed(run: UatRun) -> bool:
    """The run was closed as a fail: pass-ticket's fail, or a reviewed fail."""
    review = run.review or {}
    if run.status != "approved":
        return False
    return ((review.get("signoff") or {}).get("outcome") == "fail"
            or review.get("next_step") in FAIL_NEXT_STEPS)


def closed_at(run: UatRun) -> datetime | None:
    return parse_time((run.review or {}).get("at")) or _aware(run.updated_at)


def last_entry(moves: list[dict], testing: set[str]) -> dict | None:
    """The latest move into a testing status from outside testing, with ``at_dt``."""
    best = None
    for m in moves or []:
        to = (m.get("to") or "").strip().lower()
        frm = (m.get("from") or "").strip().lower()
        if to not in testing or frm in testing:
            continue
        at = parse_time(m.get("at"))
        if at is not None and (best is None or at > best["at_dt"]):
            best = {**m, "at_dt": at}
    return best


async def keys_in_testing() -> set[str]:
    """Every watched project's tickets in a testing status now. Raises on a Jira error."""
    from ..jira_client import JiraClient
    from .queue_watcher import watched_projects

    jira = JiraClient()
    keys: set[str] = set()
    for status in (settings.watch_status, settings.auto_post_status):
        if not status or not status.strip():
            continue
        for project in watched_projects():
            keys |= {row.key.upper() for row in await jira.search_project_issues(project, status.strip())}
    return keys


async def status_moves(key: str) -> dict:
    from ..jira_client import JiraClient

    return await JiraClient().status_moves(key)


async def _requeue(db, run: UatRun, *, ticket_status: str | None, passes_since: datetime):
    from . import uat_runs

    return await uat_runs.requeue_run(db, run, trigger=TRIGGER, ticket_status=ticket_status,
                                      passes_since=passes_since)


async def sweep(db, *, dry_run: bool = False, now: datetime | None = None,
                in_testing_fn: InTestingFn | None = None, moves_fn: MovesFn | None = None,
                queue_fn: QueueFn | None = None) -> RetestResult:
    """One pass. Never raises."""
    result = RetestResult(enabled=settings.uat_retest_reentry_enabled and settings.uat_auto_queue,
                          dry_run=dry_run)
    if not result.enabled:
        result.reason = SKIP_DISABLED
        return result
    try:
        await _sweep(db, result, dry_run=dry_run, now=now or utcnow(),
                     in_testing_fn=in_testing_fn or keys_in_testing,
                     moves_fn=moves_fn or status_moves, queue_fn=queue_fn or _requeue)
    except Exception as e:  # noqa: BLE001 — never costs the plan sweep anything
        logger.exception("retest: sweep raised")
        result.error = f"{type(e).__name__}: {e}"[:300]
    return result


async def _candidates(db, now: datetime) -> list[UatRun]:
    """The newest fail-closed watcher run per ticket, within the age limit."""
    since = now - timedelta(days=max(1, settings.uat_retest_max_age_days))
    cursor = db[UatRun.__collection__].find({
        "status": "approved", "trigger": {"$in": list(SOURCE_TRIGGERS)},
        "dry_run": {"$ne": True}, "updated_at": {"$gte": since}}).sort("_id", -1)
    out, seen = [], set()
    async for d in cursor:
        run = UatRun.from_doc(d)
        key = run.ticket_key.upper()
        if key in seen:
            continue
        seen.add(key)
        if fail_closed(run):
            out.append(run)
    return out


def _stale_claim_filter(now: datetime) -> dict:
    """A ``queued`` claim old enough that its run should exist by now, yet has none recorded."""
    return {"state": STATE_QUEUED, "new_run_id": None, "claimed_at": {"$lt": now - STALE_CLAIM}}


async def _stranded(db, row: dict, now: datetime) -> bool:
    """A ``queued`` row whose sweep died before creating the retest: no
    ``new_run_id``, claimed more than ``STALE_CLAIM`` ago, and no run
    ``requeued_from`` that failed run. A row without ``claimed_at`` is not
    judged stranded (its age is unknown)."""
    if row.get("state") != STATE_QUEUED or row.get("new_run_id") is not None:
        return False
    claimed = _aware(row.get("claimed_at"))
    if claimed is None or now - claimed < STALE_CLAIM:
        return False
    replacement = await db[UatRun.__collection__].find_one({"requeued_from": row["_id"]}, {"_id": 1})
    return replacement is None


async def _retests_counted(db, key: str, now: datetime) -> int:
    """The ticket's retests toward the cap: ``queued`` rows that are not stranded."""
    n = 0
    async for row in db[RETESTS].find({"ticket_key": key, "state": STATE_QUEUED}):
        if not await _stranded(db, row, now):
            n += 1
    return n


async def _release_claim(db, run_id: int, claimed_at: datetime) -> None:
    """Undo our own claim after an interrupted queue: back to ``watching``, or,
    if the retest run was created after all, record it. Best effort; the stale
    reclaim covers a release that cannot run."""
    mine = {"_id": run_id, "state": STATE_QUEUED, "claimed_at": claimed_at, "new_run_id": None}
    made = await db[UatRun.__collection__].find_one({"requeued_from": run_id}, {"_id": 1})
    if made is not None:
        await db[RETESTS].update_one(mine, {"$set": {"new_run_id": made["_id"], "queued_at": utcnow()}})
        return
    await db[RETESTS].update_one(mine, {"$set": {"state": STATE_WATCHING, "last_refusal": "interrupted while "
                                                 "queueing; claim released"}})


async def _sweep(db, result: RetestResult, *, dry_run, now, in_testing_fn, moves_fn, queue_fn) -> None:
    from . import uat_runs

    runs = await _candidates(db, now)
    if not runs:
        return
    try:
        in_testing = {k.upper() for k in await in_testing_fn()}
    except Exception as e:  # noqa: BLE001 — unreadable is "unknown", never "came back"
        result.error = f"testing statuses unreadable ({type(e).__name__}: {e})"[:300]
        return
    runs = [r for r in runs if r.ticket_key.upper() in in_testing]
    if not runs:
        return
    rows = {d["_id"]: d async for d in db[RETESTS].find({"_id": {"$in": [r.id for r in runs]}})}
    testing = testing_statuses()
    cap = max(0, settings.uat_retest_max_per_ticket)
    checks_left = MAX_CHECKS_PER_SWEEP
    for run in runs:
        key = run.ticket_key.upper()
        row = rows.get(run.id) or {}
        if row.get("state") == STATE_QUEUED and not await _stranded(db, row, now):
            continue  # retested already: silent, every sweep
        refused_at = _aware(row.get("last_refused_at"))
        if refused_at is not None and now - refused_at < REFUSAL_BACKOFF:
            continue  # backing off after a refusal; quiet
        keys = [key] + [k.upper() for k in run.covered_keys or []]
        newer = await db[UatRun.__collection__].find_one(
            {"_id": {"$gt": run.id}, "$or": [{"ticket_key": {"$in": keys}}, {"covered_keys": {"$in": keys}}]},
            {"_id": 1})
        if newer is not None:
            result.skipped.append((run.id, f"run {newer['_id']} is newer"))
            continue
        done = await _retests_counted(db, key, now)
        if done >= cap:
            result.skipped.append((run.id, f"{done} retest(s) already for {key} (cap {cap})"))
            continue
        if checks_left <= 0:
            result.skipped.append((run.id, "check budget for this sweep used"))
            continue
        checks_left -= 1
        try:
            moves = await moves_fn(key)
        except Exception as e:  # noqa: BLE001
            result.skipped.append((run.id, f"{key}'s status history unreadable ({type(e).__name__})"))
            continue
        status = moves.get("status")
        if (status or "").strip().lower() not in testing:
            result.skipped.append((run.id, f"{key} is {status or 'unknown'}, not in testing"))
            continue
        entry = last_entry(moves.get("moves") or [], testing)
        closed = closed_at(run)
        if entry is None or closed is None or entry["at_dt"] <= closed:
            result.skipped.append((run.id, f"{key} has not come back to testing since run {run.id} closed"))
            continue
        held_at = parse_time(row.get("entry_at")) if row.get("state") == STATE_HELD else None
        if held_at is not None and held_at == entry["at_dt"]:
            result.skipped.append((run.id, f"held for this re-entry: {row.get('reason') or 'by a person'}"))
            continue
        what = (f"{key} came back ({entry.get('from')} -> {entry.get('to')} at {entry.get('at')}) after "
                f"run {run.id} closed as a fail; would queue a retest of plan {run.plan_id}")
        result.checked.append((run.id, what[:300]))
        if dry_run:
            continue
        # Claim the failed run before creating its retest: two sweeps never both queue it.
        # A stranded claim (dead process, no run) is claimable again by the same atomic update.
        claimed_at = utcnow()
        try:
            claim = await db[RETESTS].update_one(
                {"_id": run.id, "$or": [{"state": {"$ne": STATE_QUEUED}}, _stale_claim_filter(now)]},
                {"$set": {"ticket_key": key, "state": STATE_QUEUED, "claimed_at": claimed_at,
                          "entry_at": entry.get("at"), "entry_from": entry.get("from"),
                          "entry_to": entry.get("to"), "plan_id": run.plan_id}},
                upsert=True)
        except DuplicateKeyError:
            continue  # another sweep claimed it meanwhile
        if claim.modified_count != 1 and claim.upserted_id is None:
            continue
        try:
            new = await queue_fn(db, run, ticket_status=status, passes_since=entry["at_dt"])
        except uat_runs.RunRefused as e:
            new, why = None, f"{e.code}: {e.message}"
        except Exception as e:  # noqa: BLE001
            new, why = None, f"{type(e).__name__}: {e}"
        except BaseException:
            # CancelledError / KeyboardInterrupt mid-queue: never leave a claim with no run.
            try:
                await _release_claim(db, run.id, claimed_at)
            except BaseException:  # noqa: BLE001 — the stale reclaim is the backstop
                logger.exception("retest: could not release the claim on run %s", run.id)
            raise
        else:
            why = "another queue request held the ticket"
        if new is None:
            await db[RETESTS].update_one(
                {"_id": run.id}, {"$set": {"state": STATE_WATCHING, "last_refusal": why[:300],
                                           "last_refused_at": now}})
            result.skipped.append((run.id, f"re-queue refused ({why})"[:300]))
            continue
        await db[RETESTS].update_one(
            {"_id": run.id}, {"$set": {"new_run_id": new.id, "queued_at": utcnow()}})
        result.queued.append((run.id, new.id, key))
