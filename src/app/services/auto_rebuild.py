"""Automatic re-run on build (p3, SK-3504): re-queue a wrong-build run once the build lands.

A sweep run whose cases were Not Run because the build under test lacked the
fix closes ``awaiting_review`` for good: ``wrong_build`` (the simulator's app
was built before the fix, n47) is final, and ``waiting_for_build`` (integ not
deployed, or on another branch's build, n30) is given up after
``UAT_BUILD_WAIT_HOURS``. ``queue_run`` keeps one run per plan version, so the
sweep never repeats it. Until now a person ran ``testplan uat-run`` once the
build landed (runs 243, 248, 249 and 258), which made the ticket hand-started.

Each watcher sweep now looks at such runs and re-queues one, with trigger
``auto_rebuild`` and ``requeued_from`` set, through ``uat_runs.requeue_run``
when all of these hold:

* the run is ``awaiting_review``, was queued by the sweep, by this re-run or
  by a retest on re-entry (``trigger`` ``sweep``, ``auto_rebuild`` or
  ``retest_reentry``), and was created within
  ``UAT_AUTO_REBUILD_MAX_AGE_HOURS``;
* at least one of its cases' latest result is Not Run ``wrong_build`` or
  ``waiting_for_build`` (not one skipped for a counting pass);
* no newer run exists for the ticket (any status), and none is active;
* no gap worker has recorded on it (a ``gap`` leg result): re-queueing would
  supersede the run the worker is writing to;
* the ticket has fewer than ``UAT_AUTO_REBUILD_MAX_PER_TICKET`` automatic
  re-runs already;
* its build was not checked within ``UAT_AUTO_REBUILD_RECHECK_MIN``;
* the ticket is still in testing (``WATCH_STATUS`` or ``AUTO_POST_STATUS``);
* the build check, run now exactly as the dispatcher routes a round, reads
  ``included`` for every repo of every such case. ``unverified`` or
  ``unverifiable`` (a source that could not be read, a mobile app nobody could
  date) is never "landed" (an unread build is not stated as a fact either
  way): the run is left for the next check.

Dedupe is ``uat_auto_rebuilds``, keyed by the source run id: a run is claimed
(state ``queued``) atomically before its re-run is created, so two sweeps
cannot both re-queue it, and the claim is released when the queue was refused.
Every check is recorded there too (``last_verdict``, ``checks``), which is the
back-off clock. Nothing here writes Jira, Slack, or a Swarm handoff: the
re-run is a local runner run of a plan the router already sent to the local
runner, picked up by the dispatcher like any queued run.

On by default with UAT_AUTO_QUEUE (``UAT_AUTO_REBUILD_ENABLED=false`` turns it
off). A watcher ``--dry-run`` checks and writes nothing.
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

REBUILDS = "uat_auto_rebuilds"
CASE_RESULTS = "case_results"
TRIGGER = "auto_rebuild"
# retest_reentry: a retest after the ticket came back to testing (retest_reentry.py)
# that then closed on a wrong build is re-run like a sweep run.
SOURCE_TRIGGERS = ("sweep", TRIGGER, "retest_reentry")
BUILD_CODES = frozenset({"wrong_build", "waiting_for_build"})
GAP_LEG = "gap"
# Build checks read Jira and GitHub; a sweep checks at most this many runs.
MAX_CHECKS_PER_SWEEP = 5

LANDED = "landed"
STILL_WRONG = "still_wrong"
UNVERIFIABLE = "unverifiable"
UNREADABLE = "unreadable"

STATE_WATCHING = "watching"
STATE_QUEUED = "queued"

SKIP_DISABLED = "disabled"


@dataclass
class Verdict:
    state: str  # LANDED, STILL_WRONG, UNVERIFIABLE or UNREADABLE
    detail: str = ""


CheckFn = Callable[[Any, UatRun, list[str]], Awaitable[Verdict]]
StatusFn = Callable[[str], Awaitable["str | None"]]
QueueFn = Callable[..., Awaitable["UatRun | None"]]


@dataclass
class RebuildResult:
    enabled: bool
    dry_run: bool
    queued: list[tuple[int, int]] = field(default_factory=list)  # (source run, new run)
    checked: list[tuple[int, str]] = field(default_factory=list)  # (run, verdict)
    skipped: list[tuple[int, str]] = field(default_factory=list)
    reason: str | None = None
    error: str | None = None

    def log_lines(self) -> list[str]:
        if self.reason == SKIP_DISABLED:
            return []
        out = [f"auto-rebuild: run {src} re-queued as run {new} (its build landed)"
               for src, new in self.queued]
        if self.dry_run:
            out += [f"auto-rebuild (dry run) run {r}: {v}" for r, v in self.checked]
            out += [f"auto-rebuild run {r}: skipped ({why})" for r, why in self.skipped]
        if self.error:
            out.append(f"auto-rebuild: {self.error}")
        return out


def _aware(dt: datetime | None) -> datetime | None:
    if isinstance(dt, datetime) and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def testing_statuses() -> set[str]:
    return {s.strip().lower() for s in (settings.watch_status, settings.auto_post_status) if s and s.strip()}


async def build_blocked_cases(db, run: UatRun) -> list[str]:
    """Case ids whose latest result on `run` is Not Run for a build reason."""
    from ..repositories import uat_run_repository
    from .uat_runs import latest_by_case

    latest = latest_by_case(await uat_run_repository.results_for_run(db, run.id))
    out = []
    for cid, r in latest.items():
        if (run.routing.get(cid) or {}).get("skipped"):
            continue
        if r.status == "not_run" and (r.not_run or {}).get("code") in BUILD_CODES:
            out.append(cid)
    return sorted(out)


def _answers_for(entry: dict, builds_by_repo: dict[str, dict]) -> list[dict]:
    """The build answers a routed case is judged by: its own (mobile, n47), else its repos'."""
    if entry.get("builds"):
        return list(entry["builds"])
    return [builds_by_repo.get(r) or {"repo": r, "status": "unverified", "detail": "no build answer"}
            for r in entry.get("repos") or []]


def judge(case_ids: list[str], routing: dict[str, dict], builds: list[dict]) -> Verdict:
    """Landed only when every answer of every case reads ``included`` with no
    wrong-build warning. Any unverified or unverifiable answer wins over
    "still wrong": nobody could tell, so nothing is claimed either way."""
    by_repo = {b.get("repo"): b for b in builds}
    unverifiable, wrong = [], []
    for cid in case_ids:
        entry = routing.get(cid)
        if entry is None:
            wrong.append(f"{cid}: no longer in the plan's routing")
            continue
        answers = _answers_for(entry, by_repo)
        if not answers:
            unverifiable.append(f"{cid}: no repo to check")
        for a in answers:
            status = a.get("status")
            what = f"{a.get('repo')} {status}"
            if status in ("unverified", "unverifiable"):
                unverifiable.append(f"{what}: {a.get('detail') or ''}".strip())
            elif status != "included":
                wrong.append(f"{what}: {a.get('detail') or ''}".strip())
            elif a.get("wrong_build"):
                wrong.append(f"{a.get('repo')}: {'; '.join(a['wrong_build'])}")
    if unverifiable:
        return Verdict(UNVERIFIABLE, "; ".join(dict.fromkeys(unverifiable))[:500])
    if wrong:
        return Verdict(STILL_WRONG, "; ".join(dict.fromkeys(wrong))[:500])
    return Verdict(LANDED, f"{len(case_ids)} case(s) now read included")


async def check_build(db, run: UatRun, case_ids: list[str]) -> Verdict:
    """Read the builds now, the way ``route_round`` does, and judge them. Never raises."""
    from . import uat_runs
    from .. import mobile_build
    from ..repositories import plan_repository
    from . import progress_key as progress_key_service

    try:
        profiles = uat_runs.load_profiles()
        profiles = {n: uat_runs.profile_for_env(p, run.test_env) for n, p in profiles.items()}
        # db=None: a look, not a run's round, so no integ-wait observation.
        ticket = await uat_runs._read_ticket(run.ticket_key, None, None, test_env=run.test_env)
        found = await plan_repository.get_plan_with_cases(db, plan_id=run.plan_id)
        if found is None:
            return Verdict(UNREADABLE, f"plan {run.plan_id} is gone")
        cases = progress_key_service.cases_by_id(found[0].body)
        mobile = await mobile_build.check_profiles(profiles, ticket["targets"])
        routing = uat_runs.route_cases(cases, ticket["targets"], ticket["builds"], profiles, mobile)
    except uat_runs.RunRefused as e:
        return Verdict(UNREADABLE, f"{e.code}: {e.message}"[:300])
    except Exception as e:  # noqa: BLE001 — an unreadable build is "unknown", never "landed"
        logger.warning("auto-rebuild: build check for run %s raised: %s", run.id, e)
        return Verdict(UNREADABLE, f"{type(e).__name__}: {e}"[:300])
    return judge(case_ids, routing, ticket["builds"])


async def ticket_status(key: str) -> str | None:
    from ..jira_client import JiraClient

    name, _ = await JiraClient().get_issue_status_detail(key)
    return name


async def _requeue(db, run: UatRun, *, ticket_status: str | None):
    from . import uat_runs

    return await uat_runs.requeue_run(db, run, trigger=TRIGGER, ticket_status=ticket_status)


async def _record_check(db, run: UatRun, verdict: Verdict, now: datetime) -> None:
    try:
        await db[REBUILDS].update_one(
            {"_id": run.id, "state": {"$ne": STATE_QUEUED}},
            {"$set": {"ticket_key": run.ticket_key.upper(), "state": STATE_WATCHING, "last_checked_at": now,
                      "last_verdict": verdict.state, "last_detail": verdict.detail},
             "$inc": {"checks": 1}},
            upsert=True)
    except DuplicateKeyError:
        pass  # another sweep re-queued it meanwhile: its row stays as it is


async def sweep(db, *, dry_run: bool = False, now: datetime | None = None,
                check_fn: CheckFn | None = None, status_fn: StatusFn | None = None,
                queue_fn: QueueFn | None = None) -> RebuildResult:
    """One pass. Never raises."""
    result = RebuildResult(enabled=settings.uat_auto_rebuild_enabled and settings.uat_auto_queue,
                           dry_run=dry_run)
    if not result.enabled:
        result.reason = SKIP_DISABLED
        return result
    try:
        await _sweep(db, result, dry_run=dry_run, now=now or utcnow(),
                     check_fn=check_fn or check_build, status_fn=status_fn or ticket_status,
                     queue_fn=queue_fn or _requeue)
    except Exception as e:  # noqa: BLE001 — never costs the plan sweep anything
        logger.exception("auto-rebuild: sweep raised")
        result.error = f"{type(e).__name__}: {e}"[:300]
    return result


async def _sweep(db, result: RebuildResult, *, dry_run, now, check_fn, status_fn, queue_fn) -> None:
    from . import uat_runs

    since = now - timedelta(hours=max(1, settings.uat_auto_rebuild_max_age_hours))
    cursor = db[UatRun.__collection__].find({
        "status": "awaiting_review", "trigger": {"$in": list(SOURCE_TRIGGERS)},
        "created_at": {"$gte": since}}).sort("_id", 1)
    runs = [UatRun.from_doc(d) async for d in cursor]
    if not runs:
        return
    ids = [r.id for r in runs]
    rows = {d["_id"]: d async for d in db[REBUILDS].find({"_id": {"$in": ids}})}
    gap_marked = {r["run_id"] async for r in db[CASE_RESULTS].find(
        {"run_id": {"$in": ids}, "leg": GAP_LEG}, {"run_id": 1})}
    recheck = timedelta(minutes=max(0, settings.uat_auto_rebuild_recheck_min))
    cap = max(0, settings.uat_auto_rebuild_max_per_ticket)
    checks_left = MAX_CHECKS_PER_SWEEP
    for run in runs:
        row = rows.get(run.id) or {}
        if row.get("state") == STATE_QUEUED:
            continue  # already re-queued: silent, every sweep
        blocked = await build_blocked_cases(db, run)
        if not blocked:
            continue  # not a wrong-build run
        key = run.ticket_key.upper()
        keys = [key] + [k.upper() for k in run.covered_keys or []]
        newer = await db[UatRun.__collection__].find_one(
            {"_id": {"$gt": run.id}, "$or": [{"ticket_key": {"$in": keys}}, {"covered_keys": {"$in": keys}}]},
            {"_id": 1})
        if newer is not None:
            result.skipped.append((run.id, f"run {newer['_id']} is newer"))
            continue
        if run.id in gap_marked:
            result.skipped.append((run.id, "a gap worker recorded on it"))
            continue
        done = await db[REBUILDS].count_documents({"ticket_key": key, "state": STATE_QUEUED})
        if done >= cap:
            result.skipped.append((run.id, f"{done} automatic re-run(s) already for {key} (cap {cap})"))
            continue
        last = _aware(row.get("last_checked_at"))
        if last is not None and now - last < recheck:
            continue  # backing off; quiet
        if checks_left <= 0:
            result.skipped.append((run.id, "check budget for this sweep used"))
            continue
        checks_left -= 1
        try:
            status = await status_fn(key)
        except Exception as e:  # noqa: BLE001
            result.skipped.append((run.id, f"ticket status unreadable ({type(e).__name__})"))
            continue
        if (status or "").strip().lower() not in testing_statuses():
            result.skipped.append((run.id, f"{key} is {status or 'unknown'}, not in testing"))
            if not dry_run:
                await _record_check(db, run, Verdict("left_testing", f"ticket is {status}"), now)
            continue
        verdict = await check_fn(db, run, blocked)
        result.checked.append((run.id, f"{verdict.state}: {verdict.detail}"[:300]))
        if dry_run:
            continue
        await _record_check(db, run, verdict, now)
        if verdict.state != LANDED:
            continue
        # Claim the run before creating its re-run: two sweeps never both queue it.
        claim = await db[REBUILDS].update_one(
            {"_id": run.id, "state": {"$ne": STATE_QUEUED}},
            {"$set": {"state": STATE_QUEUED, "claimed_at": utcnow(), "blocked_case_ids": blocked}})
        if claim.modified_count != 1:
            continue
        try:
            new = await queue_fn(db, run, ticket_status=status)
        except uat_runs.RunRefused as e:
            new, why = None, f"{e.code}: {e.message}"
        except Exception as e:  # noqa: BLE001
            new, why = None, f"{type(e).__name__}: {e}"
        else:
            why = "another queue request held the ticket"
        if new is None:
            await db[REBUILDS].update_one(
                {"_id": run.id}, {"$set": {"state": STATE_WATCHING, "last_refusal": why[:300]}})
            result.skipped.append((run.id, f"re-queue refused ({why})"[:300]))
            continue
        await db[REBUILDS].update_one(
            {"_id": run.id}, {"$set": {"new_run_id": new.id, "queued_at": utcnow()}})
        result.queued.append((run.id, new.id))


async def list_rebuilds(db, *, limit: int = 50) -> list[dict]:
    return [d async for d in db[REBUILDS].find({}).sort("_id", -1).limit(limit)]

