"""One QA pipeline (n34): the automatic run is the record, a hand worker fills its gaps.

The p3 re-measure (2026-12-14) found a hand-started qa-runner testing beside
the dispatcher's run on 12 of 15 tickets, writing its passes straight onto the
checklist (``runner_mark``), and the ticket passed from those marks while the
run's review was never opened: 0 of 15 runs reviewed, so none counted.

Now there is one pipeline:

1. The dispatcher's UAT run is the source of truth.
2. ``gap`` lists the cases that run left uncovered (no pass or failure, and no
   counting pass from elsewhere), each with whether a hand worker can do
   anything about it. A worker is started for those cases only, and
   ``record_gap_result`` writes its results onto the same run (leg ``gap``),
   with the same evidence rules as a dispatcher leg. They are proposals like
   any agent result: they count once the run is reviewed.
3. ``close_for_signoff``: when the ticket is passed or failed (pass-ticket),
   the open ``awaiting_review`` run is closed as reviewed, by the person the
   app acts for, via the sign-off. The sign-off already wrote the QA note and
   moved the ticket, so nothing is posted and a later Approve or re-post of
   that run is refused (``signed_off``).
"""

from __future__ import annotations

import logging
from typing import Any

from motor.motor_asyncio import AsyncIOMotorDatabase

from ..db.base import utcnow
from ..db.models.case_result import CaseResult
from ..db.models.uat_run import UatRun
from ..repositories import case_result_repository, uat_run_repository
from .uat_runs import (
    RunRefused, _record, _skips, check_backend_evidence, counts, latest_by_case, run_view, validate_result,
)

logger = logging.getLogger(__name__)

GAP_LEG = "gap"
GAP_SOURCE = "gap_runner"
DEFAULT_WORKER = "qa-runner (gap)"
# A gap worker records only while the run waits for its review: before that a
# dispatcher leg may still be running the case, and after it the decision is made.
GAP_OPEN_STATUSES = ("awaiting_review",)
SIGNOFF_OUTCOMES = ("pass", "fail")
SIGNOFF_TRACKER_OUTCOME = "signed_off"

# Not Run codes a hand worker cannot clear by testing: the code under test is
# not the fix yet, or the case is someone else's to run. Every other code (a
# missing simulator, OS setting, fixture, token, permission, or no result at
# all) is something a worker with more access than a headless leg can try.
WORKER_CANNOT_FIX: dict[str, str] = {
    "wrong_build": "the environment does not run the fix yet; wait for the deploy",
    "pr_not_merged": "the change is not merged",
    "waiting_for_build": "waiting for a deploy",
    "deferred_to_ci": "CI runs this; not a hand test",
    "plan_changed": "the plan changed after the run started; rerun on the live plan",
}


async def runs_touching(db: AsyncIOMotorDatabase, ticket_key: str, *, limit: int = 20) -> list[UatRun]:
    """Runs on `ticket_key`, or on a group plan that covers it, newest first."""
    from ..db import crud

    key = ticket_key.upper()
    return await crud.find_many(
        db, UatRun, {"$or": [{"ticket_key": key}, {"covered_keys": key}]},
        sort=[("_id", -1)], limit=limit)


async def run_for_gap(db: AsyncIOMotorDatabase, ticket_key: str) -> UatRun | None:
    """The ticket's newest run awaiting review, else its newest run of any status."""
    runs = await runs_touching(db, ticket_key)
    for run in runs:
        if run.status in GAP_OPEN_STATUSES:
            return run
    return runs[0] if runs else None


def _gap_entry(case: dict) -> dict | None:
    """The case as a gap, or None when the run covered it."""
    if case.get("skipped"):
        return None  # a counting pass from elsewhere (a person, an approved run)
    result = case.get("result")
    if result and result.get("status") in ("passed", "failed"):
        return None
    not_run = (result or {}).get("not_run") or case.get("routed_not_run") or None
    code = (not_run or {}).get("code")
    cannot = WORKER_CANNOT_FIX.get(code or "")
    return {
        "id": case["id"], "section": case.get("section"), "title": case.get("title"),
        "surface": case.get("surface"), "repos": case.get("repos") or [],
        "dispatcher_leg": case.get("leg"),
        "code": code or "no_result",
        "detail": (not_run or {}).get("detail") or (
            "the pass this case was skipped for was withdrawn; nothing ran it"
            if case.get("skip_withdrawn") else "no result recorded"),
        "last_source": (result or {}).get("source"),
        "worker_can_try": cannot is None,
        "why_not": cannot,
        "case": case.get("case"),
    }


async def gap(db: AsyncIOMotorDatabase, run: UatRun) -> dict:
    """What `run` left uncovered, and which of it a hand worker may test.

    ``worker_case_ids`` is the list to hand a gap worker. ``open`` says
    whether the run takes gap results now (it awaits review).
    """
    view = await run_view(db, run)
    gaps = [g for g in (_gap_entry(c) for c in view["cases"]) if g is not None]
    return {
        "run_id": run.id, "ticket_key": run.ticket_key, "covered_keys": run.covered_keys,
        "status": run.status, "open": run.status in GAP_OPEN_STATUSES,
        "plan_id": run.plan_id, "plan_version": run.plan_version,
        "progress_key": run.progress_key, "evidence_dir": run.evidence_dir,
        "counts": view["counts"], "total_cases": len(view["cases"]),
        "covered": len(view["cases"]) - len(gaps),
        "gap": gaps,
        "worker_case_ids": [g["id"] for g in gaps if g["worker_can_try"]],
        "blocked_case_ids": [g["id"] for g in gaps if not g["worker_can_try"]],
    }


async def _refresh_counts(db, run: UatRun) -> dict[str, int]:
    """Recount the run after a late result, without rewriting the rest of it."""
    results = await uat_run_repository.results_for_run(db, run.id)
    latest = latest_by_case(results)
    skipped, unresolved = await _skips(db, run, latest)
    tally = counts(results, skipped, unresolved)
    await db[UatRun.__collection__].update_one(
        {"_id": run.id}, {"$set": {"counts": tally, "updated_at": utcnow()}})
    return tally


async def record_gap_result(db: AsyncIOMotorDatabase, run: UatRun, *, payload: dict,
                            worker: str | None = None) -> dict:
    """One gap worker result, written onto `run` as leg ``gap``.

    Idempotent on ``client_id``. Refused: a run not awaiting review, a case
    outside the run, a case the run already covered (``case_covered``) or one
    no worker can clear (``not_worker_fixable``), and the same evidence and
    reason rules as a dispatcher leg.
    """
    client_id = payload.get("client_id")
    if client_id:
        dup = await uat_run_repository.result_by_client_id(db, client_id)
        if dup is not None:
            return {"recorded": False, "duplicate": True, "result_id": dup.id}
    if run.status not in GAP_OPEN_STATUSES:
        raise RunRefused("not_awaiting_review",
                         f"run {run.id} is {run.status}; gap results go on a run awaiting review")
    case_id = payload.get("case_id")
    if case_id not in run.routing:
        raise RunRefused("unknown_case_id", f"{case_id!r} names no case in run {run.id}",
                         status=422, known=sorted(run.routing))
    current = await gap(db, run)
    entry = next((g for g in current["gap"] if g["id"] == case_id), None)
    if entry is None:
        raise RunRefused("case_covered",
                         f"run {run.id} already has a pass or failure for {case_id}; "
                         "a gap worker tests only uncovered cases",
                         worker_case_ids=current["worker_case_ids"])
    if not entry["worker_can_try"]:
        raise RunRefused("not_worker_fixable",
                         f"{case_id} is Not Run {entry['code']}: {entry['why_not']}",
                         worker_case_ids=current["worker_case_ids"])
    status, evidence, not_run = validate_result(payload)
    await check_backend_evidence(db, run, case_id, status, evidence)
    name = (worker or "").strip() or DEFAULT_WORKER
    actor = {"kind": "agent", "name": name, "leg": GAP_LEG, "run_id": run.id}
    try:
        row = await _record(
            db, run, case_id=case_id, status=status, actor=actor, source=GAP_SOURCE,
            not_run=not_run, evidence=evidence, leg=GAP_LEG, client_id=client_id,
            flaky=bool(payload.get("flaky")), attempts=int(payload.get("attempts") or 1),
            started_at=payload.get("started_at"), finished_at=payload.get("finished_at"),
            observed_environment=payload.get("observed_environment"),
            observed_build=payload.get("observed_build"),
            failure_group=payload.get("failure_group"),
        )
    except Exception as e:
        if client_id and type(e).__name__ == "DuplicateKeyError":
            dup = await uat_run_repository.result_by_client_id(db, client_id)
            return {"recorded": False, "duplicate": True, "result_id": dup.id if dup else None}
        raise
    tally = await _refresh_counts(db, run)
    return {"recorded": True, "duplicate": False, "result_id": row.id, "counts": tally}


def signed_off(run: UatRun) -> bool:
    """Whether a ticket sign-off closed this run's review (nothing for the bot to post)."""
    return bool((run.review or {}).get("signoff"))


async def close_for_signoff(db: AsyncIOMotorDatabase, *, ticket_key: str, outcome: str,
                            source: str = "pass-ticket", notes: str | None = None,
                            dry_run: bool = False) -> dict:
    """Close every run awaiting review on `ticket_key` because the ticket was signed off.

    The review is recorded as approved by the person this app acts for
    (``QA_ACTOR_EMAIL``), with ``review.signoff`` naming the source and the
    outcome; its agent results then count like any approved run's. Nothing is
    posted: the sign-off already wrote the QA note and moved the ticket.
    Runs still active (queued, running, waiting for a build) are listed, not
    touched. ``dry_run`` reports the same and writes nothing.
    """
    if outcome not in SIGNOFF_OUTCOMES:
        raise RunRefused("bad_outcome", f"outcome must be one of {', '.join(SIGNOFF_OUTCOMES)}",
                         status=422)
    source = (source or "").strip() or "pass-ticket"
    key = ticket_key.upper()
    runs = await runs_touching(db, key)
    from .uat_review import _plan_live

    actor = await case_result_repository.human_actor(db)
    closed, active = [], []
    for run in runs:
        if run.status in ("queued", "running", "waiting_for_build"):
            active.append({"run_id": run.id, "status": run.status})
            continue
        if run.status != "awaiting_review":
            continue
        view = await run_view(db, run)
        plan = await _plan_live(db, run)
        entry = {"run_id": run.id, "ticket_key": run.ticket_key, "plan_version": run.plan_version,
                 "plan_live": plan["live"], "counts": view["counts"]}
        closed.append(entry)
        if dry_run:
            continue
        now = utcnow().isoformat()
        run.review = {
            "decision": "approved", "actor": actor, "at": now, "next_step": None,
            "notes": (notes or "").strip() or None,
            "signoff": {"source": source, "outcome": outcome, "ticket_key": key,
                        "plan_live": plan["live"], "counts": view["counts"]},
        }
        run.status = "approved"
        run.status_reason = f"reviewed through {source} ({outcome})"
        run.tracker = {"outcome": SIGNOFF_TRACKER_OUTCOME, "posted_by": source, "posted_at": now}
        await uat_run_repository.save(db, run)
        await db[CaseResult.__collection__].update_many(
            {"run_id": run.id, "actor.kind": "agent"}, {"$set": {"review_approved": True}})
        logger.info("UAT run %s on %s closed as reviewed via %s (%s)", run.id, key, source, outcome)
    return {"ticket_key": key, "outcome": outcome, "source": source, "dry_run": dry_run,
            "reviewer": {k: actor.get(k) for k in ("kind", "name", "email")},
            "closed": closed, "left_active": active}
