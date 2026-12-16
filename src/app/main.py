import asyncio
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import asdict

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Query, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware

from .attachment_types import (
    ALLOWED_ATTACHMENT_LABEL,
    MAX_ATTACHMENT_BYTES,
    resolve_attachment_mime,
)
from .bug_lens_routes import router as bug_lens_router
from .escaped_bugs_routes import router as escaped_bugs_router
from .smoke_flakes_routes import router as smoke_flakes_router
from .config import settings
from .db import crud
from .db.models.run import Run as RunModel
from .db.models.ticket_hold import HOLD_REASONS
from .db.mongo import ensure_indexes, get_db
from .jira_client import (
    JiraAuthError,
    JiraClient,
    JiraConnectionError,
    JiraContentLimitError,
    JiraNotFoundError,
    PlanCommentKind,
    plan_version_note,
)
from .llm_client import LLMError, get_llm_client
from .models import (
    AdoptPlanRequest,
    CaseResultRequest,
    GenerateTestPlanRequest,
    MarkCarryOverRequest,
    MultiTicketGenerateRequest,
    PostCommentRequest,
    PostPlanRequest,
    TestPlanProgressUpdateRequest,
    TicketHoldRequest,
    WalkthroughUpdateRequest,
)
from .repositories import (
    case_result_repository,
    plan_repository,
    test_plan_progress_repository,
    ticket_hold_repository,
    walkthrough_repository,
)
from .runs_routes import router as runs_router
from .services import auto_post, plan_adoption, plan_posting, plan_service, post_recheck
from .services import mark_carryover
from .services import progress_key as progress_key_service
from .services.plan_service import NonTestableIssueError, SourceLookupUnavailableError
from .services.test_plan_generator import (
    classify_deliverable,
    compute_ac_coverage,
    derive_context_flags,
    flatten_cases_for_persistence,
    normalize_grounding_warnings,
    run_code_grounding_critic,
    run_fix_scope_critic,
    run_grounding_critic,
    run_surface_mismatch_critic,
)
from .token_service import token_health_service
from . import uat_readiness
from . import video_walkthrough
from .uat_routes import router as uat_router
from .workflow_routes import router as workflow_router

# Backward-compat aliases — tests import these underscored names from
# src.app.main. The canonical home is services.test_plan_generator.
_derive_context_flags = derive_context_flags
_normalize_grounding_warnings = normalize_grounding_warnings
_compute_ac_coverage = compute_ac_coverage
_run_grounding_critic = run_grounding_critic
_run_code_grounding_critic = run_code_grounding_critic
_run_fix_scope_critic = run_fix_scope_critic
_classify_deliverable = classify_deliverable
_run_surface_mismatch_critic = run_surface_mismatch_critic
_flatten_cases_for_persistence = flatten_cases_for_persistence


logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """Create the collection indexes on boot.

    This is what replaces `alembic upgrade head`. Mongo creates collections
    lazily on first write, so there is no schema to migrate — but the unique
    indexes on ticket_key/progress_key are load-bearing: several repositories
    upsert on the assumption that at most one document matches. Index creation
    is idempotent, so re-running on every boot is free.
    """
    # launchd captures stderr in the backend log. Keep dependency loggers at
    # the root's WARNING level while giving the app its own threshold.
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger(__package__).setLevel(settings.log_level)
    try:
        await ensure_indexes()
    except Exception:
        # A bad URI or an unreachable cluster should surface on the first real
        # request with a clear driver error, not abort startup — the frontend
        # and the Jira-only routes still work without the database.
        logger.exception("Mongo index setup failed; continuing without it")
    yield


app = FastAPI(title="Jira Test Plan Bot", version="0.1.0", lifespan=lifespan)
app.include_router(bug_lens_router)
app.include_router(runs_router)
app.include_router(workflow_router)
app.include_router(uat_router)
app.include_router(escaped_bugs_router)
app.include_router(smoke_flakes_router)

# Configure CORS for frontend communication
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.frontend_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# A health check that cannot fail reports nothing. This one had been
# `return {"status": "ok"}` — a literal — so on 2026-09-18 it answered "ok"
# while Atlas was unreachable and every database-backed route was returning
# 503. Same shape as the Figma check that passed through a spent quota:
# the endpoint whose whole job is to report a failure was the one hiding it.
_HEALTH_PING_TIMEOUT_SECONDS = 3.0


@app.get("/health")
async def health(response: Response):
    """Liveness plus a real database round-trip.

    Returns 503 when Mongo cannot be reached, because every route that
    matters is dead in that state and a 200 here would send a caller
    looking for the problem somewhere else. The ping is bounded well under
    the client's own 10s server-selection timeout: a health check that
    hangs for ten seconds is its own kind of failure, and an unreachable
    cluster should be *reported* quickly, not waited out.
    """
    database: dict[str, str] = {"status": "ok"}
    try:
        await asyncio.wait_for(
            get_db().command("ping"), timeout=_HEALTH_PING_TIMEOUT_SECONDS
        )
    except TimeoutError:
        database = {
            "status": "unreachable",
            "error": f"ping exceeded {_HEALTH_PING_TIMEOUT_SECONDS:g}s",
        }
    except Exception as e:
        # Includes the case where the client cannot even be constructed —
        # a missing MONGODB_URI is as fatal to the app as a dead cluster.
        database = {"status": "unreachable", "error": f"{type(e).__name__}: {e}"[:300]}

    if database["status"] != "ok":
        response.status_code = 503
        logger.warning("health: database unreachable — %s", database["error"])
        return {"status": "degraded", "database": database}

    return {"status": "ok", "database": database}


# A sweep is "late" after this many missed intervals. One missed sweep is a
# laptop waking up or a slow Jira; three is a job that is not running.
WATCHER_LATE_INTERVALS = 3


@app.get("/health/watcher")
async def check_watcher():
    """When the queue watcher last swept, and whether that is too long ago.

    `state` is one of:
    - "never": no sweep has ever been recorded. A team that does not run the
      watcher sees nothing, rather than an alarm about a job it never set up.
    - "ok": swept within WATCHER_LATE_INTERVALS intervals and read Jira fine.
    - "error": swept recently but could not read the queue.
    - "late": the last sweep is older than that. Plans for Ready to Test
      tickets and board-drag auto-posts have stopped.
    - "paused": outside WATCH_ACTIVE_DAYS / WATCH_ACTIVE_HOURS, by design.

    A store that cannot be read is a 503, never "never" or "ok".
    """
    from . import watch_schedule
    from .repositories import watcher_heartbeat_repository

    try:
        beat = await watcher_heartbeat_repository.get(get_db())
    except Exception:
        logger.exception("health: watcher heartbeat unreadable")
        raise HTTPException(status_code=503, detail="Watcher status unavailable")
    if beat is None or beat.get("at") is None:
        return {"state": "never", "last_sweep_at": None}

    # One reading of the clock for every comparison below.
    now = watch_schedule.current_time()
    try:
        opened = watch_schedule.window_start(now)
        active = watch_schedule.is_active(now)
    except watch_schedule.ScheduleError as e:
        return {"state": "error", "last_sweep_at": beat["at"].isoformat(),
                "queue_error": f"bad watcher schedule: {e}"}

    interval = int(beat.get("interval_seconds") or settings.watch_interval_seconds)
    age = (now - beat["at"]).total_seconds()
    # Lateness counts from when the watcher was last due: the last sweep, or
    # the moment today's window opened if that is later. Without the second,
    # 07:01 on a Monday would read "stopped 61h ago".
    due_since = max(beat["at"], opened) if opened else beat["at"]
    if not active:
        state = "paused"
    elif (now - due_since).total_seconds() > interval * WATCHER_LATE_INTERVALS:
        state = "late"
    elif beat.get("queue_error"):
        state = "error"
    else:
        state = "ok"
    return {
        "state": state,
        "last_sweep_at": beat["at"].isoformat(),
        "minutes_since": int(age // 60),
        "interval_seconds": interval,
        "queue_error": beat.get("queue_error"),
        "generated": beat.get("generated", 0),
        "posted": beat.get("posted", 0),
        "failed": beat.get("failed", 0),
    }


@app.get("/health/tokens")
async def check_tokens():
    """
    Check health status of all API tokens.

    Returns detailed status for:
    - Jira API Token (required)
    - GitHub Personal Access Token (optional)
    - Anthropic/Claude API Key (required when using Claude provider)

    Each token status includes:
    - service_name: Name of the service
    - is_valid: Whether the token is valid
    - is_required: Whether this service is required
    - error_type: Type of error if invalid (expired, invalid, missing, etc.)
    - error_message: Detailed error message
    - help_url: URL for generating/managing the token
    - last_checked: Timestamp of the check
    """
    token_statuses = await token_health_service.validate_all_tokens()

    # Convert to dict for JSON response
    services = []
    for status in token_statuses:
        services.append({
            "service_name": status.service_name,
            "is_valid": status.is_valid,
            "is_required": status.is_required,
            "error_type": status.error_type.value if status.error_type else None,
            "error_message": status.error_message,
            "help_url": status.help_url,
            "last_checked": status.last_checked.isoformat() if status.last_checked else None,
            "details": status.details,
        })

    return {
        "services": services,
        "overall_health": all(
            s.is_valid or not s.is_required for s in token_statuses
        ),  # Overall health is OK if all required services are valid
    }


@app.get("/config")
def get_config():
    """Get public configuration for frontend (Jira base URL for ticket links)."""
    from .config import settings

    return {
        "jira_base_url": settings.jira_url,
        "workflow_project_prefixes": settings.workflow_project_prefixes,
        "human_tested_label": settings.human_tested_label,
        "human_tested_by": settings.human_tested_by,
    }


async def _safe_account_id_for(jira: JiraClient):
    """Best-effort /myself lookup used by both /issue/{key} and /issue/{key}/basic."""
    try:
        return await jira.get_my_account_id()
    except Exception:
        return None


@app.get("/issue/{issue_key}/basic")
async def get_issue_basic(issue_key: str):
    """
    Fast progressive-load endpoint: returns the ticket's base data (description,
    labels, status, assignee, story points, attachments, description-quality
    gaps) without waiting on network-heavy enrichment (dev status API, comments,
    Figma, parent, children, linked issues, bounce history). The response shape
    matches /issue/{key} — enrichment-derived fields are explicitly null so the
    frontend can render "loading" placeholders for those sections and swap them
    in when the full /issue/{key} response lands.
    """
    jira = JiraClient()
    try:
        issue, current_user_account_id = await asyncio.gather(
            jira.get_issue_basic(issue_key),
            _safe_account_id_for(jira),
        )
        attachments_list = (
            [asdict(a) for a in issue.attachments] if issue.attachments else None
        )
        return {
            "key": issue.key,
            "summary": issue.summary,
            "description": issue.description,
            "labels": issue.labels,
            "issue_type": issue.issue_type,
            "assignee": issue.assignee,
            "assignee_account_id": issue.assignee_account_id,
            "assignee_history": issue.assignee_history,
            "assignee_history_account_ids": issue.assignee_history_account_ids,
            "current_user_account_id": current_user_account_id,
            "description_quality": {
                "has_description": issue.description_analysis.has_description,
                "gaps": issue.description_analysis.gaps,
                "char_count": issue.description_analysis.char_count,
                "word_count": issue.description_analysis.word_count,
            },
            # Enrichment fields — the full /issue/{key} response will fill these in.
            "development_info": None,
            "attachments": attachments_list,
            "comments": None,
            "parent": None,
            "children": None,
            "linked_issues": None,
            "status": issue.status,
            "status_category": issue.status_category,
            "bounce_history": None,
            "story_points": issue.story_points,
            # Marker so the frontend can distinguish a partial ticket from a
            # full one (e.g. show a subtle "loading enrichment" indicator).
            "is_partial": True,
        }
    except JiraNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except JiraAuthError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    except JiraConnectionError as e:
        raise HTTPException(status_code=502, detail=str(e))


@app.get("/issue/{issue_key}")
async def get_issue(issue_key: str):
    jira = JiraClient()
    try:
        issue, current_user_account_id = await asyncio.gather(
            jira.get_issue(issue_key),
            _safe_account_id_for(jira),
        )

        # Serialization lives in plan_service so a server-side generate can
        # rebuild this exact payload without a browser round-trip.
        return {
            **plan_service.serialize_issue(issue),
            "current_user_account_id": current_user_account_id,
        }

    except JiraNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except JiraAuthError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    except JiraConnectionError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except (TypeError, ValueError, AttributeError) as e:
        # Handle serialization errors (asdict() failures, malformed dataclasses, etc.)
        import logging
        logging.error(f"Serialization error for issue {issue_key}: {type(e).__name__}: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to serialize issue data: {type(e).__name__}"
        )
    except Exception as e:
        # Catch-all for unexpected errors
        import logging
        logging.error(f"Unexpected error fetching issue {issue_key}: {type(e).__name__}: {e}")
        raise HTTPException(
            status_code=500,
            detail="An unexpected error occurred while fetching the issue"
        )


@app.get("/issue/{epic_key}/children")
async def get_epic_children(epic_key: str):
    """List child tickets under an Epic.

    Returns lightweight rows (key, summary, issue_type, status) so the UI can
    render an inline list with per-row Generate/Analyze actions.
    """
    jira = JiraClient()
    try:
        children = await jira.search_epic_children(epic_key)
        return {"children": [asdict(child) for child in children]}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except JiraAuthError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    except JiraConnectionError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        import logging
        logging.error(f"Unexpected error fetching children for {epic_key}: {type(e).__name__}: {e}")
        raise HTTPException(
            status_code=500,
            detail="An unexpected error occurred while fetching Epic children",
        )


@app.get("/jira/projects")
async def list_jira_projects(active_within_days: int | None = None):
    """List Jira projects accessible to the configured account.

    Optional `active_within_days` runs a JQL sweep for issues updated within
    that window and returns the distinct project keys alongside the full
    list, so the sidebar can filter to recently active projects while
    keeping the full set one toggle away.
    """
    jira = JiraClient()
    try:
        projects_task = jira.list_projects()
        if active_within_days and active_within_days > 0:
            active_task = jira.list_active_project_keys(days=active_within_days)
            projects, active_keys = await asyncio.gather(projects_task, active_task)
        else:
            projects = await projects_task
            active_keys = None
        return {"projects": projects, "active_keys": active_keys}
    except JiraAuthError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    except JiraConnectionError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        import logging
        logging.error(f"Unexpected error listing projects: {type(e).__name__}: {e}")
        raise HTTPException(
            status_code=500,
            detail="An unexpected error occurred while listing projects",
        )


@app.get("/jira/projects/{project_key}/statuses")
async def list_jira_project_statuses(project_key: str):
    """List the unique status columns available for a project."""
    jira = JiraClient()
    try:
        statuses = await jira.list_project_statuses(project_key)
        return {"statuses": statuses}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except JiraNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except JiraAuthError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    except JiraConnectionError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        import logging
        logging.error(f"Unexpected error listing statuses for {project_key}: {type(e).__name__}: {e}")
        raise HTTPException(
            status_code=500,
            detail="An unexpected error occurred while listing project statuses",
        )


@app.get("/jira/projects/{project_key}/status-counts")
async def list_jira_project_status_counts(
    project_key: str, statuses: list[str] = Query(default_factory=list)
):
    """Return approximate issue counts per status name for a project.

    Approximate counts are cheap (one Lucene-index call per status, in
    parallel) and only power sidebar badges — the exact count isn't
    load-bearing anywhere.
    """
    jira = JiraClient()
    try:
        counts = await jira.count_project_issues_by_status(project_key, statuses)
        return {"counts": counts}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except JiraAuthError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    except JiraConnectionError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        import logging
        logging.error(
            f"Unexpected error counting statuses for {project_key}: "
            f"{type(e).__name__}: {e}"
        )
        raise HTTPException(
            status_code=500,
            detail="An unexpected error occurred while counting project statuses",
        )


@app.get("/jira/projects/{project_key}/issues")
async def list_jira_project_issues(project_key: str, status: str):
    """List issues in a project filtered by status name."""
    if not status or not status.strip():
        raise HTTPException(status_code=400, detail="status query param is required")
    jira = JiraClient()
    try:
        issues = await jira.search_project_issues(project_key, status.strip())
        return {"issues": [asdict(issue) for issue in issues]}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except JiraAuthError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    except JiraConnectionError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except Exception as e:
        import logging
        logging.error(
            f"Unexpected error searching issues for {project_key} status={status}: {type(e).__name__}: {e}"
        )
        raise HTTPException(
            status_code=500,
            detail="An unexpected error occurred while searching issues",
        )


@app.post("/issue/{issue_key}/summarize")
async def summarize_issue(issue_key: str, request: dict):
    """Generate a plain-language summary of a ticket for quick tester context."""
    summary = request.get("summary", "")
    description = request.get("description")
    if not summary:
        raise HTTPException(status_code=400, detail="summary is required")
    try:
        llm = get_llm_client()
        text = await llm.summarize_ticket(summary=summary, description=description)
        return {"summary": text}
    except LLMError as e:
        raise HTTPException(status_code=503, detail=str(e))


@app.post("/bounce/summarize")
async def summarize_bounce(request: dict):
    """Extract a one-sentence headline explaining why a ticket bounced back.

    Expects `{"from_status", "to_status", "reason"}` and returns
    `{"headline": str | null}`. Returns `null` when the picked comment did not
    actually explain the bounce (the LLM returned NO_REASON); the UI falls
    back to showing the raw comment in that case.
    """
    from_status = (request.get("from_status") or "").strip()
    to_status = (request.get("to_status") or "").strip()
    reason = (request.get("reason") or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="reason is required")
    if not from_status or not to_status:
        raise HTTPException(status_code=400, detail="from_status and to_status are required")
    try:
        llm = get_llm_client()
        text = await llm.summarize_bounce_reason(
            from_status=from_status, to_status=to_status, reason_text=reason
        )
    except LLMError as e:
        raise HTTPException(status_code=503, detail=str(e))
    cleaned = text.strip().strip('"').strip("'")
    if not cleaned or cleaned.upper().startswith("NO_REASON"):
        return {"headline": None}
    return {"headline": cleaned}


@app.post("/bounce/summarize-changes")
async def summarize_bounce_changes(request: dict):
    """Summarize what a follow-up PR actually changed after a silent send-back.

    Called when a bounce transition had no reviewer comment attached, so the
    UI would otherwise show a bare "No comment was posted" placeholder. The
    file list + captured diffs are our best signal for what got fixed.

    Expects `{"pr_title": str | None, "files_changed": [{...}, ...]}` and
    returns `{"summary": str | null}`. Returns `null` when the model decided
    the diffs weren't clear enough to summarize honestly (NO_SUMMARY).
    """
    files_changed = request.get("files_changed") or []
    if not isinstance(files_changed, list) or not files_changed:
        raise HTTPException(status_code=400, detail="files_changed is required")
    pr_title = request.get("pr_title")
    if pr_title is not None and not isinstance(pr_title, str):
        raise HTTPException(status_code=400, detail="pr_title must be a string when provided")
    try:
        llm = get_llm_client()
        text = await llm.summarize_pr_changes(pr_title=pr_title, files_changed=files_changed)
    except LLMError as e:
        raise HTTPException(status_code=503, detail=str(e))
    cleaned = text.strip().strip('"').strip("'")
    if not cleaned or cleaned.upper().startswith("NO_SUMMARY"):
        return {"summary": None}
    return {"summary": cleaned}


@app.post("/issues/summarize-batch")
async def summarize_issues_batch(request: dict):
    """Summarize a bundle of related tickets in one LLM call.

    Expects `{"tickets": [{"key", "summary", "description"?}, ...]}` and
    returns `{"overview": str, "per_ticket": [{"key", "blurb"}, ...]}`.
    Used by the multi-ticket view to give the tester a single shared
    narrative across the batch plus a one-liner per row.
    """
    raw_tickets = request.get("tickets")
    if not isinstance(raw_tickets, list) or not raw_tickets:
        raise HTTPException(
            status_code=400, detail="tickets is required and must be a non-empty list"
        )
    tickets: list[dict] = []
    for item in raw_tickets:
        if not isinstance(item, dict):
            continue
        key = (item.get("key") or "").strip()
        summary = (item.get("summary") or "").strip()
        if not key or not summary:
            continue
        tickets.append(
            {"key": key, "summary": summary, "description": item.get("description")}
        )
    if not tickets:
        raise HTTPException(
            status_code=400, detail="No tickets had both a key and a summary."
        )
    try:
        llm = get_llm_client()
        return await llm.summarize_batch(tickets)
    except LLMError as e:
        raise HTTPException(status_code=503, detail=str(e))


@app.post("/generate-test-plan")
async def generate_test_plan(
    request: GenerateTestPlanRequest, background_tasks: BackgroundTasks
):
    """Generate a structured test plan from an already-assembled ticket payload.

    The browser holds the ticket data it fetched from ``GET /issue/{key}``, so
    it posts that context back here. Callers that only have a key should use
    ``POST /tickets/{ticket_key}/plan`` instead of re-implementing the
    assembly — see ``services/plan_service`` for why that matters.
    """
    try:
        plan = await plan_service.generate_single(request, trigger="ui")
    except NonTestableIssueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except SourceLookupUnavailableError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except LLMError as e:
        raise HTTPException(status_code=503, detail=str(e))
    queued = await auto_post.queue_if_in_testing(background_tasks, request.ticket_key, plan)
    if queued:
        plan["auto_post"] = queued
    return plan


@app.post("/generate-test-plan/multi")
async def generate_multi_ticket_test_plan(request: MultiTicketGenerateRequest):
    """Generate a unified test plan for multiple related Jira tickets.

    Two modes:
    - **single_repo**: all tickets touch the same repository (or have no
      development info). One unified plan keyed off shared files.
    - **cross_project**: tickets span multiple repositories. A seam catalog
      of verified producer/consumer pairs is fed into the prompt so the LLM
      writes integration tests against the seams, not just per-side
      behaviour.
    """
    try:
        return await plan_service.generate_multi(request.tickets, trigger="ui")
    except NonTestableIssueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except SourceLookupUnavailableError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except LLMError as e:
        raise HTTPException(status_code=503, detail=str(e))


@app.post("/tickets/{ticket_key}/plan")
async def generate_plan_for_ticket(
    ticket_key: str,
    background_tasks: BackgroundTasks,
    no_post: bool = Query(False, description="Generate only: never auto-post this plan to Jira."),
):
    """Generate a test plan from a ticket *key* alone — the automation door.

    Fetches the ticket's context server-side (dev info, comments, parent,
    children, linked issues, bounce history) and runs the identical pipeline
    the browser flow uses. Comma-separate keys for a unified multi-ticket
    plan.

    ``?no_post=1`` generates without queueing an auto-post, and the run is
    saved with a trigger the watcher's sweep also refuses to post
    (auto_post.SKIP_NO_POST): for workers generating plans to map, not to
    test, on a ticket that may already be In Testing.
    """
    keys = [k.strip().upper() for k in ticket_key.split(",") if k.strip()]
    if not keys:
        raise HTTPException(status_code=400, detail="No ticket key supplied.")
    try:
        plan = await plan_service.generate_for_tickets(
            keys, trigger=auto_post.PLAN_TRIGGER_NO_POST if no_post else "api"
        )
    except NonTestableIssueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except SourceLookupUnavailableError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except JiraNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except JiraAuthError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    except JiraConnectionError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except LLMError as e:
        raise HTTPException(status_code=503, detail=str(e))
    # A batch plan is never auto-posted; only a plan for one ticket is.
    if no_post:
        logger.info("auto-post: %s not queued; generated with no_post", ",".join(keys))
    elif len(keys) == 1:
        queued = await auto_post.queue_if_in_testing(background_tasks, keys[0], plan)
        if queued:
            plan["auto_post"] = queued
    return plan


@app.post("/jira/post-comment")
async def post_comment(request: PostCommentRequest):
    """
    Post a comment to a Jira issue.

    This endpoint posts the provided text as a comment on the specified Jira
    issue, in that ticket's own test plan slot. A multi-ticket plan does not go
    through here — see `/jira/post-plan`, which puts the plan on one host
    ticket and leaves pointers on the rest rather than overwriting each
    ticket's own plan with the batch.
    """
    jira = JiraClient()
    try:
        # Re-read the plan's grounding PRs first (src/app/pr_state_recheck.py):
        # a plan whose PRs moved is refused, one whose PRs only merged is
        # refreshed and re-rendered before it goes up.
        comment_text, recheck = await post_recheck.comment_text_for_post(
            request.plan_id, request.comment_text, walkthrough_key=request.issue_key,
        )
        result = await plan_posting.post_one(
            jira,
            issue_key=request.issue_key,
            comment_text=comment_text,
            plan_id=request.plan_id,
            kind=PlanCommentKind.single,
        )
        result["pr_state_recheck"] = post_recheck.describe(recheck)
        await auto_post.log_manual_post(request.issue_key, result)
        return result
    except post_recheck.PlanGroundingStale as e:
        raise HTTPException(status_code=409, detail=str(e))
    except JiraNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except JiraAuthError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    except JiraConnectionError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except JiraContentLimitError as e:
        raise HTTPException(status_code=413, detail=str(e))
    except Exception as e:
        # Catch-all for unexpected errors. `logging` is the module-level import
        # — a local `import logging` here would make the name local to the whole
        # function and shadow it in the handlers above, which are the ones that
        # run while this endpoint is degrading rather than failing.
        logging.exception(f"Unexpected error posting comment to {request.issue_key}: {type(e).__name__}: {e}")
        raise HTTPException(
            status_code=500,
            detail="An unexpected error occurred while posting the comment"
        )


@app.post("/jira/post-plan")
async def post_plan(request: PostPlanRequest):
    """Post a generated plan to the ticket(s) it covers.

    One ticket behaves exactly as `/jira/post-comment` does. Several tickets
    means a batch plan: the plan itself goes to one host ticket and every other
    ticket gets a short pointer to it.

    The host is whichever ticket was chosen when the plan was generated and
    recorded on its run, so re-posting lands where the last post did. Each
    ticket's own single-ticket plan comment is a separate slot and is never
    touched by any of this.
    """
    keys = [k.strip().upper() for k in request.ticket_keys if k and k.strip()]
    if not keys:
        raise HTTPException(status_code=400, detail="No ticket key supplied.")
    jira = JiraClient()
    try:
        comment_text, recheck = await post_recheck.comment_text_for_post(
            request.plan_id, request.comment_text, walkthrough_key=keys[0],
        )
        if len(keys) == 1:
            result = await plan_posting.post_one(
                jira,
                issue_key=keys[0],
                comment_text=comment_text,
                plan_id=request.plan_id,
                kind=PlanCommentKind.single,
            )
            result["scope"] = "single"
            result["pr_state_recheck"] = post_recheck.describe(recheck)
            await auto_post.log_manual_post(keys[0], result)
            return result
        result = await plan_posting.post_batch(
            jira,
            plan_id=request.plan_id,
            comment_text=comment_text,
            ticket_keys=keys,
        )
        result["pr_state_recheck"] = post_recheck.describe(recheck)
        return result
    except post_recheck.PlanGroundingStale as e:
        raise HTTPException(status_code=409, detail=str(e))
    except JiraNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except JiraAuthError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    except JiraConnectionError as e:
        raise HTTPException(status_code=502, detail=str(e))
    except JiraContentLimitError as e:
        raise HTTPException(status_code=413, detail=str(e))
    except Exception as e:
        logging.exception(
            f"Unexpected error posting plan to {keys}: {type(e).__name__}: {e}"
        )
        raise HTTPException(
            status_code=500,
            detail="An unexpected error occurred while posting the plan"
        )


# Walkthrough serialization + readiness composition lives in
# ``src.app.uat_readiness`` so the workflow route (which enforces the
# ``needs_walkthrough`` rule server-side) computes it identically.


@app.get("/tickets/{ticket_key}/walkthrough")
async def get_ticket_walkthrough(ticket_key: str):
    """Return the human-authored walkthrough (Loom link, screenshot, notes) for a
    ticket. Kept apart from the generated plan so it survives regeneration.

    Also echoes the ticket's latest known ``uat_complexity`` (from the most
    recent generated plan) so the workflow UI can decide whether to nudge for a
    walkthrough when the ticket is passed to UAT.
    """
    db = get_db()
    return await uat_readiness.fetch_readiness(db, ticket_key=ticket_key)


@app.put("/tickets/{ticket_key}/walkthrough")
async def put_ticket_walkthrough(
    ticket_key: str,
    payload: str | None = Form(default=None),
    screenshots: list[UploadFile] | None = File(default=None),
):
    """Create or update a ticket's walkthrough.

    Sent as multipart/form-data: ``payload`` holds a JSON
    :class:`WalkthroughUpdateRequest` with the text fields plus
    ``existing_screenshots`` — the subset of previously-uploaded screenshots
    the client wants to keep. ``screenshots[]`` carries any new files, which
    are uploaded to Jira as attachments on the ticket. The final stored list
    is ``existing_screenshots ++ newly_uploaded`` — anything the client
    omitted from ``existing_screenshots`` drops out of the walkthrough (the
    Jira attachment itself stays on the ticket).

    Each screenshot in the final list is enumerated as a ``📷 <filename>``
    plain-text callout in the pass-to-UAT comment (same treatment as files
    attached from the UAT modal); Jira's Attachments panel renders the
    actual images right under the comment, so the "how to test this"
    guidance ships with the transition.
    """
    if payload:
        try:
            request = WalkthroughUpdateRequest.model_validate_json(payload)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid payload JSON: {exc}")
    else:
        request = WalkthroughUpdateRequest()

    incoming: list[tuple[str, bytes, str]] = []
    for upload in screenshots or []:
        if upload is None or not upload.filename:
            continue
        mime = resolve_attachment_mime(upload.filename, upload.content_type)
        if mime is None:
            declared = (upload.content_type or "").strip() or "unknown"
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Unsupported attachment type: {declared}. "
                    f"Allowed: {ALLOWED_ATTACHMENT_LABEL}."
                ),
            )
        content = await upload.read()
        if len(content) > MAX_ATTACHMENT_BYTES:
            raise HTTPException(
                status_code=400,
                detail=f"{upload.filename} is larger than 10 MB.",
            )
        incoming.append((upload.filename, content, mime))

    uploaded_refs: list[dict] = []
    if incoming:
        jira = JiraClient()
        try:
            uploaded = await jira.upload_attachments(ticket_key, incoming)
        except JiraNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except JiraAuthError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc))
        except JiraConnectionError as exc:
            raise HTTPException(status_code=502, detail=str(exc))
        # Resolve each fresh upload's media-services UUID so future
        # Pass-to-UAT comments can render the screenshot inline. UUID
        # lookup failures don't block the save — the walkthrough still
        # persists with media_id=None and comment rendering falls back
        # to the `📷 <filename>` text callout.
        enriched = await jira.enrich_attachments_with_media_ids(uploaded)
        # Rebuild the persisted records — enrich_attachments_with_media_ids
        # already applies the same filename fallback and drops entries
        # without a content URL.
        for image in enriched:
            record: dict = {"filename": image.filename, "url": image.url}
            if image.media_id:
                record["media_id"] = image.media_id
            uploaded_refs.append(record)

    final_list: list[dict] = []
    for ref in request.existing_screenshots:
        if not ref.url or not ref.url.strip():
            continue
        record: dict = {
            "filename": (ref.filename or "screenshot").strip() or "screenshot",
            "url": ref.url.strip(),
        }
        if ref.media_id and ref.media_id.strip():
            record["media_id"] = ref.media_id.strip()
        final_list.append(record)
    final_list.extend(uploaded_refs)

    db = get_db()
    row = await walkthrough_repository.upsert_walkthrough(
        db,
        ticket_key=ticket_key,
        loom_url=request.loom_url,
        notes=request.notes,
        screenshots=final_list,
    )
    return await uat_readiness.fetch_readiness(db, ticket_key=ticket_key)


def _serialize_progress(row) -> dict:
    """Shape a TestPlanProgress row (or None) into the JSON the frontend expects."""
    if row is None:
        return {"checked_ids": [], "updated_at": None}
    try:
        checked = json.loads(row.checked_ids) if row.checked_ids else []
    except (ValueError, TypeError):
        checked = []
    return {
        "checked_ids": checked if isinstance(checked, list) else [],
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


@app.get("/test-plan-progress/{progress_key}")
async def get_test_plan_progress(progress_key: str, allow_missing: bool = False):
    """Return the shared, per-ticket set of checked test cases for a plan.

    ``progress_key`` is the composite the frontend builds from the ticket key(s)
    plus a fingerprint of the plan's section sizes; progress is shared across
    everyone testing the ticket and resets when a regenerated plan changes shape.

    An unknown key is a 404, not an empty set. It used to return
    ``{"checked_ids": []}`` for any string at all, which made a mistyped or
    stale key indistinguishable from a real plan nobody has checked yet — so
    ``mark-passed.sh``, whose stated guard is "a non-200 GET means the key is
    wrong", could never detect one and wrote QA results somewhere nothing reads.
    Callers that legitimately expect "no progress yet" treat 404 as empty; the
    frontend already falls back to its local state when the fetch fails.

    ``allow_missing=true`` answers an unknown key with 200 and ``exists: false``
    instead. Only the browser asks for it: it polls every few seconds, and each
    404 is a red console line that buries real errors. The default stays 404 so
    the script guard above still fires.
    """
    db = get_db()
    row = await test_plan_progress_repository.get_progress(
        db, progress_key=progress_key
    )
    if row is None:
        if allow_missing:
            return {**_serialize_progress(None), "exists": False}
        raise HTTPException(
            status_code=404,
            detail=f"No progress recorded for key {progress_key!r}",
        )
    return {**_serialize_progress(row), "exists": True}


@app.get("/test-plan-progress/{progress_key}/other-shapes")
async def get_progress_under_other_shapes(progress_key: str):
    """Progress recorded for the same ticket(s) under a *different* plan shape.

    The fingerprint in a progress key is the plan's section sizes, so any
    regeneration that changes those sizes moves progress to a fresh key. That is
    deliberate — stale checks must not carry over onto a different set of cases —
    but it left the old marks invisible: the UI polls the current shape, gets the
    404 above, and renders 0%, which reads as "nobody tested this" rather than
    "your results are filed under the plan they were made against".

    This is the lookup that tells those two apart. Read-only, and it never
    migrates anything: which checks still apply after a regeneration is a
    judgement only a tester can make.
    """
    db = get_db()
    rows = await test_plan_progress_repository.find_for_same_tickets(
        db, progress_key=progress_key
    )
    asked = progress_key.upper()
    others = []
    for row in rows:
        if row.progress_key == asked:
            continue
        try:
            checked = json.loads(row.checked_ids)
        except (ValueError, TypeError):
            checked = []
        others.append(
            {
                "progress_key": row.progress_key,
                "fingerprint": row.progress_key.rsplit(":", 1)[-1],
                "checked_count": len(checked) if isinstance(checked, list) else 0,
                "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            }
        )
    return {"progress_key": asked, "others": others}


@app.get("/plans/{plan_id}/progress-key")
async def get_plan_progress_key(plan_id: int):
    """The canonical progress key for a stored plan.

    Exists so the key has exactly one producer. Anything writing progress for a
    plan — the UAT runner above all — should ask for the key rather than derive
    it, because the derivation has to drop cases flagged ``covered_by_unit_test``
    and that rule is easy to miss when counting sections by hand.
    """
    db = get_db()
    result = await plan_repository.get_plan_with_cases(db, plan_id=plan_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Plan not found")
    plan, _cases = result
    run = await crud.get_by_id(db, RunModel, plan.run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Plan has no run")
    key = progress_key_service.build_progress_key(list(run.ticket_keys or []), plan.body)
    return {
        "plan_id": plan.id,
        "ticket_keys": list(run.ticket_keys or []),
        "progress_key": key,
        "fingerprint": progress_key_service.fingerprint(plan.body),
        # Cases the planner flagged as already unit-tested. They are optional —
        # excluded from the checklist denominator — but addressable, under
        # `covered_by_unit_test:<n>`. Named here so a caller can size that
        # namespace without re-deriving the rule that produces it.
        "covered_count": progress_key_service.covered_length(plan.body),
        # The full id space, so anything writing progress can validate an id
        # against the plan instead of against a count it worked out by hand.
        "case_ids": list(progress_key_service.case_index(plan.body)),
    }


@app.get("/plans/{plan_id}/video-walkthrough")
async def get_plan_video_walkthrough(plan_id: int):
    """Which happy-path cases the UAT screen recording should cover.

    Same reason the progress key has an endpoint: one producer. The
    Pass-to-UAT form used to derive this list in the browser from
    ``plan.happy_path``, which meant the UAT runner — a separate agent on the
    other side of this API — had no way to read it and would have had to
    re-derive the rule. Two derivations of the same rule drift, and nothing
    catches it.

    Plans generated before the field existed are recomputed from their stored
    ``happy_path`` rather than reported as having no walkthrough.
    """
    db = get_db()
    result = await plan_repository.get_plan_with_cases(db, plan_id=plan_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Plan not found")
    plan, _cases = result
    try:
        body = json.loads(plan.body) if plan.body else None
    except (ValueError, TypeError):
        body = None
    walkthrough = video_walkthrough.walkthrough_from_plan_body(body)
    return {
        "plan_id": plan.id,
        # The plain-language orientation the planner already generates for a
        # tester who will not read the plan. It is the video's intro line.
        "how_to_see_it": (body or {}).get("how_to_see_it"),
        "uat_complexity": (body or {}).get("uat_complexity"),
        **walkthrough,
    }


@app.get("/plans/{plan_id}/mark-carryover")
async def get_mark_carryover(plan_id: int):
    """What the tester ticked on the previous shape of this plan, and where each
    mark lands now.

    A proposal, not a migration. Regenerating moves progress to a new key by
    design, and `other-shapes` could already say the old marks existed while
    refusing to move them — which left the tester re-mapping sixteen checks
    against two Jira comments in two tabs (SK-2325, plan 532 to 536). This names
    each old mark, the case it matches now, and whether the wording changed;
    `POST` carries over only what comes back.
    """
    db = get_db()
    result = await mark_carryover.build(db, plan_id=plan_id)
    if result.get("error") == "plan_not_found":
        raise HTTPException(status_code=404, detail="Plan not found")
    if result.get("error") == "run_not_found":
        raise HTTPException(status_code=404, detail="Plan has no run")
    return result


@app.post("/plans/{plan_id}/mark-carryover")
async def post_mark_carryover(plan_id: int, request: MarkCarryOverRequest):
    """Union the confirmed carry-over ids into this plan's progress.

    The ids are the *new* plan's, and every one is checked against the plan's
    own case index before anything is written. An id naming no case is a 422,
    not a stored row: a check the UI reads and matches against nothing is the
    exact invisible-progress failure this area keeps being fixed for.
    """
    db = get_db()
    result = await mark_carryover.apply(db, plan_id=plan_id, ids=request.ids)
    if result.get("error") == "plan_not_found":
        raise HTTPException(status_code=404, detail="Plan not found")
    if result.get("error") == "run_not_found":
        raise HTTPException(status_code=404, detail="Plan has no run")
    if result.get("error") == "unknown_ids":
        raise HTTPException(
            status_code=422,
            detail=(
                "These ids name no case in this plan: "
                + ", ".join(result["unknown"])
            ),
        )
    return result


async def _plan_key_and_cases(db, plan_id: int) -> tuple[str, dict]:
    """The plan's progress key, from the one producer, and its case index."""
    found = await plan_repository.get_plan_with_cases(db, plan_id=plan_id)
    if found is None:
        raise HTTPException(status_code=404, detail="Plan not found")
    plan, _cases = found
    run = await crud.get_by_id(db, RunModel, plan.run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Plan has no run")
    key = progress_key_service.build_progress_key(list(run.ticket_keys or []), plan.body)
    return key, progress_key_service.case_index(plan.body)


@app.post("/plans/{plan_id}/results")
async def post_case_result(plan_id: int, request: CaseResultRequest):
    """Record one tick or untick, by the person using the app.

    One case per call, appended as a result: two writers (a tester here, a
    runner marking as it goes) can no longer erase each other's marks, which
    the whole-set PUT did whenever one wrote between the other's read and
    write. The key comes from the plan, so the browser never names one.
    """
    db = get_db()
    key, index = await _plan_key_and_cases(db, plan_id)
    if request.case_id not in index:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "unknown_case_ids",
                "message": "This id names no case in the plan. Use the id printed "
                "beside the case, not a position in the plan body.",
                "unknown_ids": [request.case_id],
            },
        )
    actor = await case_result_repository.human_actor(db)
    row, added, removed = await test_plan_progress_repository.record_marks(
        db,
        progress_key=key,
        plan_id=plan_id,
        add=[request.case_id] if request.status == "passed" else [],
        remove=[request.case_id] if request.status == "cleared" else [],
        actor=actor,
        source="ui",
    )
    return {
        **_serialize_progress(row),
        "progress_key": key,
        "changed": bool(added or removed),
        # False when QA_ACTOR_EMAIL is unset: recorded as a person, unnamed.
        "actor_named": actor.get("email") is not None,
    }


@app.get("/plans/{plan_id}/results")
async def get_case_results(plan_id: int):
    """Each case's effective result on this plan's progress key, and who set it.

    Marks recorded before results existed come back as ``legacy_unknown``:
    nothing recorded who made them, and they are not guessed to be human.
    The entry is always the result that decides the checkbox, so it agrees
    with ``checked_ids``. A newer result that does not count (an agent's
    pass awaiting review, or an agent's Not Run, which is never a verdict)
    comes back as ``pending`` beside it; ``counts`` is false on an entry only
    when nothing counting was ever recorded for the case.
    """
    db = get_db()
    key, index = await _plan_key_and_cases(db, plan_id)
    latest = await test_plan_progress_repository.latest_by_case(db, progress_key=key)
    return {
        "plan_id": plan_id,
        "progress_key": key,
        "results": [latest[c] for c in index if c in latest],
        # Results for ids this plan does not have (a stray from an old shape).
        "unmatched": sorted(c for c in latest if c not in index),
    }


@app.post("/tickets/{ticket_key}/adopt-plan")
async def adopt_plan_from_jira(ticket_key: str, request: AdoptPlanRequest):
    """Register a plan that exists only as a Jira comment as a run + plan.

    The recovery path for a plan the database never recorded — generation ran,
    the plan was posted to the ticket, and ``start_run`` had already swallowed a
    database error, so no ``plan_id`` was ever produced. Without a run and a plan
    body there is no ``build_progress_key`` result to write UAT progress under,
    so the runner cannot mark and the UI renders nothing.

    Deliberately *not* a regeneration: ``generate_single`` would produce a
    different plan from the reviewed one already on the ticket. This parses the
    reviewed plan back out of its own comment.

    Two-step by default. ``confirm: false`` (the default) parses and reports the
    section counts and the derived key without writing anything; ``confirm:
    true`` persists. The preview exists because a misparsed section count
    produces a key the UI never polls — progress written into a void, which is
    the exact failure ``progress_key`` was created to end.
    """
    try:
        if request.confirm:
            return await plan_adoption.commit(ticket_key, request.comment_id)
        return await plan_adoption.preview(ticket_key, request.comment_id)
    except plan_adoption.PlanAdoptionError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except JiraNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except JiraAuthError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    except JiraConnectionError as e:
        raise HTTPException(status_code=502, detail=str(e))


@app.put("/test-plan-progress/{progress_key}")
async def put_test_plan_progress(
    progress_key: str, request: TestPlanProgressUpdateRequest
):
    """Set the shared checked-case set for a plan to exactly `checked_ids`.

    Kept for callers that still send the whole set (the runner's
    ``mark-passed.sh``; a browser tab loaded before the per-case endpoint). The
    difference from the current set is recorded as results — a pass per added
    id, a clear per removed one — under the ``actor`` the body names
    (``local_runner``, ``swarm``, ``human``), else ``legacy_unknown``, since
    this route cannot tell a person from a script. The browser now sends one case at a
    time to ``POST /plans/{id}/results``: a whole-set save erased any mark
    written between its last read and its write.

    An id outside the key's id space is refused with 422 and named, rather than
    stored where nothing renders it (SK-2630: raw body indices were written and
    accepted). Ids the row *already* holds are let through: the browser echoes
    the whole stored set on every toggle, so refusing an old stray would make
    the row unsaveable from the UI — and deleting it would destroy the only
    record of what the tester meant to mark.
    """
    db = get_db()
    space = progress_key_service.id_space_for_key(progress_key)
    if space is not None:
        requested = {c for c in request.checked_ids if isinstance(c, str)}
        unknown = requested - space
        if unknown:
            existing = await test_plan_progress_repository.get_progress(
                db, progress_key=progress_key
            )
            try:
                stored = set(json.loads(existing.checked_ids)) if existing else set()
            except (TypeError, ValueError):
                stored = set()
            unknown -= stored
        if unknown:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "unknown_case_ids",
                    "message": "These ids name no case in a plan of this shape. "
                    "Use the id printed beside each case, or the case_ids from "
                    "GET /plans/{id}/progress-key — not a position in the plan body.",
                    "unknown_ids": sorted(unknown),
                },
            )
    wanted = {c for c in request.checked_ids if isinstance(c, str)}
    current = await test_plan_progress_repository.get_progress(
        db, progress_key=progress_key
    )
    have = set(json.loads(current.checked_ids)) if current else set()
    actor, source = await case_result_repository.actor_for_kind(db, request.actor)
    row, _added, _removed = await test_plan_progress_repository.record_marks(
        db,
        progress_key=progress_key,
        plan_id=None,
        add=wanted - have,
        remove=have - wanted,
        actor=actor,
        source=source,
    )
    return _serialize_progress(row)


def _serialize_hold(row) -> dict:
    """Shape a TicketHold row (or None) into the JSON the frontend expects.

    ``held`` is explicit rather than implied by the other fields so the client
    never has to guess from a null reason.
    """
    if row is None:
        return {"held": False, "reason": None, "note": None, "held_since": None}
    return {
        "held": True,
        "reason": row.reason,
        "note": row.note,
        "held_since": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


@app.get("/tickets/{ticket_key}/hold")
async def get_ticket_hold(ticket_key: str):
    """Return the ticket's shared QA hold, or ``held: false`` when it's active.

    A hold means "testing is parked and here's why" — separate from Jira status
    and from Jira's blocked-by links, and shared across everyone testing it.
    """
    db = get_db()
    row = await ticket_hold_repository.get_hold(db, ticket_key=ticket_key)
    return _serialize_hold(row)


@app.put("/tickets/{ticket_key}/hold")
async def put_ticket_hold(ticket_key: str, request: TicketHoldRequest):
    """Put the ticket on QA hold, or edit the reason/note of an existing hold."""
    reason = (request.reason or "").strip().lower()
    if reason not in HOLD_REASONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown hold reason '{request.reason}'. Expected one of: "
            + ", ".join(sorted(HOLD_REASONS)),
        )
    db = get_db()
    row = await ticket_hold_repository.upsert_hold(
        db,
        ticket_key=ticket_key,
        reason=reason,
        note=request.note,
    )
    return _serialize_hold(row)


@app.delete("/tickets/{ticket_key}/hold")
async def delete_ticket_hold(ticket_key: str):
    """Resume the ticket. Idempotent — clearing a ticket that isn't held is fine."""
    db = get_db()
    await ticket_hold_repository.clear_hold(db, ticket_key=ticket_key)
    return _serialize_hold(None)
