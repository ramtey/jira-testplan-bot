from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from time import perf_counter

from src.app.db.models.plan import PlanFormat
from src.app.db.models.run import RunStatus, RunType
from src.app.db import crud
from src.app.db.mongo import get_db
from src.app.models import BugAnalysis
from src.app.services import llm_usage
from src.app.repositories import (
    bug_analysis_repository,
    jira_ticket_repository,
    plan_repository,
    run_repository,
    user_repository,
)

logger = logging.getLogger(__name__)


@dataclass
class RunContext:
    """Handle passed between start_run and complete/fail calls.

    Holds the DB run id plus a monotonic start time so the route never has to
    manage timing itself. If `run_id` is None, DB recording was skipped — all
    complete/fail calls become no-ops.

    `failure` carries why that happened. Recording it is not decoration: a
    generation whose run never persisted still returns a perfectly good plan,
    which the caller will render and may post to Jira, and nothing downstream
    could previously tell that no `plan_id` exists. That is how the SK-2342 plan
    reached its ticket with no run, no plan and therefore no progress key —
    a transient Atlas outage reported as success. Callers surface this so an
    untracked plan says so at generation time.

    Every write records here, not just the plan one. `complete`, `fail` and
    `complete_with_bug_analysis` used to log and move on, so a run left
    "running" forever or a Bug Lens analysis that never saved looked from the
    outside exactly like one that worked.
    """
    run_id: int | None
    started_at: float = field(default_factory=perf_counter)
    failure: str | None = None

    def elapsed_ms(self) -> int:
        return int((perf_counter() - self.started_at) * 1000)


def _actor_email() -> str:
    env_val = os.environ.get("JIRA_USERNAME")
    if env_val:
        return env_val
    from src.app.config import settings
    return settings.jira_username or "unknown@local"


async def start_run(
    *,
    run_type: RunType,
    ticket_keys: Iterable[str],
    model: str,
    llm_provider: str,
    had_pr_diff: bool = False,
    had_figma: bool = False,
    figma_linked: bool = False,
    figma_missing_reason: str | None = None,
    had_parent: bool = False,
    linked_ticket_count: int = 0,
    pr_count: int = 0,
    comment_count: int = 0,
    ticket_title: str | None = None,
    ticket_issue_type: str | None = None,
    ticket_parent_key: str | None = None,
    source_provenance: dict | None = None,
    batch_host_key: str | None = None,
    trigger: str | None = None,
) -> RunContext:
    started = perf_counter()
    ticket_keys_list = list(ticket_keys)
    is_single_ticket = len(ticket_keys_list) == 1
    try:
        db = get_db()
        user = await user_repository.get_or_create_by_email(
            db, email=_actor_email()
        )
        for key in ticket_keys_list:
            await jira_ticket_repository.upsert_snapshot(
                db,
                ticket_key=key,
                issue_type=ticket_issue_type,
                title=ticket_title if is_single_ticket else None,
                parent_key=ticket_parent_key if is_single_ticket else None,
            )
        run = await run_repository.create(
            db,
            user_id=user.id,
            run_type=run_type,
            ticket_keys=ticket_keys_list,
            model=model,
            llm_provider=llm_provider,
            status=RunStatus.ok,
            had_pr_diff=had_pr_diff,
            had_figma=had_figma,
            figma_linked=figma_linked,
            figma_missing_reason=figma_missing_reason,
            had_parent=had_parent,
            linked_ticket_count=linked_ticket_count,
            pr_count=pr_count,
            comment_count=comment_count,
            source_provenance=source_provenance,
            batch_host_key=batch_host_key,
            trigger=trigger,
        )
        return RunContext(run_id=run.id, started_at=started)
    except Exception as exc:
        logger.exception("run_tracker.start_run failed; continuing without DB recording")
        return RunContext(
            run_id=None,
            started_at=started,
            failure=f"{type(exc).__name__}: {exc}",
        )


async def complete_with_plan(
    ctx: RunContext,
    *,
    plan_body: str,
    plan_format: PlanFormat,
    cases: Iterable[tuple[str, str, str | None]],
    prompt_tokens: int | None = None,
    output_tokens: int | None = None,
    cost_usd: Decimal | float | None = None,
) -> dict | None:
    """Persist the run + plan and return `{plan_id, version}` for the caller
    to echo back to the client. Returns None when persistence is unavailable
    (no DB context, or an exception was swallowed).

    Tokens and cost not passed explicitly come from the generation's
    ``llm_usage`` meter, so a run records what its Claude calls actually used
    instead of defaulting to zero."""
    if ctx.run_id is None:
        return None
    meter = llm_usage.current()
    if prompt_tokens is None:
        prompt_tokens = llm_usage.prompt_tokens(meter) if meter else 0
    if output_tokens is None:
        output_tokens = meter["output_tokens"] if meter else 0
    if cost_usd is None:
        cost_usd = meter["cost_usd"] if meter else 0
    stages = llm_usage.stage_summary(meter) if meter else None
    if stages:
        slow = sorted(stages.items(), key=lambda kv: kv[1]["ms"], reverse=True)[:6]
        logger.info(
            "run %s took %.1f min; slowest steps: %s", ctx.run_id, ctx.elapsed_ms() / 60000,
            ", ".join(f"{n} {s['ms'] / 1000:.0f}s ({s['calls']} calls)" for n, s in slow),
        )
    try:
        db = get_db()
        run = await crud.get_by_id(db, _run_type(), ctx.run_id)
        if run is None:
            logger.warning("run_tracker.complete_with_plan: run_id=%s vanished", ctx.run_id)
            ctx.failure = f"run {ctx.run_id} vanished before its plan was saved"
            return None
        await run_repository.mark_completed(
            db,
            run=run,
            latency_ms=ctx.elapsed_ms(),
            prompt_tokens=prompt_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
            stages=stages,
        )

        # Chain regenerations on single-ticket runs: link to the prior plan
        # and bump version. Multi-ticket runs are intentionally left flat —
        # "previous" is ambiguous when several tickets fan in — and a group
        # plan is never an earlier version of a ticket's own plan, so the
        # chain reads the ticket's own plans only.
        previous_plan_id: int | None = None
        version = 1
        if run.ticket_keys and len(run.ticket_keys) == 1:
            prior = await plan_repository.find_latest_plan_for_ticket(
                db,
                ticket_key=run.ticket_keys[0],
                exclude_run_id=ctx.run_id,
                own_only=True,
            )
            if prior is not None:
                previous_plan_id = prior.id
                version = (prior.version or 1) + 1

        cases = list(cases)  # read twice if the first save is retried
        save = dict(
            run_id=ctx.run_id, format=plan_format, body=plan_body, cases=cases,
            previous_plan_id=previous_plan_id, version=version,
        )
        try:
            plan = await plan_repository.save_with_cases(db, **save)
        except Exception as exc:
            # The plan is already paid for. A transaction the server labels
            # TransientTransactionError was aborted whole, so one more try
            # cannot double-write: SK-3462's run 1504 lost a $6.42 plan to an
            # Atlas "cluster data placement change" abort on the only attempt.
            if not _retryable_save_error(exc):
                raise
            logger.warning(
                "run_tracker: plan save for run %s aborted (%s: %s); retrying once",
                ctx.run_id, type(exc).__name__, exc,
            )
            await asyncio.sleep(SAVE_RETRY_DELAY_SECONDS)
            plan = await plan_repository.save_with_cases(db, **save)
        return {"plan_id": plan.id, "version": plan.version}
    except Exception as exc:
        logger.exception("run_tracker.complete_with_plan failed")
        ctx.failure = f"{type(exc).__name__}: {exc}"
        # The run was already marked completed above, so without this it reads
        # ``ok`` with no plan behind it — SK-2646's run 982 sat that way. Best
        # effort: if the database itself is gone this write fails too, and the
        # cause already recorded on ``ctx`` is the one worth keeping.
        try:
            run = await crud.get_by_id(get_db(), _run_type(), ctx.run_id)
            if run is not None:
                await run_repository.mark_failed(
                    get_db(),
                    run=run,
                    error_code="plan_not_persisted",
                    latency_ms=ctx.elapsed_ms(),
                )
        except Exception:
            logger.exception("run_tracker.complete_with_plan: could not mark run %s failed", ctx.run_id)
        return None


SAVE_RETRY_DELAY_SECONDS = 2.0


def _retryable_save_error(exc: BaseException) -> bool:
    """Only an error the server says aborted the whole transaction. A
    connection drop at commit can leave the outcome unknown
    (UnknownTransactionCommitResult), and retrying that could save twice."""
    from pymongo.errors import PyMongoError

    return isinstance(exc, PyMongoError) and exc.has_error_label("TransientTransactionError")


async def complete(
    ctx: RunContext,
    *,
    prompt_tokens: int = 0,
    output_tokens: int = 0,
    cost_usd: Decimal | float = 0,
) -> None:
    """Mark a run completed without persisting a generated plan.

    Used for runs whose output isn't a TestPlan (Bug Lens, summarize, etc.).
    """
    if ctx.run_id is None:
        return
    try:
        db = get_db()
        run = await crud.get_by_id(db, _run_type(), ctx.run_id)
        if run is None:
            logger.warning("run_tracker.complete: run_id=%s vanished", ctx.run_id)
            ctx.failure = f"run {ctx.run_id} vanished before it could be completed"
            return
        await run_repository.mark_completed(
            db,
            run=run,
            latency_ms=ctx.elapsed_ms(),
            prompt_tokens=prompt_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
        )
    except Exception as exc:
        logger.exception("run_tracker.complete failed")
        ctx.failure = f"{type(exc).__name__}: {exc}"


async def complete_with_bug_analysis(
    ctx: RunContext,
    *,
    analysis: BugAnalysis,
    prompt_tokens: int = 0,
    output_tokens: int = 0,
    cost_usd: Decimal | float = 0,
) -> None:
    """Mark a Bug Lens run completed and persist the analysis output."""
    if ctx.run_id is None:
        return
    try:
        db = get_db()
        run = await crud.get_by_id(db, _run_type(), ctx.run_id)
        if run is None:
            logger.warning(
                "run_tracker.complete_with_bug_analysis: run_id=%s vanished",
                ctx.run_id,
            )
            ctx.failure = f"run {ctx.run_id} vanished before the analysis was saved"
            return
        await run_repository.mark_completed(
            db,
            run=run,
            latency_ms=ctx.elapsed_ms(),
            prompt_tokens=prompt_tokens,
            output_tokens=output_tokens,
            cost_usd=cost_usd,
        )
        await bug_analysis_repository.save(
            db,
            run_id=ctx.run_id,
            analysis=analysis,
        )
    except Exception as exc:
        logger.exception("run_tracker.complete_with_bug_analysis failed")
        ctx.failure = f"{type(exc).__name__}: {exc}"


async def skip(ctx: RunContext, *, reason: str) -> None:
    """Mark a run that deliberately produced no output, and say why."""
    if ctx.run_id is None:
        return
    try:
        db = get_db()
        run = await crud.get_by_id(db, _run_type(), ctx.run_id)
        if run is None:
            logger.warning("run_tracker.skip: run_id=%s vanished", ctx.run_id)
            ctx.failure = f"run {ctx.run_id} vanished before it could be marked skipped"
            return
        await run_repository.mark_skipped(
            db, run=run, reason=reason, latency_ms=ctx.elapsed_ms()
        )
    except Exception as exc:
        logger.exception("run_tracker.skip failed")
        ctx.failure = f"{type(exc).__name__}: {exc}"


async def fail(ctx: RunContext, *, error_code: str, stages: dict | None = None) -> None:
    """Mark a run failed. ``stages`` is passed explicitly, not read from the
    active meter, because Bug Lens runs share this call and the watcher's task
    can still hold the previous plan generation's meter."""
    if ctx.run_id is None:
        return
    try:
        db = get_db()
        run = await crud.get_by_id(db, _run_type(), ctx.run_id)
        if run is None:
            ctx.failure = f"run {ctx.run_id} vanished before the failure was recorded"
            return
        await run_repository.mark_failed(
            db,
            run=run,
            error_code=error_code,
            latency_ms=ctx.elapsed_ms(),
            stages=stages,
        )
    except Exception as exc:
        logger.exception("run_tracker.fail failed")
        ctx.failure = f"{type(exc).__name__}: {exc}"


def _run_type():
    # Local import to avoid circular reference at module load time.
    from src.app.db.models.run import Run
    return Run
