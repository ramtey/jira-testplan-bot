"""The UAT router skips cases that already have a counting pass.

Why this file exists
--------------------
SK-3320, plan 884, 2026-12-08. A tester had passed 15 of the plan's 22 cases
in the checklist. UAT run 202 still routed all 22, and reported 0 passed and
22 Not Run: the passes were invisible in the run, the runner was handed work a
person had already done, and the review would have posted "22 not run".

Ram's decision: "Skip passed cases". When the router plans a round, a case
whose effective result (``case_states``, the one precedence rule) is a pass a
person made, or an agent pass a person approved, is not routed. It shows in
the run as "already passed by <who> at <when>", gets no leg and no Not Run,
is not counted as Not Run, and is listed as such in the review and in the
Approve & post comment.

Edge cases, decided here:

* A legacy mark (``legacy_unknown``) is NOT a reason to skip: it cannot tell a
  person from a script, so the case is routed.
* An approved agent pass IS: it counts on the checklist, so it is skipped and
  named as the runner's, with its run.
* A person's fail, clear or Not Run is not a pass: routed.
* A pass recorded on another plan under the same key is trusted only when the
  run plan's ``progress_remap`` maps the id to itself, confidently, from that
  plan: a same-key regeneration can make an id name another case.
* A case a person passes while the run is in flight is not routed again in a
  later round, and finalize does not fill it as unfinished.
* Every case already passed: the run ends ``nothing_to_run`` with no runner,
  no review and no comment, and the next sweep does not queue it again.
"""

from __future__ import annotations

import json

import pytest

from src.app.config import settings
from src.app.db import crud
from src.app.db.models.case_result import CaseResult
from src.app.db.models.test_plan_progress import TestPlanProgress as ProgressRow
from src.app.repositories import uat_run_repository
from src.app.services import uat_review, uat_runs
from src.app.services.uat_runs import RunRefused, skip_for
from src.app.repositories.test_plan_progress_repository import CaseState
from tests.test_uat_runs import (  # noqa: F401
    API, BODY, MOBILE, PROFILES, _build, _live_plan, _pass, _start, api, db,
)

# --- Plan 884's shape: 22 cases, 15 passed by a person, 7 left ----------------

BODY_884 = {
    "happy_path": [{"title": f"Happy {i}", "surface": "mobile", "steps": ["Open OrderScreen.swift flow"]}
                   for i in range(8)],
    "edge_cases": [{"title": f"Edge {i}", "surface": "mobile", "steps": ["Tap Save"]} for i in range(8)],
    "integration_tests": [],
    "regression_checklist": [f"Regression {i} (App/OrderScreen.swift)" for i in range(6)],
}
IDS_884 = ([f"happy_path:{i}" for i in range(8)] + [f"edge_cases:{i}" for i in range(8)]
           + [f"regression_checklist:{i}" for i in range(6)])
PASSED_884 = IDS_884[:15]
LEFT_884 = IDS_884[15:]
MOBILE_ONLY = {"mobile": PROFILES["mobile"]}


@pytest.fixture
def named_tester(monkeypatch):
    monkeypatch.setattr(settings, "qa_actor_email", "sam@example.com")


async def _human_pass(api, plan_id, case_id, status="passed"):
    r = await api.post(f"/plans/{plan_id}/results", json={"case_id": case_id, "status": status})
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_plan_884_routes_the_seven_unpassed_cases_and_skips_the_fifteen(db, monkeypatch, api, named_tester):
    plan = await _live_plan(db, body=BODY_884)
    for cid in PASSED_884:
        await _human_pass(api, plan.id, cid)

    run = await _start(db, monkeypatch, profiles=MOBILE_ONLY)

    assert run.status == "running"
    assert sorted(run.legs["mobile"]["case_ids"]) == sorted(LEFT_884)
    for cid in PASSED_884:
        route = run.routing[cid]
        assert route["leg"] is None and route["not_run"] is None
        assert route["skipped"]["code"] == "already_passed"
        assert route["skipped"]["actor_kind"] == "human"
        assert route["skipped"]["detail"].startswith("already passed by sam@example.com at ")
        assert route["skipped"]["detail"].endswith(" UTC")
    # No router Not Run for any of them: nothing in this run says "not run".
    assert await db["case_results"].count_documents({"run_id": run.id}) == 0

    # The runner is handed exactly the seven.
    leg = (await api.get(f"/uat-runs/{run.id}?leg=mobile")).json()
    assert sorted(leg["missing"]) == sorted(LEFT_884)
    assert sorted(c["id"] for c in leg["cases"]) == sorted(LEFT_884)

    for cid in LEFT_884:
        r = await api.post(f"/uat-runs/{run.id}/legs/mobile/results", json=_pass(cid, attempt_id=run.legs["mobile"]["attempt_id"]))
        assert r.status_code == 200, r.text
    view = (await api.post(f"/uat-runs/{run.id}/legs/mobile/finalize", json={"attempt_id": run.legs["mobile"]["attempt_id"], "exit_code": 0})).json()
    assert view["status"] == "awaiting_review"
    assert view["counts"] == {"passed": 7, "failed": 0, "not_run": 0, "skipped": 15}

    review = await uat_review.review_view(db, await uat_run_repository.get(db, run.id))
    assert review["derived_next_step"] == "pass-to-uat"
    by_id = {c["id"]: c for c in review["cases"]}
    for cid in PASSED_884:
        assert by_id[cid]["result"] is None
        assert by_id[cid]["skipped"]["by"] == "sam@example.com"
    text = await uat_review.render_results_text(review)
    assert "**Result: 7 passed · 0 failed · 0 not run · 15 already passed (not rerun)**" in text
    assert "### Already passed, not rerun (15)" in text
    assert "- Happy 0 — passed by sam@example.com at " in text
    assert "### Not run" not in text


@pytest.mark.asyncio
async def test_plan_884_with_no_runner_reports_seven_not_run_not_twenty_two(db, monkeypatch, api):
    """Run 202 itself: nothing could run. The 15 passes are no longer Not Run."""
    plan = await _live_plan(db, body=BODY_884)
    for cid in PASSED_884:
        await _human_pass(api, plan.id, cid)
    run = await _start(db, monkeypatch, profiles={})
    assert run.status == "awaiting_review"
    assert run.counts == {"passed": 0, "failed": 0, "not_run": 7, "skipped": 15}
    rows = await uat_run_repository.results_for_run(db, run.id)
    assert sorted(r.case_id for r in rows) == sorted(LEFT_884)
    review = await uat_review.review_view(db, run)
    assert review["derived_next_step"] is None, "seven cases still need someone"
    assert all(c["skipped"]["by"] == "a person" for c in review["cases"] if c["id"] in PASSED_884)


# --- Which passes count for skipping ---------------------------------------------


def _row(status="passed", kind="human", approved=False, plan_id=1, case_id="happy_path:0"):
    return CaseResult(progress_key="SK-1:X", plan_id=plan_id, case_id=case_id, status=status,
                      source="ui", actor={"kind": kind, "name": "Sam"}, review_approved=approved, run_id=9)


def test_only_a_counting_pass_skips():
    assert skip_for(CaseState(effective=_row()), run_plan_id=1)["by"] == "Sam"
    assert skip_for(CaseState(effective=_row(kind="agent", approved=True)), run_plan_id=1)["by"] == \
        "the runner (run 9, approved)"
    # A legacy mark: unknown actor, never guessed to be a person. Routed.
    assert skip_for(CaseState(effective="legacy"), run_plan_id=1) is None
    assert skip_for(CaseState(effective=_row(kind="legacy_unknown")), run_plan_id=1) is None
    for status in ("failed", "cleared", "not_run"):
        assert skip_for(CaseState(effective=_row(status=status)), run_plan_id=1) is None
    assert skip_for(CaseState(), run_plan_id=1) is None


def test_a_swarm_pass_is_named_as_swarms_not_the_runners():
    """SK-2435 run 197: Swarm's seven pilot passes are agent rows (name
    "swarm", source "swarm-pilot"); the comment said "the runner"."""
    swarm = CaseResult(progress_key="SK-1:X", plan_id=1, case_id="happy_path:0", status="passed",
                       source="swarm-pilot", actor={"kind": "agent", "name": "swarm"},
                       review_approved=True, run_id=None)
    assert skip_for(CaseState(effective=swarm), run_plan_id=1)["by"] == "Swarm (approved)"
    by_source = swarm.model_copy(update={"actor": {"kind": "agent", "name": None}, "run_id": 197})
    assert skip_for(CaseState(effective=by_source), run_plan_id=1)["by"] == "Swarm (run 197, approved)"
    runner = swarm.model_copy(update={"actor": {"kind": "agent", "name": "qa-runner"}, "source": "runner"})
    assert skip_for(CaseState(effective=runner), run_plan_id=1)["by"] == "the runner (approved)"


@pytest.mark.asyncio
async def test_a_legacy_mark_is_routed_not_skipped(db, monkeypatch, api):
    plan = await _live_plan(db)
    from src.app.services import progress_key as pk
    key = pk.build_progress_key(["SK-1"], json.dumps(BODY)).upper()
    await crud.insert(db, ProgressRow(progress_key=key, checked_ids=json.dumps(["happy_path:0"])))
    run = await _start(db, monkeypatch)
    assert "happy_path:0" in run.legs["mobile"]["case_ids"]
    assert not run.routing["happy_path:0"].get("skipped")


@pytest.mark.asyncio
async def test_an_approved_agent_pass_is_skipped_and_named_as_the_runners(db, monkeypatch, api):
    plan = await _live_plan(db)
    from src.app.services import progress_key as pk
    key = pk.build_progress_key(["SK-1"], json.dumps(BODY)).upper()
    await crud.insert(db, CaseResult(
        progress_key=key, plan_id=plan.id, case_id="edge_cases:0", status="passed", source="runner",
        actor={"kind": "agent", "name": "qa-runner"}, review_approved=True, run_id=41,
        evidence=[{"kind": "assertion", "text": "ok"}]))
    # An unapproved agent pass is a proposal: still routed.
    await crud.insert(db, CaseResult(
        progress_key=key, plan_id=plan.id, case_id="happy_path:0", status="passed", source="runner",
        actor={"kind": "agent", "name": "qa-runner"}, review_approved=False, run_id=41))
    run = await _start(db, monkeypatch)
    assert run.routing["edge_cases:0"]["skipped"]["by"] == "the runner (run 41, approved)"
    assert run.legs["mobile"]["case_ids"] == ["happy_path:0", "regression_checklist:0"]


@pytest.mark.asyncio
async def test_a_person_fail_clear_or_not_run_is_still_routed(db, monkeypatch, api):
    plan = await _live_plan(db)
    await _human_pass(api, plan.id, "happy_path:0")
    await _human_pass(api, plan.id, "happy_path:0", status="cleared")
    run = await _start(db, monkeypatch)
    assert "happy_path:0" in run.legs["mobile"]["case_ids"]
    await uat_runs.cancel(db, run, reason="test")
    await uat_runs.finalize_leg(db, run, "mobile", {"exit_code": 0})
    await uat_runs.finalize_leg(db, await uat_run_repository.get(db, run.id), "api", {"exit_code": 0})

    # A reviewer's fail on an earlier run is a person's verdict, not a pass.
    from src.app.services import progress_key as pk
    key = pk.build_progress_key(["SK-1"], json.dumps(BODY)).upper()
    for cid, status in (("edge_cases:0", "failed"), ("regression_checklist:0", "not_run")):
        await crud.insert(db, CaseResult(
            progress_key=key, plan_id=plan.id, case_id=cid, status=status, source="review",
            actor={"kind": "human", "name": "Sam"},
            not_run={"code": "missing_fixture", "detail": "no data"} if status == "not_run" else None))
    run = await _start(db, monkeypatch)
    assert run.legs["mobile"]["case_ids"] == ["happy_path:0", "edge_cases:0", "regression_checklist:0"]
    assert not any(r.get("skipped") for r in run.routing.values())


# --- A pass and a plan change ----------------------------------------------------


async def _regenerate(db, old, remap):
    """A same-key regeneration of `old`, posted, carrying `remap`."""
    old.jira_comment_id = None
    await crud.save(db, old)
    return await _live_plan(db, body={**BODY, "progress_remap": remap}, version=2)


def _remap(old_id, to="happy_path:0", confident=True, key_changed=False):
    return {"previous_plan_id": old_id, "key_changed": key_changed,
            "mapping": [{"from": "happy_path:0", "to": to, "status": "kept", "confident": confident}]}


@pytest.mark.asyncio
async def test_a_pass_on_the_previous_plan_skips_only_when_the_remap_says_same_case(db, monkeypatch, api):
    old = await _live_plan(db)
    await _human_pass(api, old.id, "happy_path:0")
    new = await _regenerate(db, old, _remap(old.id))
    run = await _start(db, monkeypatch)
    assert run.plan_id == new.id
    assert run.routing["happy_path:0"]["skipped"]["plan_id"] == old.id
    assert "happy_path:0" not in run.legs["mobile"]["case_ids"]


@pytest.mark.parametrize("remap", ["none", "id_absent", "misattached", "weak", "older_plan", "key_changed"])
@pytest.mark.asyncio
async def test_a_pass_on_another_plan_is_routed_when_not_known_to_be_the_same_case(db, monkeypatch, api, remap):
    old = await _live_plan(db)
    await _human_pass(api, old.id, "happy_path:0")
    built = {
        "none": None,                                                   # nothing says it is the same case
        "id_absent": {"previous_plan_id": old.id, "key_changed": False, "mapping": []},
        "misattached": _remap(old.id, to="edge_cases:0"),               # the id now names another case
        "weak": _remap(old.id, confident=False),                        # matched, not confidently
        "older_plan": _remap(old.id - 1),                               # a remap from a different plan
        "key_changed": _remap(old.id, key_changed=True),
    }[remap]
    new = await _regenerate(db, old, built)
    run = await _start(db, monkeypatch)
    assert run.plan_id == new.id
    assert not run.routing["happy_path:0"].get("skipped")
    assert "happy_path:0" in run.legs["mobile"]["case_ids"]


# --- Passed while the run is in flight ---------------------------------------------


@pytest.mark.asyncio
async def test_a_case_passed_while_waiting_for_a_build_is_not_routed_again(db, monkeypatch, api):
    still_waiting = [_build(MOBILE, "included"), _build(API, "not_included", "deploy pending")]
    plan = await _live_plan(db)
    run = await _start(db, monkeypatch, builds=still_waiting)
    waiting = ["happy_path:1", "regression_checklist:0"]
    assert all(run.routing[c]["not_run"]["code"] == "waiting_for_build" for c in waiting)
    for cid in ("happy_path:0", "edge_cases:0"):
        await api.post(f"/uat-runs/{run.id}/legs/mobile/results", json=_pass(cid, attempt_id=run.legs["mobile"]["attempt_id"]))
    view = (await api.post(f"/uat-runs/{run.id}/legs/mobile/finalize", json={"attempt_id": run.legs["mobile"]["attempt_id"], "exit_code": 0})).json()
    assert view["status"] == "waiting_for_build"
    rows_before = await db["case_results"].count_documents({"run_id": run.id})

    async def fake_read(key, jira=None):
        from tests.test_uat_runs import TARGETS
        return {"issue_type": "Story", "status": "In Testing", "dev_status_unavailable": False,
                "targets": TARGETS, "pr_count": 2, "builds": still_waiting}
    monkeypatch.setattr(uat_runs, "read_ticket_builds", fake_read)

    # One waiting case passed by a person: skipped; the run waits for the other only.
    await _human_pass(api, plan.id, "happy_path:1")
    run = await uat_runs.route_round(db, await uat_run_repository.get(db, run.id), profiles=PROFILES)
    assert run.status == "waiting_for_build" and run.status_reason.startswith("1 case(s) wait")
    assert run.routing["happy_path:1"]["skipped"]["code"] == "already_passed"
    assert run.routing["regression_checklist:0"]["not_run"]["code"] == "waiting_for_build"

    # Both passed, the deploy still not there: a passed case never holds the run.
    await _human_pass(api, plan.id, "regression_checklist:0")
    run = await uat_runs.route_round(db, await uat_run_repository.get(db, run.id), profiles=PROFILES)
    assert run.status == "awaiting_review"
    assert run.routing["regression_checklist:0"]["skipped"]["code"] == "already_passed"
    assert await db["case_results"].count_documents({"run_id": run.id}) == rows_before, \
        "no new router row on later rounds"
    assert run.counts == {"passed": 2, "failed": 0, "not_run": 1, "skipped": 2}
    review = await uat_review.review_view(db, run)
    case = next(c for c in review["cases"] if c["id"] == "happy_path:1")
    assert case["result"] is None and case["skipped"]["actor_kind"] == "human"


@pytest.mark.asyncio
async def test_a_case_passed_while_the_runner_works_is_not_filled_or_retried(db, monkeypatch, api):
    plan = await _live_plan(db)
    run = await _start(db, monkeypatch)
    await _human_pass(api, plan.id, "edge_cases:0")
    # The runner dies before either remaining mobile case.
    await api.post(f"/uat-runs/{run.id}/legs/mobile/results", json=_pass("happy_path:0", attempt_id=run.legs["mobile"]["attempt_id"]))
    await uat_runs.finalize_leg(db, run, "mobile", {"exit_code": 1, "detail": "sim crashed"})
    run = await uat_runs.finalize_leg(db, await uat_run_repository.get(db, run.id), "api",
                                      {"exit_code": 0})
    assert run.status == "queued", "regression_checklist:0 and happy_path:1 earn the one retry"
    assert run.routing["edge_cases:0"]["skipped"]["code"] == "already_passed"
    assert await db["case_results"].find_one({"case_id": "edge_cases:0", "run_id": run.id}) is None

    run = await uat_runs.route_round(db, run, profiles=PROFILES)
    assert run.rounds == 2
    leg = (await api.get(f"/uat-runs/{run.id}?leg=mobile")).json()
    assert leg["missing"] == ["regression_checklist:0"], "the passed case is not rerun"


@pytest.mark.asyncio
async def test_the_runner_cannot_record_a_result_on_a_skipped_case(db, monkeypatch, api):
    plan = await _live_plan(db)
    await _human_pass(api, plan.id, "edge_cases:0")
    run = await _start(db, monkeypatch)
    r = await api.post(f"/uat-runs/{run.id}/legs/mobile/results", json=_pass("edge_cases:0", attempt_id=run.legs["mobile"]["attempt_id"]))
    assert r.status_code == 422 and r.json()["detail"]["error"] == "case_skipped"


# --- Review: honest after the fact ------------------------------------------------


@pytest.mark.asyncio
async def test_a_skip_whose_pass_was_withdrawn_reads_as_not_run(db, monkeypatch, api):
    plan = await _live_plan(db)
    await _human_pass(api, plan.id, "happy_path:1")
    run = await _start(db, monkeypatch, profiles={"mobile": PROFILES["mobile"]})
    assert run.routing["happy_path:1"]["skipped"]
    for cid in ("happy_path:0", "edge_cases:0", "regression_checklist:0"):
        await api.post(f"/uat-runs/{run.id}/legs/mobile/results", json=_pass(cid, attempt_id=run.legs["mobile"]["attempt_id"]))
    await api.post(f"/uat-runs/{run.id}/legs/mobile/finalize", json={"attempt_id": run.legs["mobile"]["attempt_id"], "exit_code": 0})
    await _human_pass(api, plan.id, "happy_path:1", status="cleared")

    review = await uat_review.review_view(db, await uat_run_repository.get(db, run.id))
    case = next(c for c in review["cases"] if c["id"] == "happy_path:1")
    assert case["skipped"] is None and case["skip_withdrawn"]["code"] == "already_passed"
    assert review["counts"]["skipped"] == 0 and review["counts"]["not_run"] == 2
    assert review["derived_next_step"] is None
    text = await uat_review.render_results_text(review)
    assert "pass was withdrawn afterwards: Order endpoint returns 201" in text


@pytest.mark.asyncio
async def test_a_reviewer_override_on_a_skipped_case_shows_as_their_result(db, monkeypatch, api):
    plan = await _live_plan(db)
    await _human_pass(api, plan.id, "edge_cases:0")
    run = await _start(db, monkeypatch, profiles={})
    assert run.status == "awaiting_review"
    await uat_review.record_override(db, run, case_id="edge_cases:0", status="failed", note="toast missing")
    review = await uat_review.review_view(db, await uat_run_repository.get(db, run.id))
    case = next(c for c in review["cases"] if c["id"] == "edge_cases:0")
    assert case["skipped"] is None and case["result"]["status"] == "failed"
    assert review["counts"]["failed"] == 1 and review["counts"]["skipped"] == 0
    assert review["derived_next_step"] == "fail-to-in-progress"


# --- Nothing left to run ------------------------------------------------------------


@pytest.mark.asyncio
async def test_every_case_already_passed_ends_the_run_with_nothing_to_do(db, monkeypatch, api):
    plan = await _live_plan(db)
    for cid in ("happy_path:0", "happy_path:1", "edge_cases:0", "edge_cases:1", "regression_checklist:0"):
        await _human_pass(api, plan.id, cid)
    run = await _start(db, monkeypatch)

    assert run.status == "nothing_to_run"
    assert run.status_reason == "all 5 case(s) already passed; nothing for the runner"
    assert run.legs == {}
    assert run.counts == {"passed": 0, "failed": 0, "not_run": 0, "skipped": 5}
    assert run.active_ticket is None and run.finished_at is not None
    assert await db["case_results"].count_documents({"run_id": run.id}) == 0
    # Nothing to review or post: approve is refused, and no sweep re-queues it.
    with pytest.raises(RunRefused) as e:
        await uat_review.approve(db, run, next_step=None, notes=None)
    assert e.value.code == "not_awaiting_review"
    assert await uat_runs.queue_run(db, ticket_key="SK-1") is None


@pytest.mark.asyncio
async def test_a_queued_run_whose_cases_were_all_passed_meanwhile_closes_through_the_dispatcher(db, monkeypatch, api):
    from src.app.services import uat_dispatch
    from tests.test_uat_runs import FakeJira, TARGETS

    plan = await _live_plan(db)
    run = await uat_runs.queue_run(db, ticket_key="SK-1", ticket_status="In Testing")
    for cid in ("happy_path:0", "happy_path:1", "edge_cases:0", "edge_cases:1", "regression_checklist:0"):
        await _human_pass(api, plan.id, cid)

    async def fake_read(key, jira=None):
        return {"issue_type": "Story", "status": "In Testing", "dev_status_unavailable": False,
                "targets": TARGETS, "pr_count": 2,
                "builds": [_build(MOBILE, "included"), _build(API, "unverified")]}
    monkeypatch.setattr(uat_runs, "read_ticket_builds", fake_read)
    monkeypatch.setattr(uat_dispatch.watch_schedule, "minutes_left", lambda now=None: None)
    out = await uat_dispatch.claim(db, holder={"host": "test", "pid": 1}, jira=FakeJira(), profiles=PROFILES)
    assert out["claimed"] is None
    assert [e["event"] for e in out["events"]] == ["nothing_to_run"]
    run = await uat_run_repository.get(db, run.id)
    assert run.status == "nothing_to_run" and run.lease is None
