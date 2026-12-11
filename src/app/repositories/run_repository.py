from __future__ import annotations

from decimal import Decimal

from motor.motor_asyncio import AsyncIOMotorDatabase

from src.app.db import crud
from src.app.db.models.run import Run, RunStatus, RunType


async def create(
    db: AsyncIOMotorDatabase,
    *,
    user_id: int,
    run_type: RunType,
    ticket_keys: list[str],
    model: str,
    llm_provider: str,
    status: RunStatus = RunStatus.ok,
    had_pr_diff: bool = False,
    had_figma: bool = False,
    figma_linked: bool = False,
    figma_missing_reason: str | None = None,
    had_parent: bool = False,
    linked_ticket_count: int = 0,
    pr_count: int = 0,
    comment_count: int = 0,
    source_provenance: dict | None = None,
    batch_host_key: str | None = None,
    trigger: str | None = None,
) -> Run:
    run = Run(
        user_id=user_id,
        run_type=run_type,
        ticket_keys=ticket_keys,
        model=model,
        llm_provider=llm_provider,
        status=status,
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
    return await crud.insert(db, run)


async def mark_completed(
    db: AsyncIOMotorDatabase,
    *,
    run: Run,
    latency_ms: int,
    prompt_tokens: int = 0,
    output_tokens: int = 0,
    cost_usd: Decimal | float = Decimal("0"),
    stages: dict | None = None,
) -> Run:
    run.status = RunStatus.ok
    run.latency_ms = latency_ms
    run.prompt_tokens = prompt_tokens
    run.output_tokens = output_tokens
    run.cost_usd = Decimal(str(cost_usd))
    if stages is not None:
        run.stages = stages
    return await crud.save(db, run)


async def mark_skipped(
    db: AsyncIOMotorDatabase,
    *,
    run: Run,
    reason: str,
    latency_ms: int,
) -> Run:
    run.status = RunStatus.skipped
    run.error_code = reason[:128]
    run.latency_ms = latency_ms
    return await crud.save(db, run)


async def mark_failed(
    db: AsyncIOMotorDatabase,
    *,
    run: Run,
    error_code: str,
    latency_ms: int,
    stages: dict | None = None,
) -> Run:
    run.status = RunStatus.error
    run.error_code = error_code[:128]
    run.latency_ms = latency_ms
    if stages is not None:
        # A failed run's steps say where it was when it died: SK-2736 timed
        # out at 14:53 and nothing recorded which call it was waiting on.
        run.stages = stages
    return await crud.save(db, run)
