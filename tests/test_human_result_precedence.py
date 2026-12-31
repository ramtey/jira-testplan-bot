"""An agent's Not Run never overrides a person's verdict.

Why this file exists
--------------------
SK-3320, plan 884, 2026-12-08. A tester passed five cases in the checklist
after UAT run 202 had started. Thirteen minutes later the run's router wrote
``not_run`` for all 22 cases, those five included. Then:

* ``GET /plans/884/results`` showed the five as Not Run, while ``checked_ids``
  still had them ticked: the results view took the latest row, the checked set
  skipped the unapproved agent row. Two readers, two answers.
* Passing them again returned ``changed: false`` and wrote nothing, because
  ``record_marks`` short-circuited on the checked set, so the results view
  stayed Not Run. Only clear-then-pass fixed it.
* Approving the run would have made it worse: approval marks every agent row
  of the run ``review_approved``, and the fold treated an approved Not Run as
  an untick, so the five human passes would have vanished from the checklist.

Not Run means "no evidence", not a verdict. The precedence is now decided in
one place (``case_states``) that both readers use:

* a person's result and a legacy mark always count;
* an agent's pass or fail counts once its run is approved;
* an agent's Not Run never counts, approved or not. It is shown beside the
  case's effective result as ``pending`` and replaces nothing.
"""

from __future__ import annotations

import json

import pytest

from src.app.db.models.case_result import CaseResult
from src.app.repositories import test_plan_progress_repository, uat_run_repository
from src.app.repositories.test_plan_progress_repository import counts_towards_checked, fold
from src.app.services import uat_review, uat_runs
from tests.test_uat_review import TrackerJira, _transition
from tests.test_uat_runs import _live_plan, _start, api, db  # noqa: F401

# Cases a person passes in the checklist after the run started (the five of
# plan 884, at this plan's size).
HUMAN_PASSED = ["happy_path:0", "edge_cases:0", "regression_checklist:0"]


def _router_not_run(case_id, approved=False):
    return CaseResult(
        progress_key="SK-1:X", case_id=case_id, status="not_run", source="router",
        not_run={"code": "no_runner_profile", "detail": "no runner profile covers it"},
        actor={"kind": "agent", "name": "router"}, review_approved=approved, run_id=202,
    )


def _human(case_id, status):
    return CaseResult(progress_key="SK-1:X", case_id=case_id, status=status,
                      source="ui", actor={"kind": "human"})


async def _results(api, plan_id):
    r = await api.get(f"/plans/{plan_id}/results")
    assert r.status_code == 200
    return {x["case_id"]: x for x in r.json()["results"]}


async def _checked(db, key):
    view = await test_plan_progress_repository.get_progress(db, progress_key=key)
    return set(json.loads(view.checked_ids)) if view else set()


async def _assert_agree(db, api, plan_id, key):
    """The invariant: a case is checked exactly when its shown result is a counting pass."""
    shown = await _results(api, plan_id)
    passed = {c for c, x in shown.items() if x["status"] == "passed" and x["counts"]}
    assert passed == await _checked(db, key)


# --- The fold -----------------------------------------------------------------


def test_an_agent_not_run_never_counts_even_once_approved():
    assert not counts_towards_checked(_router_not_run("happy_path:0"))
    assert not counts_towards_checked(_router_not_run("happy_path:0", approved=True))


def test_an_approved_router_not_run_does_not_untick_a_human_pass():
    results = [_human("happy_path:0", "passed"), _router_not_run("happy_path:0", approved=True)]
    assert fold([], results) == ["happy_path:0"]


def test_an_approved_router_not_run_does_not_untick_a_legacy_mark():
    assert fold(["happy_path:0"], [_router_not_run("happy_path:0", approved=True)]) == ["happy_path:0"]


def test_a_persons_own_not_run_in_review_is_still_a_decision():
    """A reviewer's override is a person's call, so it unticks, as a clear would."""
    results = [
        _human("happy_path:0", "passed"),
        CaseResult(progress_key="SK-1:X", case_id="happy_path:0", status="not_run", source="review",
                   not_run={"code": "missing_fixture", "detail": "no envelope"},
                   actor={"kind": "human"}),
    ]
    assert fold([], results) == []


# --- The plan 884 sequence, end to end ------------------------------------------


@pytest.mark.asyncio
async def test_router_not_run_after_human_passes_keeps_them_passed_through_approval(db, monkeypatch, api):
    plan = await _live_plan(db)
    run = await _start(db, monkeypatch)  # run created; its legs have not reported
    for cid in HUMAN_PASSED:
        r = await api.post(f"/plans/{plan.id}/results", json={"case_id": cid, "status": "passed"})
        assert r.json()["changed"] is True

    # Plan 884's stored rows: the router's next round wrote Not Run for every
    # case, the passed ones included. The router now skips passed cases
    # (test_uat_skip_passed.py), but rows like these exist, so the fold must
    # still put the pass first.
    run = await uat_run_repository.get(db, run.id)
    for cid in ("happy_path:0", "happy_path:1", "edge_cases:0", "regression_checklist:0"):
        await uat_runs._record(db, run, case_id=cid, status="not_run",
                               not_run={"code": "no_runner_profile", "detail": "no runner profile covers it"},
                               actor={"kind": "agent", "name": "router"}, source="router")
    run = await uat_runs.route_round(db, run, profiles={})
    assert run.status == "awaiting_review"
    assert run.counts["passed"] == 0 and run.counts["skipped"] == len(HUMAN_PASSED)
    assert run.counts["not_run"] == 2
    router_rows = await db["case_results"].count_documents(
        {"run_id": run.id, "source": "router", "case_id": {"$in": HUMAN_PASSED}})
    assert router_rows == len(HUMAN_PASSED), "the repro needs the router's Not Run on the passed cases"

    shown = await _results(api, plan.id)
    for cid in HUMAN_PASSED:
        assert shown[cid]["status"] == "passed" and shown[cid]["counts"] is True
        assert shown[cid]["actor"]["kind"] == "human"
        assert shown[cid]["pending"]["status"] == "not_run"
        assert shown[cid]["pending"]["not_run"]["code"] == "no_runner_profile"
        assert shown[cid]["pending"]["run_id"] == run.id
    # A case nobody passed still shows the router's reason, ticking nothing.
    assert shown["happy_path:1"]["status"] == "not_run" and shown["happy_path:1"]["counts"] is False
    await _assert_agree(db, api, plan.id, run.progress_key)

    # Passing again is a true no-op now: the shown result already is the pass.
    before = await db["case_results"].count_documents({})
    r = await api.post(f"/plans/{plan.id}/results", json={"case_id": "edge_cases:0", "status": "passed"})
    assert r.json()["changed"] is False
    assert await db["case_results"].count_documents({}) == before

    # Approving the run marks its Not Run rows approved; they still replace nothing.
    run = await uat_review.approve(db, await uat_run_repository.get(db, run.id), next_step=None,
                                   notes=None, jira=TrackerJira(), transition=_transition([]))
    assert run.status == "approved"
    assert await db["case_results"].count_documents(
        {"run_id": run.id, "status": "not_run", "review_approved": True,
         "case_id": {"$in": HUMAN_PASSED}}) == len(HUMAN_PASSED)
    assert set(HUMAN_PASSED) <= await _checked(db, run.progress_key)
    shown = await _results(api, plan.id)
    assert all(shown[c]["status"] == "passed" for c in HUMAN_PASSED)
    await _assert_agree(db, api, plan.id, run.progress_key)


@pytest.mark.asyncio
async def test_a_runner_that_died_does_not_turn_human_passes_into_not_run(db, monkeypatch, api):
    """The same defect through finalize: run_aborted rows for owed cases.

    Finalize now skips a case a person passed while the runner worked, so no
    run_aborted row is written for it at all; the other owed cases still get one.
    """
    plan = await _live_plan(db)
    run = await _start(db, monkeypatch)
    await api.post(f"/plans/{plan.id}/results", json={"case_id": "happy_path:0", "status": "passed"})
    run = await uat_runs.finalize_leg(db, run, "mobile", {"exit_code": 1, "detail": "sim crashed"})
    assert await db["case_results"].find_one({"case_id": "happy_path:0", "source": "finalize"}) is None
    row = await db["case_results"].find_one({"case_id": "edge_cases:0", "source": "finalize"})
    assert row["status"] == "not_run" and row["not_run"]["code"] == "run_aborted"
    assert run.routing["happy_path:0"]["skipped"]["code"] == "already_passed"

    shown = await _results(api, plan.id)
    assert shown["happy_path:0"]["status"] == "passed"
    assert "pending" not in shown["happy_path:0"]
    await _assert_agree(db, api, plan.id, run.progress_key)


# --- A repeated pass records whenever the effective result is not a pass ---------


@pytest.mark.asyncio
async def test_a_repeated_pass_over_an_approved_agent_fail_records_a_fresh_pass(db, monkeypatch, api):
    """The approved fail is a verdict that unticked the case; the person's
    second pass must be written, not swallowed as 'already passed'."""
    plan = await _live_plan(db)
    run = await _start(db, monkeypatch)
    await api.post(f"/plans/{plan.id}/results", json={"case_id": "happy_path:0", "status": "passed"})
    await uat_runs.record_result(db, run, leg="mobile", payload={"attempt_id": run.legs["mobile"]["attempt_id"],
        "case_id": "happy_path:0", "status": "failed",
        "evidence": [{"kind": "screenshot", "ref": "/e/f.png", "text": "no toast"}]})
    await db["case_results"].update_many({"run_id": run.id}, {"$set": {"review_approved": True}})
    shown = await _results(api, plan.id)
    assert shown["happy_path:0"]["status"] == "failed" and shown["happy_path:0"]["counts"] is True
    await _assert_agree(db, api, plan.id, run.progress_key)

    r = await api.post(f"/plans/{plan.id}/results", json={"case_id": "happy_path:0", "status": "passed"})
    assert r.json()["changed"] is True
    assert "happy_path:0" in r.json()["checked_ids"]
    shown = await _results(api, plan.id)
    assert shown["happy_path:0"]["status"] == "passed" and shown["happy_path:0"]["actor"]["kind"] == "human"
    await _assert_agree(db, api, plan.id, run.progress_key)


@pytest.mark.asyncio
async def test_an_unapproved_agent_pass_shows_as_pending_beside_a_human_clear(db, monkeypatch, api):
    plan = await _live_plan(db)
    run = await _start(db, monkeypatch)
    await api.post(f"/plans/{plan.id}/results", json={"case_id": "happy_path:0", "status": "passed"})
    await api.post(f"/plans/{plan.id}/results", json={"case_id": "happy_path:0", "status": "cleared"})
    await uat_runs.record_result(db, run, leg="mobile", payload={"attempt_id": run.legs["mobile"]["attempt_id"],
        "case_id": "happy_path:0", "status": "passed",
        "evidence": [{"kind": "screenshot", "ref": "/e/p.png", "text": "saved"}]})
    shown = await _results(api, plan.id)
    assert shown["happy_path:0"]["status"] == "cleared"
    assert shown["happy_path:0"]["pending"]["status"] == "passed"
    await _assert_agree(db, api, plan.id, run.progress_key)
