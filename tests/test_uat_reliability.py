"""Races across independent run snapshots and interrupted writes. No live services."""
import asyncio
import os
import socket
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from src.app.db import crud
from src.app.db.base import utcnow
from src.app.repositories import uat_run_repository as repo
from src.app.services import uat_dispatch, uat_gap, uat_review, uat_runs
from src.app.services.ticket_signoff import TicketSignoff
from src.app.services.uat_runs import RunRefused
from tests.test_uat_dispatch import ALL_IN, _builds, _claim, _queued, always_open  # noqa: F401
from tests.test_uat_review import TrackerJira, _checked, _finish_rounds, _finished_run, _transition
from tests.test_uat_runs import PROFILES, FakeJira, _live_plan, _pass, _start, api, db  # noqa: F401

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize("winner", ["reject", "approve", "signoff", "override"])
async def test_delayed_decision_cannot_post_over_another_writer(db, monkeypatch, winner):
    run = await _finished_run(db, monkeypatch)
    stale = await repo.get(db, run.id)
    jira, moves = TrackerJira(), []
    entered, resume = asyncio.Event(), asyncio.Event()

    async def deploy(key):
        entered.set()
        await resume.wait()
        return {"needs_confirmation": False}

    late = asyncio.create_task(uat_review.approve(
        db, stale, next_step="pass-to-uat", notes=None, jira=jira,
        transition=_transition(moves), deploy_check_fn=deploy))
    await asyncio.wait_for(entered.wait(), 3)
    if winner == "reject":
        await uat_review.reject(db, run, notes="no")
    elif winner == "approve":
        await uat_review.approve(db, run, next_step="pass-to-uat", notes=None,
                                 jira=jira, transition=_transition(moves))
    elif winner == "signoff":
        await uat_gap.close_for_signoff(db, ticket_key=run.ticket_key, outcome="pass")
    else:
        await uat_review.record_override(db, run, case_id="happy_path:0", status="not_run",
                                         note="needs login", not_run_code="missing_fixture")
    resume.set()
    with pytest.raises(RunRefused) as exc:
        await late
    assert exc.value.status == 409
    current = await repo.get(db, run.id)
    assert current.status == {"reject": "rejected", "override": "awaiting_review"}.get(winner, "approved")
    assert len(jira.comments) == len(moves) == int(winner == "approve")
    assert bool(await _checked(db, current)) == (winner in {"approve", "signoff"})


async def test_live_approval_excludes_concurrent_resume_and_stale_rejection(db, monkeypatch):
    run = await _finished_run(db, monkeypatch)
    stale = await repo.get(db, run.id)
    jira, moves = TrackerJira(), []
    entered, resume = asyncio.Event(), asyncio.Event()

    async def transition(*args):
        entered.set()
        await resume.wait()
        return await _transition(moves)(*args)

    task = asyncio.create_task(uat_review.approve(
        db, run, next_step="pass-to-uat", notes=None, jira=jira, transition=transition))
    await asyncio.wait_for(entered.wait(), 5)
    partial = await repo.get(db, run.id)
    try:
        with pytest.raises(RunRefused, match="already being posted"):
            await uat_review.approve(db, partial, next_step=None, notes=None, jira=jira, transition=transition)
        with pytest.raises(RunRefused):
            await uat_review.reject(db, stale, notes="late")
    finally:
        resume.set()
        await task
    assert len(jira.comments) == len(moves) == 1


async def test_resume_checks_live_plan_and_never_repeats_comment(db, monkeypatch):
    run = await _finished_run(db, monkeypatch)
    jira, moves = TrackerJira(), []
    run = await uat_review.approve(db, run, next_step="pass-to-uat", notes=None,
                                   jira=jira, transition=_transition(moves, fail_once=True))
    await _live_plan(db, version=2)
    with pytest.raises(RunRefused) as err:
        await uat_review.approve(db, run, next_step=None, notes=None, jira=jira, transition=_transition(moves))
    assert err.value.code == "stale_plan" and not moves and len(jira.comments) == 1


@pytest.mark.parametrize("via_ticket", [True, False])
async def test_retry_syncs_case_flags_before_completion(db, monkeypatch, via_ticket):
    run = await _finished_run(db, monkeypatch)
    jira = TrackerJira()

    async def decide():
        if via_ticket:
            return await uat_gap.close_for_signoff(db, ticket_key=run.ticket_key, outcome="pass")
        return await uat_review.approve(db, await repo.get(db, run.id), next_step=None, notes=None, jira=jira)

    with monkeypatch.context() as patch:
        patch.setattr(type(db.case_results), "update_many", AsyncMock(side_effect=TimeoutError("offline")))
        with pytest.raises(TimeoutError):
            await decide()
    partial = await repo.get(db, run.id)
    assert partial.tracker["outcome"] not in ("posted", "signed_off")
    assert not await _checked(db, run) and not jira.comments
    if via_ticket:
        with pytest.raises(RunRefused):
            await uat_review.reject(db, partial, notes=None)
    await decide()
    done = await repo.get(db, run.id)
    assert done.tracker["outcome"] == ("signed_off" if via_ticket else "posted")
    assert "happy_path:0" in await _checked(db, run)


async def test_zero_marks_or_later_clear_cannot_sign_off(db, monkeypatch):
    run = await _finished_run(db, monkeypatch)
    await uat_review.record_override(db, run, case_id="happy_path:0", status="not_run",
                                     not_run_code="missing_fixture", note="not verified")
    with pytest.raises(RunRefused) as exc:
        await uat_gap.close_for_signoff(db, ticket_key=run.ticket_key, outcome="pass")
    assert exc.value.code == "no_case_marks"
    assert (await repo.get(db, run.id)).status == "awaiting_review"
    assert not await db.case_results.count_documents({"review_approved": True})


class SignoffJira:
    def __init__(self, fail):
        self.fail = fail
        self.calls = []
        self.status, self.who, self.comment = "In Testing", None, None

    def step(self, name):
        self.calls.append(name)
        if name == self.fail:
            self.fail = None
            raise TimeoutError(name)

    async def upload_attachments(self, *args):
        self.step("upload")
        return [{"id": "a1", "content": "url", "filename": "proof.png"}]

    async def enrich_attachments_with_media_ids(self, uploads):
        self.step("media")
        return uploads

    async def post_qa_pass_comment(self, *args, signoff_id):
        self.comment = {"id": "42", "signoff_id": signoff_id}
        self.step("comment")
        return self.comment

    async def find_signoff_comment(self, key, operation_id):
        assert operation_id == self.comment["signoff_id"]
        return self.comment

    async def get_issue_status(self, key):
        return self.status

    async def list_transitions(self, key):
        return [{"id": "3", "to": {"name": "Done"}}]

    async def transition_issue(self, key, transition):
        self.status = "Done"
        self.step("move")

    async def signoff_status(self, key):
        return self.status, self.who

    async def assign_issue(self, key, account):
        self.who = account
        self.step("assign")


@pytest.mark.parametrize("fail", ["media", "comment", "move", "assign", "flags"])
async def test_interrupted_ticket_resumes_after_durable_receipts(db, monkeypatch, fail):
    run = await _finished_run(db, monkeypatch)
    jira = SignoffJira(fail)
    action = TicketSignoff(jira, "Done", (), "dev", "QA passed", [], [("proof.png", b"x", "image/png")])

    async def sign():
        return await uat_gap.close_for_signoff(db, ticket_key=run.ticket_key, outcome="pass", action=action)

    with monkeypatch.context() as patch:
        if fail == "flags":
            patch.setattr(type(db.case_results), "update_many", AsyncMock(side_effect=TimeoutError("flags")))
        with pytest.raises(TimeoutError):
            await sign()
    partial = await repo.get(db, run.id)
    assert partial.status == "signing_off" and not uat_gap.signed_off(partial)
    assert not await _checked(db, run)
    with pytest.raises(RunRefused):
        await uat_gap.close_for_signoff(db, ticket_key=run.ticket_key, outcome="fail")
    out = await sign()
    assert out["ticket_result"] == {"id": "42", "assignee": "dev", "status": "Done"}
    assert [jira.calls.count(step) for step in ("upload", "comment", "move", "assign")] == [1, 1, 1, 1]
    assert uat_gap.signed_off(await repo.get(db, run.id)) and await _checked(db, run)


async def test_round_and_attempt_are_bound_even_on_spool_replay(db, monkeypatch, api):
    await _live_plan(db)
    run = await _start(db, monkeypatch)
    url = f"/uat-runs/{run.id}/legs/mobile/results"
    old = run.legs["mobile"]["attempt_id"]
    late = _pass("happy_path:0", client_id="old", attempt_id=old)
    assert (await api.post(url, json=_pass("happy_path:0"))).status_code == 422
    for leg in run.legs:
        run = await uat_runs.finalize_leg(db, run, leg, {})
    run = await uat_runs.route_round(db, run, profiles=PROFILES)
    attempt = run.legs["mobile"]["attempt_id"]
    assert run.rounds == 2 and old != attempt
    assert (await api.post(url, json=late)).status_code == 409
    failure = {**late, "client_id": "fresh", "status": "failed", "attempt_id": attempt}
    assert (await api.post(url, json=failure)).json()["recorded"]
    run = await uat_runs.finalize_leg(db, run, "mobile", {})
    assert (await api.post(url, json={**late, "attempt_id": attempt})).status_code == 409
    run = await _finish_rounds(db, run)
    assert run.status == "awaiting_review"
    assert (await api.post(url, json=late)).status_code == 409
    assert (await api.post(url, json={**failure, "status": "passed"})).status_code == 409
    assert (await api.post(url, json=failure)).json()["duplicate"]
    assert (await uat_runs.run_view(db, run))["counts"]["failed"] == 1
    await uat_review.record_override(db, run, case_id="happy_path:0", status="passed")
    await uat_review.reject(db, run, notes=None)
    assert (await api.post(url, json=late)).status_code == 409
    assert (await api.post(url, json=failure)).json()["duplicate"]


@pytest.mark.parametrize("close", ["cancel", "finish"])
async def test_leg_closure_while_evidence_is_checked_wins(db, monkeypatch, close):
    await _live_plan(db)
    run = await _start(db, monkeypatch)
    old = await repo.get(db, run.id)

    async def interrupt(*args):
        if close == "cancel":
            await uat_runs.cancel(db, run, reason="stop")
        else:
            await uat_runs.finalize_leg(db, run, "mobile", {})

    monkeypatch.setattr(uat_runs, "check_backend_evidence", interrupt)
    with pytest.raises(RunRefused):
        await uat_runs.record_result(db, old, leg="mobile", payload=_pass(
            "happy_path:0", attempt_id=old.legs["mobile"]["attempt_id"]))
    assert not await db.case_results.count_documents({"source": "runner"})


async def test_finalize_flushes_accepted_result_before_filling_missing_cases(db, monkeypatch):
    await _live_plan(db)
    run = await _start(db, monkeypatch)
    original = crud.insert
    entered, resume = asyncio.Event(), asyncio.Event()

    async def pause(db, row, **kw):
        if getattr(row, "source", None) == "runner" and not entered.is_set():
            entered.set()
            await resume.wait()
        return await original(db, row, **kw)

    monkeypatch.setattr(crud, "insert", pause)
    task = asyncio.create_task(uat_runs.record_result(db, run, leg="mobile", payload=_pass(
        "happy_path:0", attempt_id=run.legs["mobile"]["attempt_id"])))
    await asyncio.wait_for(entered.wait(), 3)
    try:
        await uat_runs.finalize_leg(db, run, "mobile", {})
    finally:
        resume.set()
        await task
    assert await db.case_results.count_documents({"case_id": "happy_path:0"}) == 1
    assert (await db.case_results.find_one({"case_id": "happy_path:0"}))["status"] == "passed"


@pytest.mark.parametrize("change", ["plan", "status"])
async def test_known_mismatch_stops_even_if_cancellation_times_out(db, monkeypatch, change):
    await _live_plan(db)
    run = await _start(db, monkeypatch)
    if change == "plan":
        live = await _live_plan(db, version=2)
    monkeypatch.setattr(repo, "save", AsyncMock(side_effect=TimeoutError("write failed")))
    result = await uat_runs.should_continue(db, run, jira=FakeJira(status="Done"))
    checks = result["checks"]
    assert not result["continue"] and checks["cancellation_pending"] and "write failed" in checks["cancellation_error"]
    if change == "plan":
        assert checks["plan_live"] is False and checks["live_plan_id"] == live.id
    else:
        assert checks["ticket_status"] == "Done"


async def test_generation_checked_release_and_single_recovery(db, monkeypatch, api):
    _builds(monkeypatch, ALL_IN)
    run = await _queued(db)
    claim = await _claim(db)
    path = f"/uat-dispatch/release/{run.id}"
    payload = {"generation": claim["generation"]}
    assert (await api.post(path, json={})).status_code == 422
    assert (await api.post(path, json=payload)).json()["released"]
    assert (await repo.get(db, run.id)).lease["expires_at"] is not None
    results = await asyncio.gather(uat_dispatch.reap_expired(db), uat_dispatch.reap_expired(db))
    assert sorted(results) == [[], [run.id]]
    second = await _claim(db)
    assert second["generation"] != claim["generation"]
    assert not (await api.post(path, json=payload)).json()["released"]
    assert (await repo.get(db, run.id)).lease["generation"] == second["generation"]
    await uat_dispatch.release(db, run.id, generation=second["generation"])
    assert await uat_dispatch.reap_expired(db) == [run.id]
    done = await repo.get(db, run.id)
    assert done.rounds == 2 and done.status == "awaiting_review" and done.active_ticket is None


@pytest.mark.parametrize("kind", ["legacy", "manual", "active", "recent", "leased"])
async def test_repair_only_stranded_dispatches(db, monkeypatch, kind):
    _builds(monkeypatch, ALL_IN)
    run = await _queued(db)
    await _claim(db)
    changes = {"lease": None, "updated_at": utcnow() - timedelta(days=1)}
    if kind == "manual":
        changes["trigger"] = "command"
    if kind == "recent":
        changes["updated_at"] = utcnow()
    if kind in ("active", "leased"):
        changes.update({"legs.mobile.host": socket.gethostname(), "legs.mobile.pid": os.getpid(),
                        "legs.mobile.status": "running"})
    if kind == "leased":
        changes["lease"] = {"expires_at": utcnow() - timedelta(hours=1)}
    await db.uat_runs.update_one({"_id": run.id}, {"$set": changes, "$unset": {"dispatched": "", "revision": ""}})
    assert await uat_dispatch.reap_expired(db) == ([run.id] if kind == "legacy" else [])
    assert (await repo.get(db, run.id)).status == ("queued" if kind == "legacy" else "running")


async def test_newer_run_does_not_hide_receipts_of_an_unfinished_signoff(db, monkeypatch):
    run = await _finished_run(db, monkeypatch)
    jira = SignoffJira("move")
    action = TicketSignoff(jira, "Done", (), "dev", "QA passed", [], [])

    async def sign():
        return await uat_gap.close_for_signoff(db, ticket_key=run.ticket_key, outcome="pass", action=action)

    with pytest.raises(TimeoutError):
        await sign()
    newer = {**await db.uat_runs.find_one({"_id": run.id}), "_id": run.id + 1, "status": "awaiting_review",
             "revision": 0, "review": {}, "tracker": {}}
    await db.uat_runs.insert_one(newer)
    await sign()
    assert jira.calls.count("comment") == 1
    for run_id in (run.id, run.id + 1):
        assert uat_gap.signed_off(await repo.get(db, run_id))


async def test_retry_matches_although_the_override_line_has_a_new_time(db, monkeypatch):
    run = await _finished_run(db, monkeypatch)
    jira = SignoffJira("move")

    async def sign(minute, base="QA passed"):
        return await uat_gap.close_for_signoff(
            db, ticket_key=run.ticket_key, outcome="pass", action=TicketSignoff(
                jira, "Done", (), "dev", f"{base}\n\nproceeded at 10:{minute} UTC", [], [], request_note=base))

    with pytest.raises(TimeoutError):
        await sign("01")
    with pytest.raises(RunRefused) as err:  # the first note is already on the ticket
        await sign("02", base="another note")
    assert err.value.code == "signoff_pending"
    await sign("02")
    assert jira.calls.count("comment") == 1 and uat_gap.signed_off(await repo.get(db, run.id))


async def test_request_can_be_corrected_until_something_reached_jira(db, monkeypatch):
    run = await _finished_run(db, monkeypatch)
    jira = SignoffJira("upload")
    proof = [("proof.png", b"x", "image/png")]

    async def sign(note):
        return await uat_gap.close_for_signoff(db, ticket_key=run.ticket_key, outcome="pass",
                                               action=TicketSignoff(jira, "Done", (), "dev", note, [], proof))

    with pytest.raises(TimeoutError):
        await sign("typo")
    assert (await repo.get(db, run.id)).status == "signing_off"
    await sign("fixed")
    assert jira.calls.count("comment") == 1 and uat_gap.signed_off(await repo.get(db, run.id))


@pytest.mark.parametrize("answers,continues", [
    ([{"continue": False, "retryable": True}, {"continue": True}], True),
    ([{"continue": False, "retryable": True}] * 3, False),
    ([{"continue": False, "reason": "ticket moved"}], False),
])
async def test_unavailable_check_pauses_within_a_bound(monkeypatch, answers, continues):
    from src.uat_mcp import server

    check, sleep = AsyncMock(side_effect=answers), AsyncMock()
    monkeypatch.setattr(server, "_check_continue", check)
    monkeypatch.setattr(server.asyncio, "sleep", sleep)
    assert (await server._continue({}))["continue"] is continues
    assert check.await_count == len(answers) and sleep.await_count == len(answers) - 1
