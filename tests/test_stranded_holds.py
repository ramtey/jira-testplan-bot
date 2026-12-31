"""Tickets the watcher held for a related ticket, then lost (SK-3261, 2026-12-11).

SK-3261 reached Ready To Test at 12:14 PT. Its merged PR named a sibling
still on its way, so the 12:19 and 12:26 sweeps held it (`awaiting_related`).
The hold recorded nothing. At 12:31 a person moved it to In Testing, it left
the queue, and no sweep looked at it again: the In Testing sweep only posts
plans that exist and logged `no_own_plan`, and `fetch-plan.sh` said "no plan
posted, generated or generating", which was false.

Pinned here: the hold is recorded and cleared; the In Testing sweep plans a
ticket it was owed, exactly once, under the watcher's lease; and a held
ticket reads as pending with its reason.
"""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.app.config import settings
from src.app.db.base import utcnow
from src.app.db.models.plan import GeneratedPlan, PlanFormat
from src.app.db.models.run import Run, RunStatus, RunType
from src.app.repositories import related_hold_repository
from src.app.services import auto_post, live_plan, queue_watcher

from .test_auto_post import PLAN_BODY
from .test_queue_watcher import PR42, _related_payload
from .test_watcher_claims import KEY, _store_plan, watchers  # noqa: F401  (fixture)

pytestmark = pytest.mark.asyncio

SIB = "QA-2"
QUEUE, TESTING = "Ready to Test", "In Testing"


class FakeJira:
    """Jira as the watcher reads it: statuses, the PRs, and recent moves."""

    def __init__(self):
        self.status = {KEY: QUEUE, SIB: "In Progress"}
        # Both tickets' PR is PR42, titled with both keys: the SK-3261 shape.
        self.payloads = {
            k: {**_related_payload(PR42, title=f"{KEY} {SIB}: fix the order totals"), "ticket_key": k}
            for k in (KEY, SIB)
        }
        self.left_queue: set[str] = set()
        self.left_error: Exception | None = None
        self.left_calls: list[str] = []

    async def search_project_issues(self, project, status, *, all_pages=False):
        return [SimpleNamespace(key=k) for k, s in self.status.items() if s == status]

    async def search_keys_entered_status(self, project, status, **_kw):
        return [k for k, s in self.status.items() if s == status]

    async def get_issue(self, key):
        return {"key": key}

    async def get_issue_status_detail(self, key):
        s = self.status[key]
        return s, "done" if s == "Done" else "indeterminate"

    async def get_issue_status(self, key):
        return self.status[key]

    async def left_status_recently(self, key, status, *, within_hours):
        self.left_calls.append(key)
        if self.left_error:
            raise self.left_error
        return key in self.left_queue

    async def get_comments(self, key):
        return []

    def move(self, key, status):
        if self.status[key] == QUEUE:
            self.left_queue.add(key)
        self.status[key] = status


@pytest.fixture
def jira(monkeypatch):
    fake = FakeJira()
    monkeypatch.setattr(queue_watcher, "JiraClient", lambda: fake)
    monkeypatch.setattr(queue_watcher, "_github_hold_reason", AsyncMock(return_value=None))
    monkeypatch.setattr(queue_watcher, "alert_no_pr_tickets", lambda _r: [])
    monkeypatch.setattr(queue_watcher.plan_service, "serialize_issue", lambda issue: issue)
    monkeypatch.setattr(queue_watcher.plan_service, "prompt_payload",
                        lambda ser: fake.payloads[ser["key"]])
    # The watcher posts its own plans only in the queue (AUTO_POST_ON_QUEUE);
    # what is pinned here is the In Testing sweep's post.
    monkeypatch.setattr(auto_post, "note_watcher_plan", AsyncMock(return_value=None))
    for name, value in {
        "watch_status": QUEUE, "auto_post_status": TESTING, "auto_post_on_queue": False,
        "uat_auto_queue": False, "watch_group_related": True,
        "watch_group_signals": "shared_pr,shared_branch,issue_link,parent_child",
        "watch_group_max_tickets": 6, "watch_group_wait_minutes": 60,
        "watch_require_merged_pr": True, "watch_retry_cooldown_hours": 6,
        "watch_max_per_cycle": 3, "auto_post_lookback_hours": 24,
    }.items():
        monkeypatch.setattr(settings, name, value)
    return fake


@pytest.fixture
def posting(watchers, monkeypatch):  # noqa: F811
    """Stub the Jira write; the post records the comment like the real one."""
    _db, _other, active_db = watchers

    async def post(*args, **kwargs):
        await active_db.get().generated_plans.update_one(
            {"_id": 1}, {"$set": {"jira_comment_id": "stub-comment", "posted_at": utcnow()}},
        )
        return {"recorded": True, "comment_id": "stub-comment"}

    write = AsyncMock(side_effect=post)
    monkeypatch.setattr(auto_post, "_verify_plan", AsyncMock(
        return_value=(PLAN_BODY, {"modified": False}, None),
    ))
    monkeypatch.setattr(auto_post.uat_readiness, "fetch_readiness", AsyncMock(return_value={}))
    monkeypatch.setattr(auto_post, "render_jira_text", AsyncMock(return_value="Stub plan"))
    monkeypatch.setattr(auto_post.plan_posting, "post_one", write)
    return write


@pytest.fixture
def generation(watchers, monkeypatch):  # noqa: F811
    _db, _other, active_db = watchers

    async def generate(*args, **kwargs):
        await _store_plan(active_db.get())
        return {**PLAN_BODY, "plan_id": 1}

    mock = AsyncMock(side_effect=generate)
    monkeypatch.setattr(queue_watcher.plan_service, "generate_single", mock)
    return mock


async def _sweep(db, active_db, *, post=False):
    token = active_db.set(db)
    try:
        sweep = queue_watcher.sweep_auto_post if post else queue_watcher.sweep_once
        return await sweep(projects=["QA"])
    finally:
        active_db.reset(token)


async def _cycle(db, active_db):
    """One watcher cycle: the queue sweep, then the In Testing sweep."""
    return await _sweep(db, active_db), await _sweep(db, active_db, post=True)


# --- the SK-3261 timeline ----------------------------------------------------


async def test_held_then_moved_to_testing_is_planned_once_and_posted(
    watchers, jira, posting, generation,
):
    db, _other, active_db = watchers

    # T+5, T+12: in the queue, held for the sibling its PR names.
    first, _ = await _cycle(db, active_db)
    assert [(o.ticket_key, o.reason) for o in first.outcomes] == [
        (KEY, queue_watcher.SKIP_AWAITING_RELATED)
    ]
    hold = await related_hold_repository.get(db, ticket_key=KEY)
    assert hold["waiting_for"] == [SIB] and hold["group_keys"] == [KEY]
    assert hold["expires_at"] - hold["since"] == timedelta(minutes=60)
    await _cycle(db, active_db)
    again = await related_hold_repository.get(db, ticket_key=KEY)
    assert (again["since"], again["expires_at"]) == (hold["since"], hold["expires_at"])
    generation.assert_not_awaited()

    # Held is pending, with its reason: never "no plan".
    res = await live_plan.resolve(db, KEY, with_pending=True)
    assert res.counted is None and res.pending["state"] == "held"
    assert res.pending["waiting_for"] == [SIB]
    assert res.pending["message"].startswith(f"held for related ticket {SIB} until ")

    # T+17: a person moves it to In Testing. The queue sweep no longer sees
    # it; the In Testing sweep finds no plan to post and plans it.
    jira.move(KEY, TESTING)
    queued, posted = await _cycle(db, active_db)
    assert queued.outcomes == []
    generation.assert_awaited_once()
    assert [(o.ticket_key, o.action) for o in posted.planned] == [(KEY, "generated")]
    assert "the watcher held it for QA-2" in posted.planned[0].detail
    assert [(o.ticket_key, o.action) for o in posted.outcomes] == [(KEY, auto_post.POSTED)]
    posting.assert_awaited_once()
    assert await related_hold_repository.get(db, ticket_key=KEY) is None
    assert await db[queue_watcher.PLAN_CLAIMS].count_documents({}) == 0

    # The next sweep has a live plan: nothing generated or posted again.
    _, later = await _cycle(db, active_db)
    assert later.planned == []
    assert [o.reason for o in later.outcomes] == [auto_post.SKIP_ALREADY_LIVE]
    generation.assert_awaited_once()
    posting.assert_awaited_once()
    res = await live_plan.resolve(db, KEY, with_pending=True)
    assert res.counted.plan.id == 1 and res.pending is None


async def test_a_dry_run_records_no_hold_and_generates_nothing(watchers, jira, generation):
    db, _other, active_db = watchers
    token = active_db.set(db)
    try:
        result = await queue_watcher.sweep_once(projects=["QA"], dry_run=True)
        assert [o.reason for o in result.outcomes] == [queue_watcher.SKIP_AWAITING_RELATED]
        assert await related_hold_repository.get(db, ticket_key=KEY) is None
        await related_hold_repository.record(db, ticket_key=KEY, waiting_for=[SIB],
                                             group_keys=[KEY], wait_minutes=60)
        jira.move(KEY, TESTING)
        posted = await queue_watcher.sweep_auto_post(projects=["QA"], dry_run=True)
    finally:
        active_db.reset(token)
    assert [(o.action, o.reason) for o in posted.planned] == [("generated", "dry_run")]
    generation.assert_not_awaited()
    assert await related_hold_repository.get(db, ticket_key=KEY) is not None


# --- never twice ---------------------------------------------------------------


async def test_two_in_testing_sweeps_at_once_generate_once(watchers, jira, posting, monkeypatch):
    db, other_db, active_db = watchers
    await related_hold_repository.record(db, ticket_key=KEY, waiting_for=[SIB],
                                         group_keys=[KEY], wait_minutes=60)
    jira.move(KEY, TESTING)
    release = asyncio.Event()

    async def generate(*args, **kwargs):
        await release.wait()
        await _store_plan(active_db.get())
        return {**PLAN_BODY, "plan_id": 1}

    mock = AsyncMock(side_effect=generate)
    monkeypatch.setattr(queue_watcher.plan_service, "generate_single", mock)
    async with asyncio.timeout(10):
        workers = [asyncio.create_task(_sweep(d, active_db, post=True)) for d in (db, other_db)]
        try:
            done, _ = await asyncio.wait(workers, return_when=asyncio.FIRST_COMPLETED)
            loser = done.pop().result()
            # Turned away by the posting lease or the plan lease, never planned.
            assert not any(o.action == "generated" for o in loser.planned)
            assert {o.reason for o in loser.planned} <= {queue_watcher.SKIP_PLAN_IN_PROGRESS}
        finally:
            release.set()
            results = await asyncio.gather(*workers)
    mock.assert_awaited_once()
    assert sum(o.action == "generated" for r in results for o in r.planned) == 1
    posting.assert_awaited_once()


async def test_a_queue_watcher_holding_the_lease_is_waited_for(watchers, jira, generation):
    db, _other, active_db = watchers
    await related_hold_repository.record(db, ticket_key=KEY, waiting_for=[SIB],
                                         group_keys=[KEY], wait_minutes=60)
    await db[queue_watcher.PLAN_CLAIMS].insert_one({
        "_id": KEY, "owner": "other-watcher", "claimed_at": utcnow(),
        "expires_at": utcnow() + timedelta(minutes=60),
    })
    jira.move(KEY, TESTING)
    posted = await _sweep(db, active_db, post=True)
    generation.assert_not_awaited()
    assert [(o.action, o.reason) for o in posted.planned] == [
        ("skipped", queue_watcher.SKIP_PLAN_IN_PROGRESS)
    ]
    assert "the watcher started generating" in posted.planned[0].detail


async def test_a_run_already_in_flight_is_waited_for(watchers, jira, generation):
    """A person's Generate (or Pull to testing) started a run with no plan yet."""
    db, _other, active_db = watchers
    await related_hold_repository.record(db, ticket_key=KEY, waiting_for=[SIB],
                                         group_keys=[KEY], wait_minutes=60)
    run = Run(id=5, user_id=1, run_type=RunType.test_plan, status=RunStatus.ok,
              ticket_keys=[KEY], model="stub", llm_provider="stub", latency_ms=0)
    await db.runs.insert_one(run.to_doc())
    jira.move(KEY, TESTING)
    posted = await _sweep(db, active_db, post=True)
    generation.assert_not_awaited()
    assert [o.reason for o in posted.planned] == [queue_watcher.SKIP_PLAN_IN_PROGRESS]
    assert "run 5 started generating" in posted.planned[0].detail


# --- hold expiry ---------------------------------------------------------------


async def _expire(db):
    await db[related_hold_repository.COLLECTION].update_one(
        {"_id": KEY}, {"$set": {"expires_at": utcnow() - timedelta(minutes=1)}},
    )


async def test_an_expired_hold_in_the_queue_plans_alone_and_clears(
    watchers, jira, generation,
):
    db, _other, active_db = watchers
    await _sweep(db, active_db)
    assert await related_hold_repository.get_active(db, ticket_key=KEY) is not None
    await _expire(db)
    # Expired: no longer a hold, so no longer pending.
    assert await related_hold_repository.get_active(db, ticket_key=KEY) is None
    assert (await live_plan.resolve(db, KEY, with_pending=True)).pending is None
    # Jira agrees the wait is over: it entered the queue more than 60 min ago.
    jira.search_keys_entered_status = AsyncMock(return_value=[])
    result = await _sweep(db, active_db)
    generation.assert_awaited_once()
    assert [o.action for o in result.outcomes] == ["generated"]
    assert await related_hold_repository.get(db, ticket_key=KEY) is None


async def test_an_expired_hold_still_marks_a_ticket_that_left_the_queue(
    watchers, jira, posting, generation,
):
    """Expired is not "never held": it left the queue while held, and the
    plan it was owed was never written."""
    db, _other, active_db = watchers
    await _sweep(db, active_db)
    await _expire(db)
    jira.status[KEY] = TESTING  # moved without Jira's history saying so
    _, posted = await _cycle(db, active_db)
    generation.assert_awaited_once()
    assert jira.left_calls == []  # the record alone was the evidence
    assert [o.action for o in posted.outcomes] == [auto_post.POSTED]


async def test_a_hold_that_expired_starts_over_when_held_again(watchers):  # noqa: F811
    db, _other, _active = watchers
    old = utcnow() - timedelta(hours=3)
    first = await related_hold_repository.record(db, ticket_key=KEY, waiting_for=[SIB],
                                                 group_keys=[KEY], wait_minutes=60, now=old)
    again = await related_hold_repository.record(db, ticket_key=KEY, waiting_for=[SIB],
                                                 group_keys=[KEY], wait_minutes=60)
    assert again["since"] > first["since"]
    assert again["expires_at"] > utcnow()
    assert await related_hold_repository.purge_older_than(db, days=7) == 0
    await related_hold_repository.record(db, ticket_key="QA-9", waiting_for=[SIB], group_keys=["QA-9"],
                                         wait_minutes=60, now=utcnow() - timedelta(days=9))
    assert await related_hold_repository.purge_older_than(db, days=7) == 1


# --- the pending report --------------------------------------------------------


async def test_pending_names_the_hold_and_generating_outranks_it(watchers):  # noqa: F811
    db, _other, _active = watchers
    await related_hold_repository.record(db, ticket_key=KEY, waiting_for=["QA-3", SIB],
                                         group_keys=[KEY], wait_minutes=60)
    pending = await live_plan.pending_plan(db, KEY)
    assert pending["state"] == "held"
    assert pending["message"].startswith("held for related ticket QA-2, QA-3 until ")
    assert pending["until"] and pending["since"]

    await db[queue_watcher.PLAN_CLAIMS].insert_one({
        "_id": KEY, "owner": "w", "claimed_at": utcnow(),
        "expires_at": utcnow() + timedelta(minutes=60),
    })
    assert (await live_plan.pending_plan(db, KEY))["state"] == "generating"


async def test_a_plan_generated_but_not_posted_outranks_the_hold(watchers):  # noqa: F811
    db, _other, _active = watchers
    await related_hold_repository.record(db, ticket_key=KEY, waiting_for=[SIB],
                                         group_keys=[KEY], wait_minutes=60)
    await _store_plan(db)
    pending = await live_plan.pending_plan(db, KEY)
    assert pending["state"] == "generated_not_posted"


# --- owed without a hold, and not owed ----------------------------------------


async def test_a_ticket_that_went_through_the_queue_unplanned_is_planned(
    watchers, jira, posting, generation,
):
    """No hold record: it crossed the queue between two sweeps, or before
    holds were recorded. It left the queue recently and nothing was ever
    attempted, so it is owed a plan."""
    db, _other, active_db = watchers
    jira.payloads[KEY] = {**_related_payload(PR42), "ticket_key": KEY}
    jira.move(KEY, TESTING)
    _, posted = await _cycle(db, active_db)
    generation.assert_awaited_once()
    assert "left Ready to Test within" in posted.planned[0].detail
    assert [o.action for o in posted.outcomes] == [auto_post.POSTED]


@pytest.mark.parametrize("case", ["never_in_queue", "attempted_before", "jira_error"])
async def test_no_plan_is_generated_without_evidence_it_was_owed(
    watchers, jira, generation, case,
):
    db, _other, active_db = watchers
    jira.status[KEY] = TESTING
    if case == "attempted_before":
        jira.left_queue.add(KEY)
        run = Run(id=9, user_id=1, run_type=RunType.test_plan, status=RunStatus.error,
                  ticket_keys=[KEY], model="stub", llm_provider="stub", latency_ms=10,
                  created_at=utcnow() - timedelta(days=2))
        await db.runs.insert_one(run.to_doc())
    if case == "jira_error":
        jira.left_error = RuntimeError("jira down")
    posted = await _sweep(db, active_db, post=True)
    generation.assert_not_awaited()
    assert [o.reason for o in posted.outcomes] == [auto_post.SKIP_NO_OWN_PLAN]
    if case == "jira_error":
        # Could not tell is said, never read as "not owed" or "owed".
        assert [(o.action, o.reason) for o in posted.planned] == [
            ("failed", "stranded_check_failed")
        ]
    else:
        assert posted.planned == []


# --- group semantics -------------------------------------------------------------


async def test_a_sibling_that_reached_the_queue_is_planned_with_it(
    watchers, jira, monkeypatch,
):
    """The sibling arrives in the queue after the held ticket left for
    testing. The queue sweep waits for the In Testing sweep, which plans the
    two together, as `related_tickets` would have in one queue."""
    db, _other, active_db = watchers
    await _sweep(db, active_db)  # held
    jira.move(KEY, TESTING)
    jira.status[SIB] = QUEUE

    single = AsyncMock()
    multi = AsyncMock(return_value={**PLAN_BODY, "plan_id": 2, "batch_host_key": KEY})
    post = AsyncMock(return_value=auto_post.AutoPostOutcome(KEY, auto_post.POSTED, plan_id=2))
    monkeypatch.setattr(queue_watcher.plan_service, "generate_single", single)
    monkeypatch.setattr(queue_watcher.plan_service, "generate_multi", multi)
    queued, posted = None, None
    token = active_db.set(db)
    try:
        queued = await queue_watcher.sweep_once(projects=["QA"])
        monkeypatch.setattr(auto_post, "auto_post_own_plan", AsyncMock(side_effect=[
            auto_post.AutoPostOutcome(KEY, auto_post.SKIPPED, auto_post.SKIP_NO_OWN_PLAN), post.return_value,
        ]))
        posted = await queue_watcher.sweep_auto_post(projects=["QA"])
    finally:
        active_db.reset(token)

    assert [(o.ticket_key, o.reason) for o in queued.outcomes] == [
        (SIB, queue_watcher.SKIP_AWAITING_RELATED)
    ]
    assert "held, then moved on" in queued.outcomes[0].detail
    single.assert_not_awaited()
    multi.assert_awaited_once()
    assert sorted(t.ticket_key for t in multi.await_args.args[0]) == [KEY, SIB]
    assert sorted(o.ticket_key for o in posted.planned) == [KEY, SIB]
    assert [o.action for o in posted.outcomes] == [auto_post.POSTED]
    for k in (KEY, SIB):
        assert await related_hold_repository.get(db, ticket_key=k) is None


async def test_a_sibling_still_on_its_way_is_not_waited_for_once_in_testing(
    watchers, jira, posting, generation,
):
    db, _other, active_db = watchers
    await _sweep(db, active_db)
    jira.move(KEY, TESTING)  # SIB is still In Progress
    _, posted = await _cycle(db, active_db)
    generation.assert_awaited_once()
    assert [o.ticket_key for o in posted.planned] == [KEY]


async def test_a_ticket_planned_meanwhile_by_a_person_is_left_alone(watchers, jira, generation):
    db, _other, active_db = watchers
    await _sweep(db, active_db)
    jira.move(KEY, TESTING)
    # A person generated a plan for it (say, a batch from the UI) that is not
    # the ticket's own, so auto-post reports no_own_plan.
    run = Run(id=3, user_id=1, run_type=RunType.test_plan, status=RunStatus.ok,
              ticket_keys=[KEY, "QA-8"], model="stub", llm_provider="stub", latency_ms=100)
    await db.runs.insert_one(run.to_doc())
    await db.generated_plans.insert_one(GeneratedPlan(
        id=3, run_id=3, format=PlanFormat.json, body=json.dumps(PLAN_BODY), case_count=1,
    ).to_doc())
    posted = await _sweep(db, active_db, post=True)
    generation.assert_not_awaited()
    assert [o.reason for o in posted.planned] == [queue_watcher.SKIP_ALREADY_PLANNED]
    assert await related_hold_repository.get(db, ticket_key=KEY) is None


async def test_left_the_queue_asks_jira_with_changed_from_after():
    """`CHANGED FROM ... AFTER`, never `DURING` (it rounds relative bounds)."""
    from unittest.mock import patch

    from src.app import jira_client as jc

    sent = {}

    class _Resp:
        status_code = 200

        def __init__(self, issues):
            self._issues = issues

        def json(self):
            return {"issues": self._issues}

        def raise_for_status(self):
            pass

    class _Client:
        issues: list = [{"key": "SK-3261"}]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None):
            sent["jql"] = json["jql"]
            return _Resp(self.issues)

    with patch.object(jc, "retrying_client", lambda **_: _Client()):
        client = jc.JiraClient()
        assert await client.left_status_recently("sk-3261", "Ready To Test", within_hours=26)
        assert sent["jql"] == 'key = SK-3261 AND status CHANGED FROM "Ready To Test" AFTER -26h'
        _Client.issues = []
        assert not await client.left_status_recently("SK-3261", "Ready To Test", within_hours=26)
        with pytest.raises(ValueError):
            await client.left_status_recently("SK-1 OR project = X", "Ready To Test", within_hours=1)
