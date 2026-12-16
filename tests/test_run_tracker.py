"""A plan that was never persisted must not look like one that was.

``start_run`` deliberately keeps generating when the database is unreachable —
a Mongo blip should not cost the user their plan. What it must not do is stay
silent about it. It returned ``RunContext(run_id=None)`` and logged, so
``complete_with_plan`` returned None, ``generate_single`` simply omitted
``plan_id``, and the response was otherwise indistinguishable from a persisted
one. The caller rendered the plan and could post it to Jira, and nothing
anywhere said the plan had no run, no id and therefore no progress key.

That is how SK-2342's plan reached comment 330141 on 2026-09-15 with no run and
no plan row: a transient Atlas outage, reported as success. Recovering it needed
``plan_adoption`` to parse the plan back out of its own Jira comment.

These tests pin the signal, not the swallow: generation still succeeds, and it
says when nothing recorded it.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from src.app.db.models.plan import PlanFormat
from src.app.db.models.run import RunType
from src.app.services import run_tracker


class _Unreachable(Exception):
    """Stands in for pymongo's ServerSelectionTimeoutError."""


@pytest.mark.asyncio
async def test_an_unreachable_database_still_returns_a_context():
    """Generation must survive the outage — the user still gets their plan."""
    with patch.object(run_tracker, "get_db", side_effect=_Unreachable("No servers found yet")):
        ctx = await run_tracker.start_run(
            run_type=RunType.test_plan,
            ticket_keys=["SK-2342"],
            model="claude-opus-5",
            llm_provider="anthropic",
        )
    assert ctx.run_id is None


@pytest.mark.asyncio
async def test_an_unreachable_database_records_why_it_could_not_persist():
    """The bit that was missing. Without this the caller cannot tell a plan with
    no id from a plan that simply has not been saved yet."""
    with patch.object(run_tracker, "get_db", side_effect=_Unreachable("No servers found yet")):
        ctx = await run_tracker.start_run(
            run_type=RunType.test_plan,
            ticket_keys=["SK-2342"],
            model="claude-opus-5",
            llm_provider="anthropic",
        )
    assert ctx.failure is not None
    assert "No servers found yet" in ctx.failure
    assert "_Unreachable" in ctx.failure


@pytest.mark.asyncio
async def test_completing_a_run_that_never_started_stays_a_no_op():
    ctx = run_tracker.RunContext(run_id=None, failure="boom")
    saved = await run_tracker.complete_with_plan(
        ctx,
        plan_body="{}",
        plan_format=PlanFormat.json,
        cases=[],
    )
    assert saved is None
    # The original cause survives; it is not overwritten by the later no-op.
    assert ctx.failure == "boom"


@pytest.mark.asyncio
async def test_a_plan_write_that_fails_late_is_also_recorded():
    """The database can go away between ``start_run`` and the plan write. That
    run exists but has no plan, which is just as untracked from the caller's
    side."""
    ctx = run_tracker.RunContext(run_id=42)
    with patch.object(run_tracker, "get_db", side_effect=_Unreachable("connection reset")):
        saved = await run_tracker.complete_with_plan(
            ctx,
            plan_body="{}",
            plan_format=PlanFormat.json,
            cases=[],
        )
    assert saved is None
    assert ctx.failure is not None
    assert "connection reset" in ctx.failure


@pytest.mark.asyncio
async def test_a_plan_save_that_fails_marks_the_run_failed():
    """The run is marked completed before its plan is written, so a save that
    then fails left it ``ok`` with nothing behind it — SK-2646's run 982, whose
    save lost a WriteConflict to a concurrent batch run's."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    run = SimpleNamespace(ticket_keys=["SK-1", "SK-2"])
    ctx = run_tracker.RunContext(run_id=42)
    mark_failed = AsyncMock()
    with patch.object(run_tracker, "get_db", return_value=object()), \
         patch.object(run_tracker.crud, "get_by_id", AsyncMock(return_value=run)), \
         patch.object(run_tracker.run_repository, "mark_completed", AsyncMock()), \
         patch.object(run_tracker.run_repository, "mark_failed", mark_failed), \
         patch.object(
             run_tracker.plan_repository,
             "save_with_cases",
             AsyncMock(side_effect=RuntimeError("Write conflict during plan execution")),
         ):
        saved = await run_tracker.complete_with_plan(
            ctx, plan_body="{}", plan_format=PlanFormat.json, cases=[]
        )

    assert saved is None
    assert "Write conflict" in ctx.failure
    mark_failed.assert_awaited_once()
    assert mark_failed.await_args.kwargs["run"] is run
    assert mark_failed.await_args.kwargs["error_code"] == "plan_not_persisted"


def _aborted(msg="Transaction aborted: cluster data placement change"):
    from pymongo.errors import OperationFailure

    return OperationFailure(msg, code=251, details={
        "errmsg": msg, "errorLabels": ["TransientTransactionError"],
    })


async def _complete_with_save(monkeypatch, save):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    monkeypatch.setattr(run_tracker, "SAVE_RETRY_DELAY_SECONDS", 0)
    run = SimpleNamespace(ticket_keys=["SK-1", "SK-2"])
    ctx = run_tracker.RunContext(run_id=42)
    mark_failed = AsyncMock()
    with patch.object(run_tracker, "get_db", return_value=object()), \
         patch.object(run_tracker.crud, "get_by_id", AsyncMock(return_value=run)), \
         patch.object(run_tracker.run_repository, "mark_completed", AsyncMock()), \
         patch.object(run_tracker.run_repository, "mark_failed", mark_failed), \
         patch.object(run_tracker.plan_repository, "save_with_cases", save):
        saved = await run_tracker.complete_with_plan(
            ctx, plan_body="{}", plan_format=PlanFormat.json,
            cases=iter([("t", "b", None)]),
        )
    return saved, ctx, mark_failed


@pytest.mark.asyncio
async def test_an_aborted_plan_save_is_retried_once(monkeypatch):
    """SK-3462's run 1504 lost a paid plan to one Atlas transaction abort. The
    server labels it TransientTransactionError: nothing was written, so a
    second try is safe and keeps the plan."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    save = AsyncMock(side_effect=[_aborted(), SimpleNamespace(id=9, version=1)])
    saved, ctx, mark_failed = await _complete_with_save(monkeypatch, save)
    assert saved == {"plan_id": 9, "version": 1}
    assert ctx.failure is None
    mark_failed.assert_not_awaited()
    assert save.await_count == 2
    # The cases iterable is read on both tries, not exhausted by the first.
    assert save.await_args_list[1].kwargs["cases"] == [("t", "b", None)]


@pytest.mark.asyncio
async def test_a_save_aborted_twice_is_recorded_as_not_persisted(monkeypatch):
    from unittest.mock import AsyncMock

    save = AsyncMock(side_effect=[_aborted(), _aborted("again")])
    saved, ctx, mark_failed = await _complete_with_save(monkeypatch, save)
    assert saved is None
    assert "again" in ctx.failure
    assert save.await_count == 2
    assert mark_failed.await_args.kwargs["error_code"] == "plan_not_persisted"


@pytest.mark.asyncio
async def test_a_save_error_without_the_transient_label_is_not_retried(monkeypatch):
    """No label means the server didn't promise the write was rolled back (or
    it isn't a transaction error at all), so a retry could save twice."""
    from unittest.mock import AsyncMock
    from pymongo.errors import AutoReconnect, OperationFailure

    for error in (OperationFailure("Document failed validation", code=121), AutoReconnect("reset")):
        save = AsyncMock(side_effect=error)
        saved, ctx, mark_failed = await _complete_with_save(monkeypatch, save)
        assert saved is None
        assert save.await_count == 1
        assert mark_failed.await_args.kwargs["error_code"] == "plan_not_persisted"
