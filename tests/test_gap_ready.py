"""n51 gap-ready: intaken runs that tested nothing are announced once, batched."""
from __future__ import annotations

from datetime import timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from mongomock_motor import AsyncMongoMockClient

from src.app.config import settings
from src.app.db.base import utcnow
from src.app.services import gap_ready

pytestmark = pytest.mark.asyncio

THREAD = "mcp:launch:test-in-testing"


@pytest_asyncio.fixture
async def db():
    return AsyncMongoMockClient()[f"gap_ready_{uuid4().hex}"]


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    monkeypatch.setattr(settings, "watch_gap_ready_enabled", True)
    monkeypatch.setattr(settings, "watch_gap_ready_dry_run", False)
    monkeypatch.setattr(settings, "watch_gap_ready_thread_id", THREAD)
    monkeypatch.setattr(settings, "watch_gap_ready_max_age_hours", 72)


async def _moved(db, key, *, at=None):
    await db.auto_intake_events.insert_one(
        {"ticket_key": key, "action": "moved", "at": at or utcnow() - timedelta(hours=1)})


async def _run(db, run_id, key, *, status="awaiting_review", counts=None, legs=None,
               created=None, covered=None, cases=3):
    await db.uat_runs.insert_one({
        "_id": run_id, "ticket_key": key, "covered_keys": covered or [], "plan_id": 900 + run_id,
        "plan_version": 1, "progress_key": "pk", "status": status,
        "counts": counts if counts is not None else {"passed": 0, "failed": 0, "not_run": cases, "skipped": 0},
        "legs": legs or {}, "routing": {f"c{i}": {} for i in range(cases)},
        "created_at": created or utcnow() - timedelta(minutes=30), "updated_at": utcnow()})


async def _fake_gap(db, run):
    ids = list(run.routing)
    return {"total_cases": len(ids), "worker_case_ids": ids,
            "gap": [{"id": i, "code": "not_automatable"} for i in ids]}


class Sender:
    def __init__(self, result=None):
        self.calls: list[tuple[str, str]] = []
        self.result = result or gap_ready.SendResult(ok=True)

    async def __call__(self, thread_id, message):
        self.calls.append((thread_id, message))
        return self.result


async def test_eligible_detection(db):
    await _moved(db, "SK-1")
    await _run(db, 1, "SK-1")  # eligible: no legs, nothing tested
    await _run(db, 2, "SK-1", legs={"files": {"status": "finished"}})  # legs ran, all Not Run: eligible
    await _moved(db, "SK-2")
    await _run(db, 3, "SK-2", counts={"passed": 1, "failed": 0, "not_run": 2})  # tested
    await _run(db, 4, "SK-2", counts={"passed": 0, "failed": 1, "not_run": 2})  # tested
    await _run(db, 5, "SK-9")  # never intaken
    await _moved(db, "SK-3")
    await _run(db, 6, "SK-3", status="running")
    await _run(db, 7, "SK-3", created=utcnow() - timedelta(hours=5))  # before the move
    await _run(db, 8, "SK-3", created=utcnow() - timedelta(days=10))  # too old
    await _moved(db, "SK-4")
    await _run(db, 9, "SK-4")
    await db.case_results.insert_one({"_id": 1, "run_id": 9, "leg": "gap", "status": "passed"})
    await _moved(db, "SK-5")
    await _run(db, 10, "SK-5")
    await db.case_results.insert_one({"_id": 2, "run_id": 10, "leg": "web", "status": "failed"})
    await _moved(db, "SK-6")
    await _run(db, 11, "OTHER-1", covered=["OTHER-1", "SK-6"])  # group plan covering an intaken key
    await _moved(db, "SK-7")
    await _run(db, 12, "SK-7")

    async def gap_fn(db_, run):
        if run.id == 12:
            return {"total_cases": 3, "worker_case_ids": [], "gap": []}
        return await _fake_gap(db_, run)

    ready, skipped = await gap_ready.find_ready(db, gap_fn=gap_fn)
    # 3, 4 and 10 tested something and still hold a gap: partial (p3).
    assert [r.run_id for r in ready] == [1, 2, 3, 4, 10, 11]
    assert {r.run_id: r.kind for r in ready} == {1: "zero", 2: "zero", 3: "partial", 4: "partial",
                                                 10: "partial", 11: "zero"}
    assert dict(skipped) == {9: "already has gap marks", 12: "no case a gap worker can try"}
    assert "no runner leg" in ready[0].why and "not_automatable x3" in ready[0].why
    assert "leg `files` (finished) reported every case Not Run" in ready[1].why


async def test_dedupe_across_two_sweeps(db):
    await _moved(db, "SK-1")
    await _run(db, 1, "SK-1")
    send = Sender()
    first = await gap_ready.sweep(db, gap_fn=_fake_gap, send=send)
    assert first.sent == [1]
    second = await gap_ready.sweep(db, gap_fn=_fake_gap, send=send)
    assert second.sent == [] and len(send.calls) == 1
    row = await db.gap_ready_dispatches.find_one({"_id": 1})
    assert row["state"] == "sent" and row["sent_at"] and row["thread_id"] == THREAD
    assert "run 1" in row["message"]
    # A new run on the next sweep is announced on its own.
    await _run(db, 2, "SK-1")
    third = await gap_ready.sweep(db, gap_fn=_fake_gap, send=send)
    assert third.sent == [2] and len(send.calls) == 2
    assert "run 1," not in send.calls[1][1]


async def test_batches_one_message_per_sweep(db):
    for i, key in enumerate(["SK-1", "SK-2", "SK-3"], start=1):
        await _moved(db, key)
        await _run(db, i, key, cases=2 + i)
    send = Sender()
    result = await gap_ready.sweep(db, gap_fn=_fake_gap, send=send)
    assert result.sent == [1, 2, 3]
    assert len(send.calls) == 1
    thread, msg = send.calls[0]
    assert thread == THREAD
    for key, run_id, plan, n in [("SK-1", 1, 901, 3), ("SK-2", 2, 902, 4), ("SK-3", 3, 903, 5)]:
        assert f"[{key}](https://skyslope.atlassian.net/browse/{key})" in msg
        assert f"run {run_id}, plan {plan} v1, {n} cases" in msg
    for must in ("read-only gap worker", "0 heavy slots", "below 38", "sysctl -n vm.loadavg",
                 "Only 1 MCP-leg worker", "No Jira or Slack writes", "Never pass a ticket"):
        assert must in msg


async def test_flag_off_does_nothing(db, monkeypatch):
    monkeypatch.setattr(settings, "watch_gap_ready_enabled", False)
    await _moved(db, "SK-1")
    await _run(db, 1, "SK-1")
    send = Sender()
    result = await gap_ready.sweep(db, gap_fn=_fake_gap, send=send)
    assert result.reason == gap_ready.SKIP_DISABLED and result.log_lines() == []
    assert send.calls == [] and await db.gap_ready_dispatches.count_documents({}) == 0


async def test_no_thread_sends_nothing(db, monkeypatch):
    monkeypatch.setattr(settings, "watch_gap_ready_thread_id", "")
    await _moved(db, "SK-1")
    await _run(db, 1, "SK-1")
    send = Sender()
    result = await gap_ready.sweep(db, gap_fn=_fake_gap, send=send)
    assert result.reason == gap_ready.SKIP_NO_THREAD and send.calls == []


@pytest.mark.parametrize("via", ["setting", "argument", "cli_force"])
async def test_dry_run_logs_and_writes_nothing(db, monkeypatch, via):
    await _moved(db, "SK-1")
    await _run(db, 1, "SK-1")
    kwargs = {}
    if via == "setting":
        monkeypatch.setattr(settings, "watch_gap_ready_dry_run", True)
    elif via == "argument":
        kwargs["dry_run"] = True
    else:
        monkeypatch.setattr(settings, "watch_gap_ready_enabled", False)
        kwargs.update(dry_run=True, force=True)
    send = Sender()
    result = await gap_ready.sweep(db, gap_fn=_fake_gap, send=send, **kwargs)
    assert send.calls == [] and await db.gap_ready_dispatches.count_documents({}) == 0
    assert [r.run_id for r in result.ready] == [1]
    lines = result.log_lines()
    assert lines[0].startswith("gap-ready (dry run) would send to")
    assert any("[SK-1](https://skyslope.atlassian.net/browse/SK-1)" in ln for ln in lines)
    # A later live sweep still announces it.
    monkeypatch.setattr(settings, "watch_gap_ready_enabled", True)
    monkeypatch.setattr(settings, "watch_gap_ready_dry_run", False)
    live = await gap_ready.sweep(db, gap_fn=_fake_gap, send=send)
    assert live.sent == [1]


async def test_failed_send_is_retried(db):
    await _moved(db, "SK-1")
    await _run(db, 1, "SK-1")
    bad = Sender(gap_ready.SendResult(ok=False, detail="t3 thread send exited 1: no server"))
    result = await gap_ready.sweep(db, gap_fn=_fake_gap, send=bad)
    assert result.sent == [] and "will retry" in result.error
    assert await db.gap_ready_dispatches.count_documents({}) == 0
    good = Sender()
    assert (await gap_ready.sweep(db, gap_fn=_fake_gap, send=good)).sent == [1]


async def test_timed_out_send_is_never_resent(db):
    await _moved(db, "SK-1")
    await _run(db, 1, "SK-1")
    maybe = Sender(gap_ready.SendResult(ok=False, maybe_sent=True, detail="timed out"))
    result = await gap_ready.sweep(db, gap_fn=_fake_gap, send=maybe)
    assert "send_unknown" in result.error
    assert (await db.gap_ready_dispatches.find_one({"_id": 1}))["state"] == "send_unknown"
    again = Sender()
    assert (await gap_ready.sweep(db, gap_fn=_fake_gap, send=again)).sent == []
    assert again.calls == []


async def test_claimed_elsewhere_is_not_sent(db):
    """Two sweeps overlapping: the run another sweep already claimed is left to it."""
    await _moved(db, "SK-1")
    await _run(db, 1, "SK-1")
    await _run(db, 2, "SK-1")
    real_find = gap_ready.find_ready

    async def racing_find(db_, **kw):
        ready, skipped = await real_find(db_, **kw)
        await db_.gap_ready_dispatches.insert_one({"_id": 1, "state": "claimed"})
        return ready, skipped

    gap_ready_find = gap_ready.find_ready
    gap_ready.find_ready = racing_find
    try:
        send = Sender()
        result = await gap_ready.sweep(db, gap_fn=_fake_gap, send=send)
    finally:
        gap_ready.find_ready = gap_ready_find
    assert result.sent == [2] and "run 1," not in send.calls[0][1]


async def test_send_via_t3_reports_missing_binary(monkeypatch):
    monkeypatch.setattr(settings, "watch_gap_ready_t3_bin", "/nonexistent/t3")
    out = await gap_ready.send_via_t3(THREAD, "hi")
    assert out.ok is False and out.maybe_sent is False and "could not start" in out.detail


# --- p3 (SK-3504): partial runs -------------------------------------------------


def _partial_gap(covered: int, worker: list[str], blocked: list[str] | None = None):
    async def gap_fn(db, run):
        gap = ([{"id": i, "code": "missing_fixture", "worker_can_try": True} for i in worker]
               + [{"id": i, "code": "pr_not_merged", "worker_can_try": False} for i in blocked or []])
        return {"total_cases": covered + len(gap), "covered": covered, "worker_case_ids": list(worker),
                "gap": gap, "counts": {"passed": covered, "failed": 0}}
    return gap_fn


async def test_zero_run_still_announces_as_before(db):
    await _moved(db, "SK-1")
    await _run(db, 1, "SK-1")
    send = Sender()
    result = await gap_ready.sweep(db, gap_fn=_fake_gap, send=send)
    assert result.sent == [1]
    msg = send.calls[0][1]
    assert "with nothing tested by the automated runner" in msg and "Why nothing ran" in msg
    assert "partial" not in msg
    assert (await db.gap_ready_dispatches.find_one({"_id": 1}))["kind"] == "zero"


async def test_partial_with_gap_announces_once(db):
    await _moved(db, "SK-1")
    await _run(db, 1, "SK-1", counts={"passed": 4, "failed": 1, "not_run": 2, "skipped": 0},
               legs={"files": {"status": "finished"}}, cases=7)
    gap_fn = _partial_gap(5, ["edge_cases:1", "happy_path:3"], blocked=["regression_checklist:0"])
    send = Sender()
    first = await gap_ready.sweep(db, gap_fn=gap_fn, send=send)
    assert first.sent == [1] and len(send.calls) == 1
    msg = send.calls[0][1]
    assert "partial: 5 of 8 covered, gap: `edge_cases:1`, `happy_path:3` (2 a worker can try)" in msg
    assert "part of the plan tested by the automated runner (partial)" in msg
    assert "4 passed, 1 failed" in msg and "missing_fixture x2" in msg
    row = await db.gap_ready_dispatches.find_one({"_id": 1})
    assert row["kind"] == "partial" and row["covered"] == 5 and row["state"] == "sent"
    assert row["worker_case_ids"] == ["edge_cases:1", "happy_path:3"]
    # No duplicate on the next sweep.
    second = await gap_ready.sweep(db, gap_fn=gap_fn, send=send)
    assert second.sent == [] and len(send.calls) == 1


async def test_partial_seen_only_in_results_counts_too(db):
    """Counts not refreshed yet, but a leg's pass is recorded: still partial, not zero."""
    await _moved(db, "SK-1")
    await _run(db, 1, "SK-1")
    await db.case_results.insert_one({"_id": 5, "run_id": 1, "leg": "web", "status": "passed"})
    ready, _ = await gap_ready.find_ready(db, gap_fn=_partial_gap(1, ["c1", "c2"]))
    assert [(r.run_id, r.kind) for r in ready] == [(1, "partial")]


async def test_partial_with_no_gap_is_quiet(db):
    await _moved(db, "SK-1")
    await _run(db, 1, "SK-1", counts={"passed": 3, "failed": 0, "not_run": 2, "skipped": 0})
    # The gap holds only cases nobody can fix by testing.
    ready, skipped = await gap_ready.find_ready(db, gap_fn=_partial_gap(3, [], blocked=["a", "b"]))
    assert ready == [] and skipped == []
    send = Sender()
    assert (await gap_ready.sweep(db, gap_fn=_partial_gap(3, [], blocked=["a", "b"]), send=send)).sent == []
    assert send.calls == []


async def test_fully_covered_is_quiet(db):
    await _moved(db, "SK-1")
    await _run(db, 1, "SK-1", counts={"passed": 3, "failed": 0, "not_run": 0, "skipped": 0})
    send = Sender()
    result = await gap_ready.sweep(db, gap_fn=_partial_gap(3, []), send=send)
    assert result.sent == [] and send.calls == [] and result.skipped == []


async def test_mixed_batch_says_how_many_of_each(db):
    await _moved(db, "SK-1")
    await _run(db, 1, "SK-1")
    await _moved(db, "SK-2")
    await _run(db, 2, "SK-2", counts={"passed": 1, "failed": 0, "not_run": 2, "skipped": 0})

    async def gap_fn(db_, run):
        if run.id == 1:
            return await _fake_gap(db_, run)
        return await _partial_gap(1, ["x", "y"])(db_, run)

    send = Sender()
    result = await gap_ready.sweep(db, gap_fn=gap_fn, send=send)
    assert result.sent == [1, 2]
    assert "(1 tested nothing, 1 partial)" in send.calls[0][1]


async def test_partial_gap_list_is_trimmed(db):
    await _moved(db, "SK-1")
    await _run(db, 1, "SK-1", counts={"passed": 1, "failed": 0, "not_run": 20, "skipped": 0})
    ids = [f"c{i}" for i in range(20)]
    ready, _ = await gap_ready.find_ready(db, gap_fn=_partial_gap(1, ids))
    line = ready[0].line()
    assert "`c11`" in line and "`c12`" not in line and "(+8 more)" in line
