"""Exercise both watcher entry points with stubbed Jira and generation.

Set WATCHER_TEST_MONGO_PORT to run against a loopback Mongo server. Each test
gets its own scratch database and each watcher uses an independent client.
"""
import asyncio
import json
import os
from contextvars import ContextVar
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from mongomock_motor import AsyncMongoMockClient
from motor.motor_asyncio import AsyncIOMotorClient

from src.app.config import settings
from src.app.db import mongo
from src.app.db.base import utcnow
from src.app.db.models.plan import GeneratedPlan, PlanFormat
from src.app.db.models.run import Run, RunStatus, RunType
from src.app.repositories import jira_ticket_repository, ticket_lease_repository
from src.app.services import auto_post, queue_watcher, uat_runs

from .test_auto_post import PLAN_BODY
from .test_queue_watcher import _payload

pytestmark = pytest.mark.asyncio
KEY = "QA-1"


@pytest_asyncio.fixture
async def watchers(monkeypatch):
    port = os.environ.get("WATCHER_TEST_MONGO_PORT")
    db_name = f"test_watcher_{uuid4().hex}"
    if port:
        uri = f"mongodb://127.0.0.1:{int(port)}"
        first, second = (
            AsyncIOMotorClient(uri, tz_aware=True, serverSelectionTimeoutMS=2000)
            for _ in range(2)
        )
    else:
        first = second = AsyncMongoMockClient(tz_aware=True)
    db = first[db_name]
    active_db = ContextVar("watcher_database", default=db)
    monkeypatch.setattr(mongo, "get_db", active_db.get)
    monkeypatch.setattr(queue_watcher, "get_db", active_db.get)
    monkeypatch.setattr(auto_post, "get_db", active_db.get)
    try:
        await mongo.ensure_indexes()
        yield db, second[db_name], active_db
    finally:
        await first.drop_database(db_name)
        first.close()
        second.close()


@pytest.fixture
def tracker(monkeypatch):
    """Replace Jira before either watcher can make a request."""
    jira = SimpleNamespace(
        search_project_issues=AsyncMock(return_value=[SimpleNamespace(key=KEY)]),
        search_keys_entered_status=AsyncMock(return_value=[KEY]),
        get_issue=AsyncMock(return_value=object()),
        get_comments=AsyncMock(return_value=[]),
    )
    monkeypatch.setattr(queue_watcher, "JiraClient", lambda: jira)
    monkeypatch.setattr(queue_watcher, "_github_hold_reason", AsyncMock(return_value=None))
    monkeypatch.setattr(queue_watcher.plan_service, "serialize_issue", lambda _: {})
    monkeypatch.setattr(queue_watcher.plan_service, "prompt_payload", lambda _: {
        **_payload(), "ticket_key": KEY,
    })
    monkeypatch.setattr(settings, "watch_group_related", False)
    monkeypatch.setattr(settings, "watch_require_merged_pr", False)
    monkeypatch.setattr(settings, "watch_retry_cooldown_hours", 6)
    monkeypatch.setattr(settings, "auto_post_status", "In Testing")
    monkeypatch.setattr(settings, "auto_post_on_queue", False)
    monkeypatch.setattr(settings, "uat_auto_queue", False)
    return jira


async def _sweep_as(database, active_db, *, post=False):
    token = active_db.set(database)
    try:
        sweep = queue_watcher.sweep_auto_post if post else queue_watcher.sweep_once
        return await sweep(projects=["QA"])
    finally:
        active_db.reset(token)


async def _store_plan(db):
    run = Run(
        id=1, user_id=1, run_type=RunType.test_plan, status=RunStatus.ok,
        ticket_keys=[KEY], model="stub", llm_provider="stub",
    )
    plan = GeneratedPlan(
        id=1, run_id=run.id, format=PlanFormat.json, body=json.dumps(PLAN_BODY),
        case_count=1,
    )
    await db.runs.insert_one(run.to_doc())
    await db.generated_plans.insert_one(plan.to_doc())


async def test_two_watchers_generate_and_post_once(watchers, tracker, monkeypatch):
    db, other_db, active_db = watchers
    # Both watchers pass the initial screen before either tries to claim.
    fetched = asyncio.Barrier(2)

    async def fetch(_key):
        await fetched.wait()
        return object()

    generated = asyncio.Event()

    async def generate(*args, **kwargs):
        await generated.wait()
        await _store_plan(active_db.get())
        return {**PLAN_BODY, "plan_id": 1}

    tracker.get_issue.side_effect = fetch
    generation = AsyncMock(side_effect=generate)
    monkeypatch.setattr(queue_watcher.plan_service, "generate_single", generation)
    async with asyncio.timeout(10):
        workers = [asyncio.create_task(_sweep_as(d, active_db)) for d in (db, other_db)]
        try:
            done, _ = await asyncio.wait(workers, return_when=asyncio.FIRST_COMPLETED)
            skipped = done.pop().result()
            assert [o.reason for o in skipped.outcomes] == [queue_watcher.SKIP_PLAN_IN_PROGRESS]
        finally:
            generated.set()
            outcomes = await asyncio.gather(*workers)
    generation.assert_awaited_once()
    assert sum(len(r.generated) for r in outcomes) == 1
    assert await db[queue_watcher.PLAN_CLAIMS].count_documents({}) == 0

    # A subsequent sweep uses the persisted plan, even though the lease is gone.
    tracker.get_issue.side_effect = None
    again = await _sweep_as(other_db, active_db)
    assert [o.reason for o in again.outcomes] == [queue_watcher.SKIP_ALREADY_PLANNED]

    posted = asyncio.Event()

    async def post(*args, **kwargs):
        await posted.wait()
        await active_db.get().generated_plans.update_one(
            {"_id": 1}, {"$set": {"jira_comment_id": "stub-comment", "posted_at": utcnow()}},
        )
        return {"recorded": True, "comment_id": "stub-comment"}

    jira_write = AsyncMock(side_effect=post)
    monkeypatch.setattr(auto_post, "_verify_plan", AsyncMock(
        return_value=(PLAN_BODY, {"modified": False}, None),
    ))
    monkeypatch.setattr(auto_post.uat_readiness, "fetch_readiness", AsyncMock(return_value={}))
    monkeypatch.setattr(auto_post, "render_jira_text", AsyncMock(return_value="Stub plan"))
    monkeypatch.setattr(auto_post.plan_posting, "post_one", jira_write)
    async with asyncio.timeout(10):
        workers = [
            asyncio.create_task(_sweep_as(d, active_db, post=True)) for d in (db, other_db)
        ]
        try:
            done, _ = await asyncio.wait(workers, return_when=asyncio.FIRST_COMPLETED)
            skipped = done.pop().result()
            assert [o.reason for o in skipped.outcomes] == [auto_post.SKIP_POST_IN_PROGRESS]
        finally:
            posted.set()
            outcomes = await asyncio.gather(*workers)
    jira_write.assert_awaited_once()
    assert sum(o.action == auto_post.POSTED for r in outcomes for o in r.outcomes) == 1
    again = await _sweep_as(other_db, active_db, post=True)
    assert [o.reason for o in again.outcomes] == [auto_post.SKIP_ALREADY_LIVE]
    jira_write.assert_awaited_once()


async def test_watcher_reclaims_expired_lease(watchers, tracker, monkeypatch):
    db, other_db, active_db = watchers
    claims = db[queue_watcher.PLAN_CLAIMS]
    await claims.insert_one({
        "_id": KEY, "owner": "crashed", "expires_at": utcnow() - timedelta(seconds=1),
    })

    async def generate(*args, **kwargs):
        holder = await claims.find_one({"_id": KEY})
        assert holder["owner"] != "crashed"
        await ticket_lease_repository.release(claims, ticket_key=KEY, owner="crashed")
        assert await claims.find_one({"_id": KEY}) == holder
        await _store_plan(active_db.get())
        return {**PLAN_BODY, "plan_id": 1}

    generation = AsyncMock(side_effect=generate)
    monkeypatch.setattr(queue_watcher.plan_service, "generate_single", generation)
    result = await _sweep_as(other_db, active_db)
    generation.assert_awaited_once()
    assert len(result.generated) == 1
    assert await claims.count_documents({}) == 0


async def test_failed_generation_is_cooled_down_even_without_a_run(watchers, tracker, monkeypatch):
    db, other_db, active_db = watchers
    generation = AsyncMock(side_effect=RuntimeError("failed before writing a run"))
    monkeypatch.setattr(queue_watcher.plan_service, "generate_single", generation)
    result = await _sweep_as(db, active_db)
    assert [o.reason for o in result.failed] == ["generate_failed"]
    result = await _sweep_as(other_db, active_db)
    assert [o.reason for o in result.skipped] == [queue_watcher.SKIP_COOLDOWN]
    generation.assert_awaited_once()


async def _age(db, minutes):
    """Move every run and lease back in time, as if `minutes` had passed."""
    async for doc in db.runs.find({}):
        await db.runs.update_one(
            {"_id": doc["_id"]},
            {"$set": {"created_at": doc["created_at"] - timedelta(minutes=minutes)}},
        )
    async for doc in db[queue_watcher.PLAN_CLAIMS].find({}):
        await db[queue_watcher.PLAN_CLAIMS].update_one(
            {"_id": doc["_id"]},
            {"$set": {"expires_at": doc["expires_at"] - timedelta(minutes=minutes)}},
        )


def _failing_generation(db, *, error_code, plan=None, error=None):
    """Generation that records its run the way plan_service does, then
    returns `plan` or raises `error`."""
    count = 0

    async def generate(*_args, **_kwargs):
        nonlocal count
        count += 1
        await db.runs.insert_one(Run(
            id=100 + count, user_id=1, run_type=RunType.test_plan,
            status=RunStatus.error, error_code=error_code, ticket_keys=[KEY],
            model="stub", llm_provider="stub",
        ).to_doc())
        if error is not None:
            raise error
        return plan

    return AsyncMock(side_effect=generate)


async def test_a_plan_the_database_refused_is_retried_after_minutes_not_hours(
    watchers, tracker, monkeypatch,
):
    """SK-3462 (2026-12-16): run 1504 generated a full plan, the Atlas save
    aborted, and the ticket sat behind a 6 h cooldown it never earned."""
    db, other_db, active_db = watchers
    monkeypatch.setattr(settings, "watch_transient_retry_minutes", 15)
    monkeypatch.setattr(settings, "watch_transient_max_retries", 2)
    generation = _failing_generation(db, error_code="plan_not_persisted", plan={
        "not_persisted": True,
        "persistence_error": "OperationFailure: Transaction aborted",
    })
    monkeypatch.setattr(queue_watcher.plan_service, "generate_single", generation)

    result = await _sweep_as(db, active_db)
    assert [o.reason for o in result.failed] == ["persist_failed"]
    lease = await db[queue_watcher.PLAN_CLAIMS].find_one({"_id": KEY})
    assert lease["expires_at"] - utcnow() <= timedelta(minutes=15)

    result = await _sweep_as(other_db, active_db)
    assert [o.reason for o in result.skipped] == [queue_watcher.SKIP_COOLDOWN]

    await _age(db, 16)
    result = await _sweep_as(other_db, active_db)
    assert [o.reason for o in result.failed] == ["persist_failed"]
    assert generation.await_count == 2

    # Two retries is the budget: the third failure in the window gets the
    # full cooldown, so a save that always fails costs 3 plans per 6 h, not 24.
    await _age(db, 16)
    result = await _sweep_as(db, active_db)
    assert [o.reason for o in result.failed] == ["persist_failed"]
    await _age(db, 16)
    result = await _sweep_as(other_db, active_db)
    assert [o.reason for o in result.skipped] == [queue_watcher.SKIP_COOLDOWN]
    assert generation.await_count == 3


async def test_an_unreachable_database_mid_generation_is_retried_soon(
    watchers, tracker, monkeypatch,
):
    from pymongo.errors import ServerSelectionTimeoutError

    db, other_db, active_db = watchers
    monkeypatch.setattr(settings, "watch_transient_retry_minutes", 15)
    generation = _failing_generation(
        db, error_code="ServerSelectionTimeoutError: timed out",
        error=ServerSelectionTimeoutError("timed out"),
    )
    monkeypatch.setattr(queue_watcher.plan_service, "generate_single", generation)
    result = await _sweep_as(db, active_db)
    assert [o.reason for o in result.failed] == ["db_unavailable"]
    await _age(db, 16)
    await _sweep_as(other_db, active_db)
    assert generation.await_count == 2


async def test_a_real_generation_failure_keeps_the_full_cooldown(watchers, tracker, monkeypatch):
    db, other_db, active_db = watchers
    monkeypatch.setattr(settings, "watch_transient_retry_minutes", 15)
    generation = _failing_generation(
        db, error_code="LLMError: overloaded", error=RuntimeError("LLMError: overloaded"),
    )
    monkeypatch.setattr(queue_watcher.plan_service, "generate_single", generation)
    result = await _sweep_as(db, active_db)
    assert [o.reason for o in result.failed] == ["generate_failed"]
    lease = await db[queue_watcher.PLAN_CLAIMS].find_one({"_id": KEY})
    assert lease["expires_at"] - utcnow() > timedelta(hours=5)
    await _age(db, 60)
    result = await _sweep_as(other_db, active_db)
    assert [o.reason for o in result.skipped] == [queue_watcher.SKIP_COOLDOWN]
    generation.assert_awaited_once()


async def test_stale_screen_is_rechecked_under_the_lease(watchers, tracker, monkeypatch):
    db, other_db, active_db = watchers

    async def fetch(_key):
        # The competing watcher persisted a plan after this sweep screened.
        await _store_plan(db)
        return object()

    tracker.get_issue.side_effect = fetch
    generation = AsyncMock()
    monkeypatch.setattr(queue_watcher.plan_service, "generate_single", generation)
    result = await _sweep_as(other_db, active_db)
    generation.assert_not_awaited()
    assert [o.reason for o in result.skipped] == [queue_watcher.SKIP_ALREADY_PLANNED]


async def test_queued_run_is_published_once_and_ready_for_dispatch(
    watchers, tracker, monkeypatch,
):
    db, other_db, active_db = watchers
    await _store_plan(db)
    await db.generated_plans.update_one(
        {"_id": 1}, {"$set": {"jira_comment_id": "stub-comment", "posted_at": utcnow()}},
    )
    monkeypatch.setattr(settings, "uat_auto_queue", True)
    inserting, finish = asyncio.Event(), asyncio.Event()
    create = uat_runs.uat_run_repository.create

    async def create_run(database, run):
        inserting.set()
        await finish.wait()
        assert run.ticket_snapshot == {"status": "In Testing"}
        assert run.not_before and run.evidence_dir
        return await create(database, run)

    called = AsyncMock(side_effect=create_run)
    monkeypatch.setattr(uat_runs.uat_run_repository, "create", called)
    async with asyncio.timeout(10):
        worker = asyncio.create_task(_sweep_as(db, active_db, post=True))
        try:
            await inserting.wait()
            second = await _sweep_as(other_db, active_db, post=True)
            assert second.uat_queued == [] and second.uat_errors == {}
        finally:
            finish.set()
            first = await worker
    assert first.uat_queued == [KEY] and first.uat_errors == {}
    called.assert_awaited_once()
    assert await db.uat_runs.count_documents({}) == 1


async def test_bug_lens_dispatch_and_snapshot_can_race(watchers):
    db, other_db, _ = watchers
    first, second, _ = await asyncio.gather(
        jira_ticket_repository.claim_auto_bug_analysis_dispatch(db, ticket_key=KEY),
        jira_ticket_repository.claim_auto_bug_analysis_dispatch(other_db, ticket_key=KEY),
        jira_ticket_repository.upsert_snapshot(db, ticket_key=KEY, status="In Testing"),
    )
    assert first[0] == second[0]
    assert sorted((first[1], second[1])) == [False, True]
    ticket = await db.jira_tickets.find_one({"ticket_key": KEY})
    assert ticket["status"] == "In Testing"
    assert ticket["auto_bug_analysis_dispatched_at"] == first[0]


async def test_overlapping_group_releases_the_leases_it_acquired(watchers, tracker, monkeypatch):
    db, other_db, active_db = watchers
    other_key = "QA-2"
    claims = db[queue_watcher.PLAN_CLAIMS]
    assert await ticket_lease_repository.claim(
        claims, ticket_key=other_key, owner="single-worker", lease_seconds=300,
    )
    tracker.search_project_issues.return_value = [
        SimpleNamespace(key=key) for key in (KEY, other_key)
    ]

    async def fetch(key):
        return key

    tracker.get_issue.side_effect = fetch
    monkeypatch.setattr(queue_watcher.plan_service, "serialize_issue", lambda key: {"key": key})
    monkeypatch.setattr(queue_watcher.plan_service, "prompt_payload", lambda issue: {
        **_payload(pull_requests=[{"url": "https://example.com/repo/pull/1", "status": "MERGED"}]),
        "ticket_key": issue["key"],
    })
    monkeypatch.setattr(settings, "watch_group_related", True)
    monkeypatch.setattr(settings, "watch_group_signals", "shared_pr")
    monkeypatch.setattr(settings, "watch_group_wait_minutes", 0)
    generate = AsyncMock()
    monkeypatch.setattr(queue_watcher.plan_service, "generate_multi", generate)
    result = await _sweep_as(other_db, active_db)
    generate.assert_not_awaited()
    assert [(o.ticket_key, o.reason) for o in result.skipped] == [
        (key, queue_watcher.SKIP_PLAN_IN_PROGRESS) for key in (KEY, other_key)
    ]
    assert await claims.find_one({"_id": KEY}) is None
    assert (await claims.find_one({"_id": other_key}))["owner"] == "single-worker"
