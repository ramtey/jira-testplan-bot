"""UAT run routes: how a runner (through ``src/uat_mcp``) and the CLI reach runs.

The runner never writes to the tracker. A person approves results or explicitly
files a bug from the review panel; the runner has no tools for those routes.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field, StrictBool

from . import deploy_check
from .db.mongo import get_db
from .human_signoff import browser_attestation
from .models import TestedBy
from .repositories import uat_run_repository
from .config import settings
from .services import (
    results_slack, swarm_fix_brief, swarm_handoff, qa_router, uat_bug_drafts, uat_dispatch, uat_gap, uat_review, uat_runs,
    uat_video, walkthrough_audit,
)
from .services.uat_runs import RunRefused

logger = logging.getLogger(__name__)

router = APIRouter()


class StartRunRequest(BaseModel):
    ticket_key: str
    trigger: str = "command"
    dry_run: bool = False
    budget_usd: float | None = None
    # Another environment than UAT_TEST_ENV for this run ("staging").
    test_env: str | None = None


class CaseSubmission(BaseModel):
    case_id: str
    status: str
    not_run: dict[str, Any] | None = None
    evidence: list[dict[str, Any]] = []
    client_id: str | None = None
    observed_environment: str | None = None
    observed_build: str | None = None
    failure_group: str | None = Field(default=None, max_length=120)
    flaky: bool = False
    attempts: int = 1
    started_at: str | None = None
    finished_at: str | None = None


class RunnerResultRequest(CaseSubmission):
    attempt_id: str = Field(min_length=1)


class GapResultRequest(CaseSubmission):
    # Who tested it, as shown on the result ("qa-runner (gap)" when unset).
    worker: str | None = Field(default=None, max_length=80)
    # Proof for a wrong_build case: the build tested, {commit, source?, repo?}
    # or a list of them; the server checks it contains the fix (uat_gap).
    tested_build: dict[str, Any] | list[dict[str, Any]] | None = None
    # A backend effect the worker checked itself (n63): {source, query,
    # observed, observed_at}; uat_gap turns it into a backend_check item.
    backend_check: dict[str, Any] | None = None


class SignoffRequest(BaseModel):
    outcome: str  # pass | fail
    source: str = Field(default="pass-ticket", max_length=60)
    notes: str | None = None
    dry_run: bool = False


class LegInfo(BaseModel):
    attempt_id: str = Field(min_length=1)
    pid: int | None = None
    host: str | None = None
    model: str | None = None
    session_id: str | None = None
    exit_code: int | None = None
    detail: str | None = None
    cost_usd: float | None = None
    duration_s: float | None = None
    permission_denials: list[dict[str, Any]] = []
    budget_alert: str | None = None
    # The Not Run code for cases the runner never reached, when the CLI knows
    # why (dropped_time_cap after the wall-clock stop). Default run_aborted.
    missing_code: str | None = None
    # What the runner's transcript says about cases it never recorded (its
    # last message, its last output): the reason those cases are filled with.
    missing_detail: str | None = None
    # Shared-account guard (n35): fields checked before/after, fingerprints only.
    account_guard: dict[str, Any] | None = None


class CancelRequest(BaseModel):
    reason: str = "cancelled by a person"


class OverrideRequest(BaseModel):
    case_id: str
    status: str
    note: str | None = None
    not_run_code: str | None = None


class ReviewDecision(BaseModel):
    # A workflow action (pass-to-uat, fail-to-in-progress, fail-to-todo), or
    # None to leave the ticket where it is.
    next_step: str | None = None
    notes: str | None = None
    # The reviewer's explicit "proceed anyway" over a deploy-check warning
    # (deploy_unconfirmed), and why. Recorded with who and when.
    proceed_anyway: bool = False
    proceed_reason: str | None = None


class ApproveRequest(ReviewDecision):
    human_tested: StrictBool = False
    human_tested_by: TestedBy = None
    human_tested_by_account_id: str | None = Field(default=None, max_length=128)


class FileBugRequest(BaseModel):
    confirmed: bool
    reviewed_candidates: list[str]


def _refused(e: RunRefused) -> HTTPException:
    return HTTPException(status_code=e.status, detail={"error": e.code, "message": e.message, **e.extra})


async def _run(db, run_id: int):
    run = await uat_run_repository.get(db, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail={"error": "run_not_found", "message": f"no run {run_id}"})
    return run


@router.post("/uat-runs")
async def start_run(request: StartRunRequest):
    """Pin a run to the ticket's live plan and route its cases to legs."""
    db = get_db()
    try:
        run = await uat_runs.start_run(db, ticket_key=request.ticket_key, trigger=request.trigger,
                                       dry_run=request.dry_run, budget_usd=request.budget_usd,
                                       test_env=request.test_env)
    except RunRefused as e:
        raise _refused(e)
    return await uat_runs.run_view(db, run)


@router.get("/uat-runs/{run_id}")
async def get_run(run_id: int, leg: str | None = None):
    db = get_db()
    run = await _run(db, run_id)
    if leg is not None and leg not in run.legs:
        raise HTTPException(status_code=422, detail={"error": "unknown_leg", "message": f"no leg {leg!r}"})
    return await uat_runs.run_view(db, run, leg=leg)


@router.get("/tickets/{ticket_key}/uat-runs")
async def runs_for_ticket(ticket_key: str):
    db = get_db()
    runs = await uat_run_repository.list_for_ticket(db, ticket_key=ticket_key)
    return {"ticket_key": ticket_key.upper(), "runs": [
        {"run_id": r.id, "status": r.status, "status_reason": r.status_reason,
         "plan_id": r.plan_id, "plan_version": r.plan_version, "counts": r.counts,
         "cost_usd": r.cost_usd, "dry_run": r.dry_run,
         "created_at": r.created_at.isoformat() if r.created_at else None,
         "finished_at": r.finished_at.isoformat() if r.finished_at else None,
         "tracker_outcome": (r.tracker or {}).get("outcome")}
        for r in runs]}


@router.get("/uat-runs/{run_id}/gap")
async def run_gap(run_id: int):
    """The cases this run left uncovered; ``worker_case_ids`` is what a gap worker tests."""
    db = get_db()
    return await uat_gap.gap(db, await _run(db, run_id))


@router.get("/tickets/{ticket_key}/uat-gap")
async def ticket_gap(ticket_key: str):
    """The gap of the ticket's run awaiting review (else its newest run).

    A run recorded on another ticket (the ticket is a member of a group plan)
    comes with ``group_member`` {plan_id, host_key, message} and ``message``
    "<KEY> is a group member of plan <ID> hosted by <HOST_KEY>" (n73).
    """
    db = get_db()
    run = await uat_gap.run_for_gap(db, ticket_key)
    if run is None:
        raise HTTPException(status_code=404, detail={
            "error": "no_run", "message": f"no UAT run for {ticket_key.upper()}"})
    return await uat_gap.gap(db, run, ticket_key=ticket_key)


@router.post("/uat-runs/{run_id}/gap/results")
async def record_gap_result(run_id: int, request: GapResultRequest):
    """A gap worker's result for an uncovered case, written onto this run (leg ``gap``)."""
    db = get_db()
    run = await _run(db, run_id)
    payload = request.model_dump()
    worker = payload.pop("worker", None)
    try:
        return await uat_gap.record_gap_result(db, run, payload=payload, worker=worker)
    except RunRefused as e:
        raise _refused(e)


@router.post("/tickets/{ticket_key}/uat-runs/signoff")
async def signoff(ticket_key: str, request: SignoffRequest):
    """The ticket was passed or failed (pass-ticket): close its run awaiting review
    as reviewed, without posting. ``dry_run`` writes nothing."""
    db = get_db()
    try:
        return await uat_gap.close_for_signoff(db, ticket_key=ticket_key, outcome=request.outcome,
                                               source=request.source, notes=request.notes,
                                               dry_run=request.dry_run)
    except RunRefused as e:
        raise _refused(e)


@router.get("/tickets/{ticket_key}/deploy-check")
async def ticket_deploy_check(ticket_key: str, step: str = "uat", envs: str | None = None):
    """Whether each repo's fix is on the environment a sign-off depends on.

    ``step`` is ``uat`` (``envs``: the Pass to UAT form's chips, comma
    separated; default UAT_TEST_ENV) or ``release`` (staging or prod). Always
    a fresh read; a failed read answers 200 with status ``unconfirmed``.
    """
    if step not in deploy_check.STEPS:
        raise HTTPException(status_code=422, detail=f"step must be one of {', '.join(deploy_check.STEPS)}")
    env_list = [e.strip() for e in (envs or "").split(",") if e.strip()]
    return await deploy_check.check(ticket_key, step, env_list)


class HandoffAction(BaseModel):
    # Sending (or marking sent) needs this set by the person who clicked.
    confirm: bool = False
    note: str | None = None
    # results-received only: Swarm's verdicts, [{case_id, status, note?}].
    # Recorded as Swarm's case results; needs confirm.
    results: list[dict[str, Any]] | None = None


@router.get("/tickets/{ticket_key}/test-route")
async def ticket_test_route(ticket_key: str):
    """Who tests this ticket (qa_router) and its Swarm handoff, if any."""
    db = get_db()
    doc = await qa_router.latest_for_ticket(db, ticket_key)
    found = await uat_runs._live_run_plan(db, ticket_key.upper())
    return swarm_handoff.view(doc, live_plan_id=found[1].id if found else None)


@router.get("/tickets/{ticket_key}/swarm-fix-brief")
async def ticket_swarm_fix_brief(ticket_key: str, run: int | None = None, case: str | None = None,
                                 diff: bool = True):
    """The Swarm fix brief for each failed case (c5). Dry run: builds and
    returns the drafts, writes nothing and sends nothing; the CLI saves them."""
    db = get_db()
    try:
        built = await swarm_fix_brief.briefs(db, ticket_key, run_id=run, case_id=case, with_diff=diff)
    except swarm_fix_brief.BriefRefused as e:
        raise HTTPException(status_code=e.status, detail={"error": e.code, "message": e.message})
    return {"ticket_key": ticket_key.upper(), "dry_run": True, "send": "disabled", "briefs": [
        {"brief": b["json"], "markdown": b["markdown"], "dm_text": b["dm_text"], "file_name": b["file_name"],
         "before_send": b["before_send"]} for b in built]}


@router.get("/tickets/{ticket_key}/test-route/handoff.json")
async def ticket_handoff_json(ticket_key: str):
    db = get_db()
    doc = await qa_router.latest_for_ticket(db, ticket_key)
    h = (doc or {}).get("handoff") or {}
    if not h.get("json"):
        raise HTTPException(status_code=404, detail={"error": "no_handoff", "message": "no handoff JSON"})
    swarm_handoff.guard_annotations(h)
    return JSONResponse(h["json"], headers={
        "Content-Disposition": f'attachment; filename="{h.get("file_name") or "handoff.json"}"'})


@router.post("/tickets/{ticket_key}/test-route/handoff/{action}")
async def ticket_handoff_action(ticket_key: str, action: str, request: HandoffAction):
    """send (posts to Slack; needs confirm), mark-sent (needs confirm),
    results-received, run-locally, recheck. Nothing here moves the ticket."""
    db = get_db()
    if action == "send":
        doc = await swarm_handoff.send(db, ticket_key, confirm=request.confirm)
    elif action == "mark-sent":
        doc = await swarm_handoff.mark_sent(db, ticket_key, confirm=request.confirm, note=request.note)
    elif action == "results-received":
        doc = await swarm_handoff.results_received(db, ticket_key, results=request.results,
                                                   confirm=request.confirm)
    elif action == "run-locally":
        doc = await swarm_handoff.run_locally(db, ticket_key)
    elif action == "recheck":
        doc = await swarm_handoff.recheck(db, ticket_key)
    else:
        raise HTTPException(status_code=404, detail={"error": "unknown_action", "message": action})
    found = await uat_runs._live_run_plan(db, ticket_key.upper())
    return swarm_handoff.view(doc, live_plan_id=found[1].id if found else None)


class ResultsMessageAction(BaseModel):
    # Marking posted (or posting) needs this set by the person who clicked.
    confirm: bool = False
    # Where it was posted by hand: a Slack message link, so a later update
    # can thread under it. Optional.
    permalink: str | None = None


@router.get("/tickets/{ticket_key}/results-slack")
async def ticket_results_message(ticket_key: str):
    """The team-channel results message for this ticket's latest sign-off (N3)."""
    return await results_slack.view(get_db(), ticket_key)


@router.post("/tickets/{ticket_key}/results-slack/{entry_id}/{action}")
async def ticket_results_message_action(ticket_key: str, entry_id: str, action: str,
                                        request: ResultsMessageAction):
    """mark-posted (needs confirm) or post (post mode only; needs confirm).
    Nothing here touches Jira, and nothing is ever sent as a DM."""
    db = get_db()
    if not entry_id.upper().startswith(f"{ticket_key.upper()}:"):
        raise HTTPException(status_code=404, detail={"error": "no_entry", "message": entry_id})
    if action == "mark-posted":
        await results_slack.mark_posted(db, entry_id, confirm=request.confirm, permalink=request.permalink)
    elif action == "post":
        if not request.confirm:
            raise HTTPException(status_code=422, detail={"error": "confirm_required",
                                                         "message": "posting needs an explicit confirmation"})
        await results_slack.post_entry(db, entry_id)
    else:
        raise HTTPException(status_code=404, detail={"error": "unknown_action", "message": action})
    return await results_slack.view(db, ticket_key)


@router.get("/uat-runs/{run_id}/review")
async def get_review(run_id: int):
    """The run as the review panel shows it; also the formatter's input."""
    db = get_db()
    return await uat_review.review_view(db, await _run(db, run_id))


@router.get("/uat-runs/{run_id}/walkthrough")
async def run_walkthrough(run_id: int):
    run = await _run(get_db(), run_id)
    if not uat_video.sources(run.evidence_dir):
        raise HTTPException(status_code=404, detail="This run has no walkthrough recording.")
    try:
        video = await uat_video.prepare(run.evidence_dir)
    except (uat_video.VideoError, OSError):
        logger.exception("Could not prepare walkthrough for UAT run %s", run_id)
        raise HTTPException(status_code=503, detail="Could not prepare this run's walkthrough.")
    return FileResponse(video, media_type="video/mp4", filename=video.name,
                        content_disposition_type="inline")


@router.get("/uat-runs/{run_id}/bug-drafts/{result_id}/evidence/{index}")
async def draft_evidence(run_id: int, result_id: int, index: int):
    db = get_db()
    run = await _run(db, run_id)
    result = next((r for r in await uat_run_repository.results_for_run(db, run_id)
                   if r.id == result_id and r.status == "failed"), None)
    if result and 0 <= index < len(result.evidence):
        path = uat_bug_drafts.evidence_file(run.evidence_dir, str(result.evidence[index].get("ref") or ""))
        if path:
            return FileResponse(path, media_type=uat_bug_drafts.evidence_type(path),
                                headers={"X-Content-Type-Options": "nosniff"})
    raise HTTPException(status_code=404, detail="No such evidence file in this run.")


@router.post("/uat-runs/{run_id}/bug-drafts/{result_id}/file")
async def file_bug(run_id: int, result_id: int, request: FileBugRequest):
    if not request.confirmed:
        raise HTTPException(status_code=422, detail="Confirm filing this specific bug in Jira.")
    db = get_db()
    run = await _run(db, run_id)
    try:
        await uat_bug_drafts.file_bug(db, run, result_id, reviewed_candidates=request.reviewed_candidates)
    except RunRefused as e:
        raise _refused(e)
    return await uat_review.review_view(db, await _run(db, run_id))


@router.post("/uat-runs/{run_id}/review/results")
async def record_override(run_id: int, request: OverrideRequest):
    """The reviewer's own result for one case, recorded with them as actor."""
    db = get_db()
    run = await _run(db, run_id)
    try:
        await uat_review.record_override(db, run, case_id=request.case_id, status=request.status,
                                         note=request.note, not_run_code=request.not_run_code)
    except RunRefused as e:
        raise _refused(e)
    return await uat_review.review_view(db, run)


@router.post("/uat-runs/{run_id}/approve")
async def approve(run_id: int, request: ApproveRequest, http_request: Request):
    """Approve & post. Calling it again resumes a post that stopped partway.

    Returns 200 with ``tracker.outcome`` naming the step that failed, rather
    than an error, once the approval itself is recorded: the decision stands
    and the panel offers a retry.
    """
    attestation = browser_attestation(
        http_request, request.human_tested, source="uat-review",
        by=request.human_tested_by, by_account_id=request.human_tested_by_account_id)
    db = get_db()
    run = await _run(db, run_id)
    try:
        run = await uat_review.approve(db, run, next_step=request.next_step, notes=request.notes,
                                       proceed_anyway=request.proceed_anyway,
                                       proceed_reason=request.proceed_reason, attestation=attestation)
    except RunRefused as e:
        raise _refused(e)
    return await uat_review.review_view(db, run)


@router.post("/uat-runs/{run_id}/repost")
async def repost(run_id: int):
    """Re-post an approved run: re-make its video and edit its comment in place."""
    db = get_db()
    run = await _run(db, run_id)
    try:
        run = await uat_review.repost(db, run)
    except RunRefused as e:
        raise _refused(e)
    return await uat_review.review_view(db, run)


@router.post("/uat-runs/{run_id}/reject")
async def reject(run_id: int, request: ReviewDecision):
    """Close the run without posting; its agent results never count."""
    db = get_db()
    run = await _run(db, run_id)
    try:
        run = await uat_review.reject(db, run, notes=request.notes)
    except RunRefused as e:
        raise _refused(e)
    return await uat_review.review_view(db, run)


@router.post("/uat-runs/{run_id}/legs/{leg}/results")
async def record_result(run_id: int, leg: str, request: RunnerResultRequest):
    """One runner result. A pass or failure without evidence, or a Not Run
    without a reason code and detail, is a 422 and nothing is written."""
    db = get_db()
    run = await _run(db, run_id)
    try:
        return await uat_runs.record_result(db, run, leg=leg, payload=request.model_dump())
    except RunRefused as e:
        raise _refused(e)


@router.get("/uat-runs/{run_id}/continue")
async def should_continue(run_id: int):
    db = get_db()
    run = await _run(db, run_id)
    return await uat_runs.should_continue(db, run)


@router.post("/uat-runs/{run_id}/cancel")
async def cancel(run_id: int, request: CancelRequest):
    db = get_db()
    run = await _run(db, run_id)
    try:
        run = await uat_runs.cancel(db, run, reason=request.reason)
    except RunRefused as e:
        raise _refused(e)
    return {"run_id": run.id, "status": run.status, "status_reason": run.status_reason}


@router.post("/uat-runs/{run_id}/legs/{leg}/start")
async def start_leg(run_id: int, leg: str, request: LegInfo):
    db = get_db()
    run = await _run(db, run_id)
    try:
        await uat_runs.start_leg(db, run, leg, request.model_dump())
    except RunRefused as e:
        raise _refused(e)
    return {"run_id": run_id, "leg": leg, "status": "running"}


@router.post("/uat-runs/{run_id}/legs/{leg}/finalize")
async def finalize_leg(run_id: int, leg: str, request: LegInfo, background_tasks: BackgroundTasks):
    """Close a leg after its runner exits. Every case it owed gets a result."""
    db = get_db()
    run = await _run(db, run_id)
    try:
        run = await uat_runs.finalize_leg(db, run, leg, request.model_dump())
    except RunRefused as e:
        raise _refused(e)
    if run.status == "awaiting_review" and uat_video.sources(run.evidence_dir):
        background_tasks.add_task(uat_video.prepare_for_review, run.id, run.evidence_dir)
    return await uat_runs.run_view(db, run)


# ---------------------------------------------------------------------------
# Dispatcher (`testplan uat-dispatch`)
# ---------------------------------------------------------------------------


class QueueRequest(BaseModel):
    ticket_key: str
    trigger: str = "command"
    ticket_status: str | None = None


class ClaimRequest(BaseModel):
    holder: str
    host: str | None = None
    pid: int | None = None


class HeartbeatRequest(BaseModel):
    outcome: str
    run_id: int | None = None
    error: str | None = None


@router.post("/uat-runs/queue")
async def queue_run(request: QueueRequest):
    """Queue a run of the ticket's live plan for the dispatcher (a DB write).

    ``queued: false`` when this plan already has a run.
    """
    db = get_db()
    try:
        run = await uat_runs.queue_run(db, ticket_key=request.ticket_key, trigger=request.trigger,
                                       ticket_status=request.ticket_status,
                                       budget_usd=settings.uat_run_budget_usd)
    except RunRefused as e:
        raise _refused(e)
    return {"queued": run is not None, "run_id": run.id if run else None}


@router.post("/uat-dispatch/claim")
async def dispatch_claim(request: ClaimRequest):
    """One due run, routed and leased to the caller, plus what this tick decided."""
    db = get_db()
    out = await uat_dispatch.claim(db, holder=request.model_dump())
    if out["claimed"] is not None:
        out["run"] = await uat_runs.run_view(db, await uat_run_repository.get(db, out["claimed"]))
    return out


class ReleaseRequest(BaseModel):
    generation: str = Field(min_length=1)


@router.post("/uat-dispatch/release/{run_id}")
async def dispatch_release(run_id: int, request: ReleaseRequest):
    return {"released": await uat_dispatch.release(get_db(), run_id, generation=request.generation)}


@router.post("/uat-runs/{run_id}/alerts/{kind}")
async def alert_once(run_id: int, kind: str):
    """Whether `kind` is new for this run (the caller alerts only then)."""
    db = get_db()
    await _run(db, run_id)
    return {"new": await uat_dispatch.alert_once(db, run_id, kind)}


@router.post("/uat-dispatch/heartbeat")
async def dispatch_heartbeat(request: HeartbeatRequest):
    db = get_db()
    await uat_dispatch.record_heartbeat(db, outcome=request.outcome, run_id=request.run_id,
                                        error=request.error)
    return {"cost_today_usd": await uat_dispatch.cost_today(db),
            "daily_budget_usd": settings.uat_daily_budget_usd}


@router.post("/uat-dispatch/walkthrough-audit")
async def walkthrough_audit_run():
    """Find tickets in Ready for UAT with no walkthrough video and no reason.

    Reads Jira only. The dispatcher calls it every half hour and alerts on new
    tickets; the result is kept for ``/health/uat``.
    """
    return {"tickets": await walkthrough_audit.run_and_store(get_db())}


@router.get("/integ-waits")
async def integ_wait_summary(since: str | None = None, until: str | None = None):
    """h4's numbers, re-runnable: tickets entering testing, waits for a fix to
    reach integ (hours, from the In Testing move), and repos whose integ
    build could not be read. ``since`` / ``until``: ``YYYY-MM-DD`` (UTC)."""
    from datetime import datetime, timezone

    from .services import integ_waits

    def day(v: str | None, name: str):
        if not v:
            return None
        try:
            return datetime.strptime(v, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            raise HTTPException(status_code=422, detail=f"{name} must be YYYY-MM-DD")

    s = await integ_waits.summary(get_db(), since=day(since, "since"), until=day(until, "until"))
    return {**s, "text": integ_waits.render(s)}


@router.get("/health/uat")
async def uat_health():
    """Dispatcher liveness and the runs waiting on a person. 503 if unreadable."""
    try:
        return await uat_dispatch.health(get_db())
    except Exception:
        logger.exception("health: uat dispatcher status unreadable")
        raise HTTPException(status_code=503, detail="UAT dispatcher status unavailable")
