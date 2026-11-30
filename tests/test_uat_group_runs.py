"""One testing pass for related tickets planned together.

A watcher group plan is hosted on one ticket. Its UAT run is that ticket's
run: queued once, pinned to the group plan, covering every member. A member
swept into testing is told it is covered by the host's run rather than given
a run of its own (which would test the same cases twice) or an error.
"""

from __future__ import annotations

import json

import pytest

from src.app.db import crud
from src.app.db.base import utcnow
from src.app.db.models.plan import PlanFormat
from src.app.db.models.run import RunStatus, RunType
from src.app.repositories import plan_repository, run_repository, user_repository
from src.app.services import queue_watcher, uat_runs
from src.app.services.uat_runs import RunRefused

from .test_uat_runs import BODY, FakeJira, db  # noqa: F401  (db is a fixture)

pytestmark = pytest.mark.asyncio


async def _posted_plan(db, *, keys, trigger="watcher", host=None, body=BODY):
    user = await user_repository.get_or_create_by_email(db, email="service@example.com")
    run = await run_repository.create(
        db, user_id=user.id, run_type=RunType.test_plan, ticket_keys=list(keys),
        model="claude-opus-5", llm_provider="claude", status=RunStatus.ok,
        trigger=trigger, batch_host_key=host,
    )
    plan = await plan_repository.save_with_cases(
        db, run_id=run.id, format=PlanFormat.json, body=json.dumps(body), cases=[]
    )
    plan.version = 1
    plan.jira_comment_id = f"c{plan.id}"
    plan.posted_at = utcnow()
    await crud.save(db, plan)
    return plan


async def test_the_group_run_is_queued_on_the_host_and_covers_every_member(db):
    plan = await _posted_plan(db, keys=["SK-1", "SK-2"], host="SK-1")
    run = await uat_runs.queue_run(db, ticket_key="SK-1", ticket_status="In Testing")
    assert run is not None
    assert (run.ticket_key, run.plan_id, run.status) == ("SK-1", plan.id, "queued")
    assert run.covered_keys == ["SK-1", "SK-2"]


async def test_a_member_is_covered_by_the_hosts_run_not_given_its_own(db):
    await _posted_plan(db, keys=["SK-1", "SK-2"], host="SK-1")
    with pytest.raises(RunRefused) as e:
        await uat_runs.queue_run(db, ticket_key="SK-2")
    assert e.value.code == "covered_by_group"
    assert e.value.extra["host_key"] == "SK-1"
    assert await db["uat_runs"].count_documents({}) == 0


async def test_the_group_gets_one_run_however_many_times_it_is_swept(db):
    await _posted_plan(db, keys=["SK-1", "SK-2"], host="SK-1")
    assert await uat_runs.queue_run(db, ticket_key="SK-1") is not None
    for key in ("SK-1", "SK-2", "SK-1"):
        try:
            again = await uat_runs.queue_run(db, ticket_key=key)
        except RunRefused as e:
            assert e.code in ("covered_by_group", "run_active")
        else:
            assert again is None
    assert await db["uat_runs"].count_documents({}) == 1


async def test_a_batch_a_person_put_together_gets_no_unattended_run(db):
    await _posted_plan(db, keys=["SK-1", "SK-2"], trigger="ui", host="SK-1")
    with pytest.raises(RunRefused) as e:
        await uat_runs.queue_run(db, ticket_key="SK-1")
    assert e.value.code == "waiting_for_plan_post"


async def test_a_tickets_own_live_plan_still_wins(db):
    await _posted_plan(db, keys=["SK-1", "SK-2"], host="SK-1")
    own = await _posted_plan(db, keys=["SK-1"], trigger="ui")
    run = await uat_runs.queue_run(db, ticket_key="SK-1")
    assert run.plan_id == own.id and run.covered_keys == []


async def test_a_running_group_run_keeps_going_while_its_plan_is_live(db):
    await _posted_plan(db, keys=["SK-1", "SK-2"], host="SK-1")
    run = await uat_runs.queue_run(db, ticket_key="SK-1", ticket_status="In Testing")
    run.status = "running"
    out = await uat_runs.should_continue(db, run, jira=FakeJira("In Testing"))
    assert out["continue"] is True and out["checks"]["plan_live"] is True


async def test_the_sweep_does_not_report_a_covered_member_as_an_error(db, monkeypatch):
    await _posted_plan(db, keys=["SK-1", "SK-2"], host="SK-1")
    monkeypatch.setattr(queue_watcher, "get_db", lambda: db)
    result = queue_watcher.AutoPostSweepResult()
    await queue_watcher._queue_uat_run("SK-2", "In Testing", result)
    await queue_watcher._queue_uat_run("SK-1", "In Testing", result)
    assert result.uat_errors == {}
    assert result.uat_queued == ["SK-1"]


async def test_stored_rows_carry_what_marks_a_watcher_group(db):
    """auto_post picks the group plan off these rows; without trigger and host
    on them every group plan would read as a person's batch and never post."""
    from src.app.services import auto_post

    plan = await _posted_plan(db, keys=["SK-1", "SK-2"], host="SK-1")
    rows = await plan_repository.list_runs_with_plans_by_ticket(db, ticket_key="SK-2")
    assert rows[0]["trigger"] == "watcher" and rows[0]["batch_host_key"] == "SK-1"
    assert auto_post._own_plan_row("SK-2", rows) is None
    assert auto_post._group_plan_row("SK-2", rows)["plan_id"] == plan.id
