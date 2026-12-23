"""p3 retest on re-entry: a failed ticket that comes back to testing gets one fresh run.

SK-2994, 2026-12-22. Sweep run 288 on plan 965 was closed by pass-ticket
(fail) at 10:12:07 PT and the ticket moved In Testing -> In Progress six
seconds later. The developer merged ios-client #205 and moved it back (In
Progress -> Ready for Code Reveiw -> Ready To Test at 16:03:30, then
auto-intake to In Testing at 16:06:31). The plan sweep said already_has_plan,
``queue_run`` found run 288 on plan 965 and returned None, and the dispatcher
had nothing due: the retest would have been started by hand.

The watcher now queues one run (trigger ``retest_reentry``) for such a ticket.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.app.config import settings
from src.app.db.base import utcnow
from src.app.services import auto_rebuild, retest_reentry, uat_gap, uat_runs
from tests.test_uat_runs import (  # noqa: F401
    API, MOBILE, PROFILES, _build, _live_plan, _start, api, db,
)

PT = timezone(timedelta(hours=-8))


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setattr(settings, "uat_retest_reentry_enabled", True)
    monkeypatch.setattr(settings, "uat_auto_queue", True)
    monkeypatch.setattr(settings, "uat_retest_max_per_ticket", 3)
    monkeypatch.setattr(settings, "uat_retest_max_age_days", 14)
    monkeypatch.setattr(settings, "watch_status", "Ready to Test")
    monkeypatch.setattr(settings, "auto_post_status", "In Testing")


def _jira_time(dt: datetime) -> str:
    """Jira's changelog format, in PT like the live SK-2994 history."""
    return dt.astimezone(PT).strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}-0800"


async def _failed_run(db, monkeypatch, *, outcome="fail", trigger="sweep"):
    """Run 288's shape: a sweep run on the live plan, closed through pass-ticket."""
    plan = await _live_plan(db)
    run = await _start(db, monkeypatch, builds=[_build(MOBILE, "unverified", "no deploy-state source"),
                                               _build(API, "unverified")])
    await db.uat_runs.update_one({"_id": run.id}, {"$set": {
        "status": "awaiting_review", "trigger": trigger, "active_ticket": None, "not_before": None}})
    closed = await uat_gap.close_for_signoff(db, ticket_key="SK-1", outcome=outcome)
    assert [c["run_id"] for c in closed["closed"]] == [run.id]
    run = await uat_runs.uat_run_repository.get(db, run.id)
    assert run.status == "approved" and run.status_reason == f"reviewed through pass-ticket ({outcome})"
    return plan, run


def _moves_after(run, *, came_back=True, status="In Testing"):
    """SK-2994's changelog around a run that closed at `closed`."""
    closed = retest_reentry.closed_at(run)
    moves = [
        {"at": _jira_time(closed - timedelta(hours=1)), "from": "Ready To Test", "to": "In Testing"},
        {"at": _jira_time(closed + timedelta(seconds=6)), "from": "In Testing", "to": "In Progress"},
    ]
    if came_back:
        moves += [
            {"at": _jira_time(closed + timedelta(hours=5, minutes=40)), "from": "In Progress",
             "to": "Ready for Code Reveiw"},
            {"at": _jira_time(closed + timedelta(hours=5, minutes=51)), "from": "Ready for Code Reveiw",
             "to": "Ready To Test"},
            {"at": _jira_time(closed + timedelta(hours=5, minutes=54)), "from": "Ready To Test",
             "to": "In Testing"},
        ]
    return {"status": status, "moves": moves}


class Stubs:
    def __init__(self, moves, in_testing=("SK-1",)):
        self.moves, self.in_testing = moves, set(in_testing)
        self.reads: list[str] = []

    async def in_testing_fn(self):
        return self.in_testing

    async def moves_fn(self, key):
        self.reads.append(key)
        return self.moves


async def _sweep(db, stubs, **kw):
    return await retest_reentry.sweep(db, in_testing_fn=stubs.in_testing_fn, moves_fn=stubs.moves_fn, **kw)


@pytest.mark.asyncio
async def test_run_288_shape_failed_then_came_back_queues_one_retest(db, monkeypatch):
    plan, run = await _failed_run(db, monkeypatch)
    stubs = Stubs(_moves_after(run))
    first = await _sweep(db, stubs)
    assert len(first.queued) == 1 and first.queued[0][:1] == (run.id,)
    new = await uat_runs.uat_run_repository.get(db, first.queued[0][1])
    assert new.trigger == "retest_reentry" and new.requeued_from == run.id
    assert new.status == "queued" and new.plan_id == plan.id
    # Passes before the move back to Ready To Test (not the In Testing hop) do not count.
    entry = retest_reentry.closed_at(run) + timedelta(hours=5, minutes=51)
    assert abs((retest_reentry._aware(new.passes_since) - entry).total_seconds()) < 1
    row = await db.uat_retests.find_one({"_id": run.id})
    assert row["state"] == "queued" and row["new_run_id"] == new.id
    assert row["entry_from"] == "Ready for Code Reveiw" and row["entry_to"] == "Ready To Test"
    assert "came back to testing after run" in first.log_lines()[0]
    # Next sweep: nothing more, not even a changelog read.
    second = await _sweep(db, stubs)
    assert second.queued == [] and stubs.reads == ["SK-1"]
    assert await db.uat_runs.count_documents({"trigger": "retest_reentry"}) == 1


@pytest.mark.asyncio
async def test_never_left_testing_is_not_a_reentry(db, monkeypatch):
    _, run = await _failed_run(db, monkeypatch)
    closed = retest_reentry.closed_at(run)
    # Only a hop between the two testing statuses after the run closed.
    moves = {"status": "In Testing", "moves": [
        {"at": _jira_time(closed - timedelta(hours=2)), "from": "In Progress", "to": "Ready To Test"},
        {"at": _jira_time(closed + timedelta(hours=1)), "from": "Ready To Test", "to": "In Testing"}]}
    result = await _sweep(db, Stubs(moves))
    assert result.queued == []
    assert any("has not come back" in why for _, why in result.skipped)


@pytest.mark.asyncio
async def test_passed_ticket_is_never_retested(db, monkeypatch):
    _, run = await _failed_run(db, monkeypatch, outcome="pass")
    stubs = Stubs(_moves_after(run))
    assert (await _sweep(db, stubs)).queued == [] and stubs.reads == []


@pytest.mark.asyncio
async def test_ticket_not_in_testing_reads_no_changelog(db, monkeypatch):
    _, run = await _failed_run(db, monkeypatch)
    stubs = Stubs(_moves_after(run), in_testing=())
    assert (await _sweep(db, stubs)).queued == [] and stubs.reads == []


@pytest.mark.asyncio
async def test_status_moved_on_between_reads_queues_nothing(db, monkeypatch):
    _, run = await _failed_run(db, monkeypatch)
    result = await _sweep(db, Stubs(_moves_after(run, status="Ready for UAT")))
    assert result.queued == [] and any("not in testing" in why for _, why in result.skipped)


@pytest.mark.asyncio
async def test_held_reentry_is_skipped_and_a_later_one_is_not(db, monkeypatch):
    _, run = await _failed_run(db, monkeypatch)
    moves = _moves_after(run)
    entry_at = moves["moves"][3]["at"]
    await db.uat_retests.insert_one({"_id": run.id, "ticket_key": "SK-1", "state": "held",
                                     "entry_at": entry_at, "reason": "Lead QA retesting by hand"})
    held = await _sweep(db, Stubs(moves))
    assert held.queued == [] and any("held for this re-entry" in why for _, why in held.skipped)
    assert await db.uat_runs.count_documents({}) == 1
    # It failed again by hand and came back later: that re-entry is not held.
    closed = retest_reentry.closed_at(run)
    moves["moves"] += [
        {"at": _jira_time(closed + timedelta(hours=7)), "from": "In Testing", "to": "In Progress"},
        {"at": _jira_time(closed + timedelta(hours=9)), "from": "In Progress", "to": "Ready To Test"}]
    later = await _sweep(db, Stubs(moves))
    assert len(later.queued) == 1


@pytest.mark.asyncio
async def test_cap_reached_queues_nothing(db, monkeypatch):
    _, run = await _failed_run(db, monkeypatch)
    await db.uat_retests.insert_many([{"_id": 9000 + i, "ticket_key": "SK-1", "state": "queued"}
                                      for i in range(3)])
    stubs = Stubs(_moves_after(run))
    result = await _sweep(db, stubs)
    assert result.queued == [] and stubs.reads == []
    assert any("cap 3" in why for _, why in result.skipped)


@pytest.mark.asyncio
async def test_newer_run_exists_queues_nothing(db, monkeypatch):
    _, run = await _failed_run(db, monkeypatch)
    await db.uat_runs.insert_one({"_id": run.id + 1, "ticket_key": "SK-1", "status": "cancelled",
                                  "trigger": "command", "plan_id": run.plan_id, "plan_version": 1,
                                  "progress_key": "pk", "created_at": utcnow(), "updated_at": utcnow()})
    stubs = Stubs(_moves_after(run))
    result = await _sweep(db, stubs)
    assert result.queued == [] and stubs.reads == []


@pytest.mark.asyncio
async def test_hand_started_run_is_left_alone(db, monkeypatch):
    _, run = await _failed_run(db, monkeypatch, trigger="command")
    stubs = Stubs(_moves_after(run))
    assert (await _sweep(db, stubs)).queued == [] and stubs.reads == []


@pytest.mark.asyncio
async def test_new_plan_live_is_refused_and_backs_off(db, monkeypatch):
    _, run = await _failed_run(db, monkeypatch)
    await _live_plan(db, version=2)  # regenerated: the sweep queues v2 itself
    stubs = Stubs(_moves_after(run))
    result = await _sweep(db, stubs)
    assert result.queued == [] and any("plan_changed" in why for _, why in result.skipped)
    row = await db.uat_retests.find_one({"_id": run.id})
    assert row["state"] == "watching" and "plan_changed" in row["last_refusal"]
    await _sweep(db, stubs)
    assert stubs.reads == ["SK-1"]  # backing off: no second read
    await _sweep(db, stubs, now=utcnow() + timedelta(minutes=31))
    assert stubs.reads == ["SK-1", "SK-1"]


@pytest.mark.asyncio
async def test_off_switches(db, monkeypatch):
    _, run = await _failed_run(db, monkeypatch)
    stubs = Stubs(_moves_after(run))
    monkeypatch.setattr(settings, "uat_retest_reentry_enabled", False)
    assert (await _sweep(db, stubs)).reason == "disabled"
    monkeypatch.setattr(settings, "uat_retest_reentry_enabled", True)
    monkeypatch.setattr(settings, "uat_auto_queue", False)
    assert (await _sweep(db, stubs)).reason == "disabled"
    assert stubs.reads == [] and await db.uat_runs.count_documents({}) == 1


@pytest.mark.asyncio
async def test_dry_run_reads_and_writes_nothing(db, monkeypatch):
    _, run = await _failed_run(db, monkeypatch)
    result = await _sweep(db, Stubs(_moves_after(run)), dry_run=True)
    assert result.queued == [] and len(result.checked) == 1
    assert "would queue a retest" in result.checked[0][1]
    assert await db.uat_retests.count_documents({}) == 0
    assert await db.uat_runs.count_documents({}) == 1
    assert any("dry run" in ln for ln in result.log_lines())


@pytest.mark.asyncio
async def test_unreadable_testing_statuses_queue_nothing(db, monkeypatch):
    _, run = await _failed_run(db, monkeypatch)

    async def boom():
        raise RuntimeError("jira down")

    result = await retest_reentry.sweep(db, in_testing_fn=boom, moves_fn=Stubs({}).moves_fn)
    assert result.queued == [] and "unreadable" in result.error


@pytest.mark.asyncio
async def test_passes_before_reentry_do_not_skip_the_retest(db, monkeypatch, api):
    """Run 288's gap pass on happy_path:0 was approved by the fail sign-off;
    on the retest it was on the build that failed, so the case runs again."""
    plan = await _live_plan(db)
    r = await api.post(f"/plans/{plan.id}/results", json={"case_id": "happy_path:0", "status": "passed"})
    assert r.status_code == 200, r.text
    run = await _start(db, monkeypatch)
    assert run.routing["happy_path:0"]["skipped"]["code"] == "already_passed"
    run.passes_since = utcnow() + timedelta(seconds=1)
    assert "happy_path:0" not in await uat_runs.already_passed(db, run)
    run.passes_since = utcnow() - timedelta(hours=1)
    assert "happy_path:0" in await uat_runs.already_passed(db, run)


def test_fail_closed_shapes():
    from src.app.db.models.uat_run import UatRun

    base = {"ticket_key": "SK-2994", "plan_id": 965, "plan_version": 1, "progress_key": "SK-2994:2-3-1-5"}
    assert retest_reentry.fail_closed(UatRun(**base, status="approved", review={
        "decision": "approved", "signoff": {"source": "pass-ticket", "outcome": "fail"}}))
    assert retest_reentry.fail_closed(UatRun(**base, status="approved", review={
        "decision": "approved", "next_step": "fail-to-in-progress"}))
    assert not retest_reentry.fail_closed(UatRun(**base, status="approved", review={
        "decision": "approved", "next_step": "pass-to-uat"}))
    assert not retest_reentry.fail_closed(UatRun(**base, status="rejected", review={"decision": "rejected"}))


def test_last_entry_on_the_live_sk_2994_history():
    moves = [
        {"at": "2026-12-22T09:44:23.257-0800", "from": "Ready for Code Reveiw", "to": "Ready To Test"},
        {"at": "2026-12-22T09:47:23.177-0800", "from": "Ready To Test", "to": "In Testing"},
        {"at": "2026-12-22T10:12:13.466-0800", "from": "In Testing", "to": "In Progress"},
        {"at": "2026-12-22T15:52:12.999-0800", "from": "In Progress", "to": "Ready for Code Reveiw"},
        {"at": "2026-12-22T16:03:30.196-0800", "from": "Ready for Code Reveiw", "to": "Ready To Test"},
        {"at": "2026-12-22T16:06:31.434-0800", "from": "Ready To Test", "to": "In Testing"},
    ]
    entry = retest_reentry.last_entry(moves, {"ready to test", "in testing"})
    assert entry["at"] == "2026-12-22T16:03:30.196-0800"
    closed = retest_reentry.parse_time("2026-12-22T18:12:07.828000+00:00")  # run 288's review.at
    assert entry["at_dt"] > closed
    assert retest_reentry.parse_time("2026-12-22T16:03:30.196-0800") == datetime(
        2026, 12, 23, 0, 3, 30, 196000, tzinfo=timezone.utc)


def test_a_retest_that_closes_on_a_wrong_build_is_rebuilt_like_a_sweep_run():
    assert "retest_reentry" in auto_rebuild.SOURCE_TRIGGERS
