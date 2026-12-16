"""One QA pipeline (n34): the automatic run is the record; a hand worker fills its gaps.

Why this file exists
--------------------
The p3 re-measure (2026-12-14) found a hand-started qa-runner beside the
dispatcher's run on 12 of 15 tickets. Its passes went straight onto the
checklist, the ticket was passed from them, and the run's review was never
opened: 0 of 15 runs reviewed, so none counted toward p3.

These tests hold the merged pipeline:

* the gap lists only what the run left uncovered, and says which cases a
  worker cannot clear (wrong build, unmerged PR, CI-only);
* a gap worker's results land on the same run, under the same evidence rules,
  and never on a case the run covered;
* they are proposals until the run is reviewed, like any agent result;
* a ticket sign-off closes the run awaiting review as reviewed by the app's
  person, posts nothing, and the bot refuses to post that run afterwards.
"""

from __future__ import annotations

import pytest

from src.app.config import settings
from src.app.repositories import uat_run_repository
from src.app.services import uat_gap, uat_review, uat_runs
from src.app.services.uat_runs import RunRefused
from tests.test_uat_review import TrackerJira, _checked, _finished_run, _transition
from tests.test_uat_runs import _live_plan, _pass, _start, api, db  # noqa: F401


@pytest.fixture
def named_tester(monkeypatch):
    monkeypatch.setattr(settings, "qa_actor_email", "ram@example.com")


async def _run_with_ci_case(db, monkeypatch):
    """A reviewable run: happy_path:0 passed by its leg, happy_path:1 deferred to CI."""
    await _live_plan(db)
    run = await _start(db, monkeypatch)
    await uat_runs.record_result(db, run, leg="mobile", payload=_pass("happy_path:0"))
    await uat_runs.record_result(db, run, leg="api", payload={
        "case_id": "happy_path:1", "status": "not_run",
        "not_run": {"code": "deferred_to_ci", "detail": "contract test in CI"}})
    from tests.test_uat_review import _finish_rounds
    return await _finish_rounds(db, run)


@pytest.mark.asyncio
async def test_gap_lists_only_uncovered_cases_and_which_a_worker_can_test(db, monkeypatch):
    run = await _run_with_ci_case(db, monkeypatch)
    assert run.status == "awaiting_review"

    out = await uat_gap.gap(db, run)

    ids = {g["id"]: g for g in out["gap"]}
    assert "happy_path:0" not in ids  # the leg passed it
    assert out["open"] is True and out["covered"] == 1 and out["total_cases"] == 5
    assert ids["happy_path:1"]["code"] == "deferred_to_ci"
    assert ids["happy_path:1"]["worker_can_try"] is False and "CI" in ids["happy_path:1"]["why_not"]
    # Unfinished by the leg, and routed manual-only: a worker with more access can try both.
    assert ids["edge_cases:0"]["code"] == "run_aborted" and ids["edge_cases:0"]["worker_can_try"]
    assert ids["edge_cases:1"]["code"] == "not_automatable" and ids["edge_cases:1"]["worker_can_try"]
    assert ids["edge_cases:0"]["case"]["title"] == "Rejects an empty basket"  # steps for the worker
    assert out["blocked_case_ids"] == ["happy_path:1"]
    assert set(out["worker_case_ids"]) == {"edge_cases:0", "edge_cases:1", "regression_checklist:0"}


@pytest.mark.asyncio
async def test_a_pass_from_elsewhere_is_not_a_gap(db, monkeypatch, api, named_tester):
    run = await _run_with_ci_case(db, monkeypatch)
    async with api as c:
        r = await c.post(f"/plans/{run.plan_id}/results", json={"case_id": "edge_cases:0", "status": "passed"})
        assert r.status_code == 200, r.text
    out = await uat_gap.gap(db, run)
    assert "edge_cases:0" not in {g["id"] for g in out["gap"]}


@pytest.mark.asyncio
async def test_gap_results_land_on_the_same_run_and_count_once_reviewed(db, monkeypatch):
    run = await _run_with_ci_case(db, monkeypatch)

    got = await uat_gap.record_gap_result(db, run, payload=_pass("edge_cases:0", client_id="g-1"),
                                          worker="W → QA · SK-1")
    assert got["recorded"] and got["counts"]["passed"] == 2

    rows = [r for r in await uat_run_repository.results_for_run(db, run.id) if r.case_id == "edge_cases:0"]
    assert rows[-1].leg == "gap" and rows[-1].source == "gap_runner"
    assert rows[-1].actor == {"kind": "agent", "name": "W → QA · SK-1", "leg": "gap", "run_id": run.id}
    assert (await uat_run_repository.get(db, run.id)).counts["passed"] == 2
    assert "edge_cases:0" not in {g["id"] for g in (await uat_gap.gap(db, run))["gap"]}
    # Replaying the same result writes nothing new.
    again = await uat_gap.record_gap_result(db, run, payload=_pass("edge_cases:0", client_id="g-1"))
    assert again == {"recorded": False, "duplicate": True, "result_id": got["result_id"]}
    # A proposal until the run is reviewed, like any agent result.
    assert "edge_cases:0" not in await _checked(db, run)

    run = await uat_run_repository.get(db, run.id)
    run = await uat_review.approve(db, run, next_step=None, notes=None, jira=TrackerJira(),
                                   transition=_transition([]))
    assert run.tracker["outcome"] == "posted"
    assert {"happy_path:0", "edge_cases:0"} <= await _checked(db, run)


@pytest.mark.asyncio
@pytest.mark.parametrize("case_id,payload,code", [
    ("happy_path:0", {}, "case_covered"),
    ("happy_path:1", {}, "not_worker_fixable"),
    ("nope:9", {}, "unknown_case_id"),
    ("edge_cases:0", {"evidence": []}, "evidence_required"),
    ("edge_cases:1", {"status": "not_run", "evidence": [], "not_run": {"code": "made_up", "detail": "x"}},
     "reason_required"),
])
async def test_gap_results_are_refused_off_the_gap_or_without_evidence(db, monkeypatch, case_id, payload, code):
    run = await _run_with_ci_case(db, monkeypatch)
    with pytest.raises(RunRefused) as e:
        await uat_gap.record_gap_result(db, run, payload={**_pass(case_id), **payload})
    assert e.value.code == code
    rows = await uat_run_repository.results_for_run(db, run.id)
    assert not any(r.source == "gap_runner" for r in rows)


@pytest.mark.asyncio
async def test_gap_is_closed_while_the_run_runs_and_after_review(db, monkeypatch):
    await _live_plan(db)
    running = await _start(db, monkeypatch)
    assert running.status == "running"
    with pytest.raises(RunRefused) as e:
        await uat_gap.record_gap_result(db, running, payload=_pass("edge_cases:0"))
    assert e.value.code == "not_awaiting_review"
    assert (await uat_gap.gap(db, running))["open"] is False


@pytest.mark.asyncio
async def test_signoff_closes_the_run_as_reviewed_and_never_posts(db, monkeypatch, named_tester):
    run = await _finished_run(db, monkeypatch)
    assert run.status == "awaiting_review"

    preview = await uat_gap.close_for_signoff(db, ticket_key="sk-1", outcome="pass", dry_run=True)
    assert [r["run_id"] for r in preview["closed"]] == [run.id]
    untouched = await uat_run_repository.get(db, run.id)
    assert untouched.status == "awaiting_review" and untouched.review is None

    out = await uat_gap.close_for_signoff(db, ticket_key="SK-1", outcome="pass", notes="passed from pass-ticket")
    assert out["reviewer"]["email"] == "ram@example.com" and out["closed"][0]["counts"]["passed"] == 1

    run = await uat_run_repository.get(db, run.id)
    assert run.status == "approved"
    assert run.review["decision"] == "approved" and run.review["actor"]["email"] == "ram@example.com"
    assert run.review["signoff"]["source"] == "pass-ticket" and run.review["signoff"]["outcome"] == "pass"
    assert run.tracker == {"outcome": "signed_off", "posted_by": "pass-ticket",
                           "posted_at": run.tracker["posted_at"]}
    assert "happy_path:0" in await _checked(db, run)  # the reviewed agent pass now counts

    jira = TrackerJira()
    for call in (uat_review.approve(db, run, next_step=None, notes=None, jira=jira),
                 uat_review.repost(db, run, jira=jira)):
        with pytest.raises(RunRefused) as e:
            await call
        assert e.value.code == "signed_off"
    assert jira.comments == [] and jira.uploads == []
    # A second sign-off finds nothing open.
    assert (await uat_gap.close_for_signoff(db, ticket_key="SK-1", outcome="pass"))["closed"] == []


@pytest.mark.asyncio
async def test_signoff_leaves_an_active_run_alone_and_refuses_a_bad_outcome(db, monkeypatch):
    await _live_plan(db)
    running = await _start(db, monkeypatch)
    out = await uat_gap.close_for_signoff(db, ticket_key="SK-1", outcome="fail")
    assert out["closed"] == [] and out["left_active"] == [{"run_id": running.id, "status": "running"}]
    assert (await uat_run_repository.get(db, running.id)).status == "running"
    with pytest.raises(RunRefused) as e:
        await uat_gap.close_for_signoff(db, ticket_key="SK-1", outcome="maybe")
    assert e.value.code == "bad_outcome"


@pytest.mark.asyncio
async def test_routes_gap_gap_result_and_signoff(db, monkeypatch, api, named_tester):
    run = await _run_with_ci_case(db, monkeypatch)
    async with api as c:
        r = await c.get("/tickets/SK-404/uat-gap")
        assert r.status_code == 404 and r.json()["detail"]["error"] == "no_run"
        r = await c.get("/tickets/sk-1/uat-gap")
        assert r.status_code == 200 and r.json()["run_id"] == run.id
        assert (await c.get(f"/uat-runs/{run.id}/gap")).json()["blocked_case_ids"] == ["happy_path:1"]

        r = await c.post(f"/uat-runs/{run.id}/gap/results", json={**_pass("happy_path:0"), "worker": "w"})
        assert r.status_code == 409 and r.json()["detail"]["error"] == "case_covered"
        r = await c.post(f"/uat-runs/{run.id}/gap/results", json={**_pass("edge_cases:1"), "worker": "w"})
        assert r.status_code == 200 and r.json()["recorded"] is True

        r = await c.post("/tickets/SK-1/uat-runs/signoff", json={"outcome": "pass", "dry_run": True})
        assert r.status_code == 200 and r.json()["closed"][0]["run_id"] == run.id
        assert (await uat_run_repository.get(db, run.id)).status == "awaiting_review"
        r = await c.post("/tickets/SK-1/uat-runs/signoff", json={"outcome": "fail"})
        assert r.status_code == 200 and r.json()["closed"][0]["counts"]["passed"] == 2
        r = await c.post("/tickets/SK-1/uat-runs/signoff", json={"outcome": "nope"})
        assert r.status_code == 422
    closed = await uat_run_repository.get(db, run.id)
    assert closed.status == "approved" and closed.review["signoff"]["outcome"] == "fail"
