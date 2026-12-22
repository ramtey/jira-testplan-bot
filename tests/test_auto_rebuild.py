"""p3 auto re-run on build: a sweep run that closed on a wrong build is re-queued once the build lands.

Runs 243, 248, 249 and 258 closed with every mobile case Not Run
``wrong_build``; a person re-ran each by hand once the app was rebuilt, so the
ticket counted as hand-started. The watcher now re-queues such a run itself
(trigger ``auto_rebuild``), and only when the build check reads "included".
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from src.app.config import settings
from src.app.db.base import utcnow
from src.app.services import auto_rebuild, uat_runs
from src.app.services.auto_rebuild import LANDED, STILL_WRONG, UNREADABLE, UNVERIFIABLE, Verdict
from tests.test_uat_runs import API, MOBILE, PROFILES, TARGETS, _build, _live_plan, db  # noqa: F401



@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setattr(settings, "uat_auto_rebuild_enabled", True)
    monkeypatch.setattr(settings, "uat_auto_queue", True)
    monkeypatch.setattr(settings, "uat_auto_rebuild_max_per_ticket", 2)
    monkeypatch.setattr(settings, "uat_auto_rebuild_recheck_min", 5)
    monkeypatch.setattr(settings, "uat_auto_rebuild_max_age_hours", 72)
    monkeypatch.setattr(settings, "watch_status", "Ready to Test")
    monkeypatch.setattr(settings, "auto_post_status", "In Testing")


def _read(builds):
    async def fake_read(key, jira=None):
        return {"issue_type": "Story", "status": "In Testing", "dev_status_unavailable": False,
                "targets": TARGETS, "pr_count": 2, "builds": builds}
    return fake_read


async def _wrong_build_run(db, monkeypatch, *, trigger="sweep"):
    """A real run whose every case waits on a build, closed for review."""
    plan = await _live_plan(db)
    monkeypatch.setattr(uat_runs, "read_ticket_builds",
                        _read([_build(MOBILE, "not_included", "deployed 1234567 lacks the fix"),
                               _build(API, "not_included", "deployed 1234567 lacks the fix")]))
    run = await uat_runs.start_run(db, ticket_key="SK-1", profiles=PROFILES)
    assert run.status == "waiting_for_build"
    await db.uat_runs.update_one({"_id": run.id}, {"$set": {
        "status": "awaiting_review", "trigger": trigger, "active_ticket": None, "not_before": None}})
    return plan, await uat_runs.uat_run_repository.get(db, run.id)


class Stubs:
    def __init__(self, verdict=LANDED, status="In Testing"):
        self.verdict, self.status = verdict, status
        self.checks: list[tuple[int, list[str]]] = []
        self.statuses: list[str] = []

    async def check(self, db, run, case_ids):
        self.checks.append((run.id, case_ids))
        return Verdict(self.verdict, "stub")

    async def status_fn(self, key):
        self.statuses.append(key)
        return self.status


async def _sweep(db, stubs, **kw):
    return await auto_rebuild.sweep(db, check_fn=stubs.check, status_fn=stubs.status_fn, **kw)


@pytest.mark.asyncio
async def test_wrong_build_then_landed_requeues_once(db, monkeypatch):
    plan, run = await _wrong_build_run(db, monkeypatch)
    stubs = Stubs(LANDED)
    first = await _sweep(db, stubs)
    assert len(first.queued) == 1 and first.queued[0][0] == run.id
    new_id = first.queued[0][1]
    new = await uat_runs.uat_run_repository.get(db, new_id)
    assert new.trigger == "auto_rebuild" and new.requeued_from == run.id
    assert new.status == "queued" and new.plan_id == plan.id
    assert (await uat_runs.uat_run_repository.get(db, run.id)).status == "superseded"
    row = await db.uat_auto_rebuilds.find_one({"_id": run.id})
    assert row["state"] == "queued" and row["new_run_id"] == new_id and row["blocked_case_ids"]
    assert stubs.checks[0][1] == sorted(stubs.checks[0][1]) and len(stubs.checks[0][1]) == 4
    # Next sweep: nothing more, not even a check.
    second = await _sweep(db, stubs)
    assert second.queued == [] and len(stubs.checks) == 1
    assert "re-queued as run" in first.log_lines()[0]


@pytest.mark.asyncio
async def test_still_wrong_queues_nothing_and_backs_off(db, monkeypatch):
    _, run = await _wrong_build_run(db, monkeypatch)
    stubs = Stubs(STILL_WRONG)
    result = await _sweep(db, stubs)
    assert result.queued == [] and len(stubs.checks) == 1
    row = await db.uat_auto_rebuilds.find_one({"_id": run.id})
    assert row["state"] == "watching" and row["last_verdict"] == STILL_WRONG and row["checks"] == 1
    # Within the back-off window: no second check.
    await _sweep(db, stubs)
    assert len(stubs.checks) == 1
    # After it: checked again.
    later = utcnow() + timedelta(minutes=6)
    await _sweep(db, stubs, now=later)
    assert len(stubs.checks) == 2
    assert await db.uat_runs.count_documents({"trigger": "auto_rebuild"}) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", [UNVERIFIABLE, UNREADABLE])
async def test_unverifiable_is_never_landed(db, monkeypatch, verdict):
    _, run = await _wrong_build_run(db, monkeypatch)
    result = await _sweep(db, Stubs(verdict))
    assert result.queued == []
    assert await db.uat_runs.count_documents({}) == 1
    assert (await db.uat_auto_rebuilds.find_one({"_id": run.id}))["last_verdict"] == verdict


@pytest.mark.asyncio
async def test_ticket_left_testing_queues_nothing(db, monkeypatch):
    _, run = await _wrong_build_run(db, monkeypatch)
    stubs = Stubs(LANDED, status="Ready for UAT")
    result = await _sweep(db, stubs)
    assert result.queued == [] and stubs.checks == []
    assert any("not in testing" in why for _, why in result.skipped)


@pytest.mark.asyncio
async def test_ready_to_test_counts_as_testing(db, monkeypatch):
    await _wrong_build_run(db, monkeypatch)
    result = await _sweep(db, Stubs(LANDED, status="Ready To Test"))
    assert len(result.queued) == 1


@pytest.mark.asyncio
async def test_cap_reached_queues_nothing(db, monkeypatch):
    _, run = await _wrong_build_run(db, monkeypatch)
    await db.uat_auto_rebuilds.insert_many([
        {"_id": 9001, "ticket_key": "SK-1", "state": "queued"},
        {"_id": 9002, "ticket_key": "SK-1", "state": "queued"}])
    stubs = Stubs(LANDED)
    result = await _sweep(db, stubs)
    assert result.queued == [] and stubs.checks == []
    assert any("cap 2" in why for _, why in result.skipped)


@pytest.mark.asyncio
async def test_newer_run_exists_queues_nothing(db, monkeypatch):
    _, run = await _wrong_build_run(db, monkeypatch)
    await db.uat_runs.insert_one({"_id": run.id + 1, "ticket_key": "SK-1", "status": "approved",
                                  "trigger": "command", "plan_id": run.plan_id, "plan_version": 1,
                                  "progress_key": "pk", "created_at": utcnow()})
    stubs = Stubs(LANDED)
    result = await _sweep(db, stubs)
    assert result.queued == [] and stubs.checks == []
    assert any("is newer" in why for _, why in result.skipped)


@pytest.mark.asyncio
async def test_gap_worker_marks_hold_it(db, monkeypatch):
    _, run = await _wrong_build_run(db, monkeypatch)
    await db.case_results.insert_one({"_id": 77777, "run_id": run.id, "leg": "gap", "status": "not_run",
                                      "case_id": "zzz"})
    stubs = Stubs(LANDED)
    result = await _sweep(db, stubs)
    assert result.queued == [] and stubs.checks == []


@pytest.mark.asyncio
async def test_hand_started_run_is_left_alone(db, monkeypatch):
    await _wrong_build_run(db, monkeypatch, trigger="command")
    stubs = Stubs(LANDED)
    assert (await _sweep(db, stubs)).queued == [] and stubs.checks == []


@pytest.mark.asyncio
async def test_off_switches(db, monkeypatch):
    await _wrong_build_run(db, monkeypatch)
    monkeypatch.setattr(settings, "uat_auto_rebuild_enabled", False)
    stubs = Stubs(LANDED)
    assert (await _sweep(db, stubs)).reason == "disabled"
    monkeypatch.setattr(settings, "uat_auto_rebuild_enabled", True)
    monkeypatch.setattr(settings, "uat_auto_queue", False)
    assert (await _sweep(db, stubs)).reason == "disabled"
    assert stubs.checks == []


@pytest.mark.asyncio
async def test_dry_run_checks_and_writes_nothing(db, monkeypatch):
    await _wrong_build_run(db, monkeypatch)
    stubs = Stubs(LANDED)
    result = await _sweep(db, stubs, dry_run=True)
    assert result.queued == [] and len(result.checked) == 1
    assert await db.uat_auto_rebuilds.count_documents({}) == 0
    assert await db.uat_runs.count_documents({}) == 1
    assert any("dry run" in ln for ln in result.log_lines())


@pytest.mark.asyncio
async def test_plan_changed_refusal_releases_the_claim(db, monkeypatch):
    _, run = await _wrong_build_run(db, monkeypatch)
    await _live_plan(db, version=2)  # a newer plan is live: the sweep queues that one itself
    result = await _sweep(db, Stubs(LANDED))
    assert result.queued == []
    row = await db.uat_auto_rebuilds.find_one({"_id": run.id})
    assert row["state"] == "watching" and "plan_changed" in row["last_refusal"]


@pytest.mark.asyncio
async def test_check_build_reads_the_builds_like_a_round(db, monkeypatch):
    _, run = await _wrong_build_run(db, monkeypatch)
    blocked = await auto_rebuild.build_blocked_cases(db, run)
    assert len(blocked) == 4
    monkeypatch.setattr(uat_runs, "load_profiles", lambda path=None: PROFILES)
    monkeypatch.setattr(uat_runs, "read_ticket_builds",
                        _read([_build(MOBILE, "included"), _build(API, "included")]))
    assert (await auto_rebuild.check_build(db, run, blocked)).state == LANDED
    monkeypatch.setattr(uat_runs, "read_ticket_builds",
                        _read([_build(MOBILE, "included"), _build(API, "unverifiable", "deploy read 503")]))
    assert (await auto_rebuild.check_build(db, run, blocked)).state == UNVERIFIABLE
    monkeypatch.setattr(uat_runs, "read_ticket_builds",
                        _read([_build(MOBILE, "included"), _build(API, "not_included", "still old")]))
    assert (await auto_rebuild.check_build(db, run, blocked)).state == STILL_WRONG

    async def unreadable(key, jira=None):
        return {"dev_status_unavailable": True, "targets": [], "builds": []}
    monkeypatch.setattr(uat_runs, "read_ticket_builds", unreadable)
    assert (await auto_rebuild.check_build(db, run, blocked)).state == UNREADABLE


def test_judge_mobile_answers_and_wrong_line():
    routing = {
        "a": {"repos": ["r/app"], "builds": [{"repo": "r/app", "status": "unverified", "detail": "no plist"}]},
        "b": {"repos": ["r/web"]},
    }
    # A mobile case's own answer is used, not the repo's deploy; unverified wins.
    v = auto_rebuild.judge(["a", "b"], routing, [{"repo": "r/app", "status": "included"},
                                                   {"repo": "r/web", "status": "not_included"}])
    assert v.state == UNVERIFIABLE
    # Included but integ on another branch's build (n30) is still wrong.
    v = auto_rebuild.judge(["b"], routing, [{"repo": "r/web", "status": "included",
                                             "wrong_build": ["integ on featureforms-reskin"]}])
    assert v.state == STILL_WRONG
    routing["a"]["builds"][0]["status"] = "included"
    v = auto_rebuild.judge(["a", "b"], routing, [{"repo": "r/web", "status": "included"}])
    assert v.state == LANDED
