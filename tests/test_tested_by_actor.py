"""n11: every saved case mark names who produced it, so the team-channel
message's ``Tested by:`` line can say local runner, Swarm or hand-tested.

SK-3426 and SK-3298 printed ``Tested by: not recorded`` over real passes:
qa-runner's ``mark-passed.sh`` saved them through the whole-set PUT, which
recorded ``legacy_unknown``. The PUT now takes ``actor`` and the script sends
``local_runner``; Swarm's results come in through the handoff's
results-received action. Old marks stay ``not recorded``: nothing is guessed.
"""

from __future__ import annotations

import json

import pytest

from src.app.config import settings
from src.app.db.base import utcnow
from src.app.db.models.case_result import CaseResult
from src.app.services import progress_key as pk
from src.app.services import qa_router, results_slack
from tests.test_uat_runs import BODY, _live_plan, api, db  # noqa: F401

KEY = pk.build_progress_key(["SK-1"], json.dumps(BODY)).upper()


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(settings, "jira_url", "https://example.atlassian.net")
    monkeypatch.setattr(settings, "results_slack_mode", "draft")
    monkeypatch.setattr(settings, "results_slack_channel", "C0TEST1234")


async def _rows(db):
    return [d async for d in db[CaseResult.__collection__].find({})]


async def _signoff(db):
    entry = await results_slack.on_pass_ticket(db, "SK-1", "uat", comment_id="77", video_attached=False,
                                               deploy_note=None, attestation=None)
    return entry["facts"], results_slack.render(entry["facts"]).splitlines()


@pytest.mark.asyncio
async def test_a_runner_save_reads_tested_by_local_runner(db, api):
    """The body mark-passed.sh sends, through to the rendered message."""
    await _live_plan(db)
    r = await api.put(f"/test-plan-progress/{KEY}",
                      json={"checked_ids": ["happy_path:0", "edge_cases:0"], "actor": "local_runner"})
    assert r.status_code == 200
    # The runner's direct marks still tick the boxes at once, as they did before.
    assert sorted(r.json()["checked_ids"]) == ["edge_cases:0", "happy_path:0"]
    rows = await _rows(db)
    assert {(x["actor"]["kind"], x["actor"]["name"], x["source"]) for x in rows} == {
        ("agent", "local runner", "runner_mark")}
    facts, lines = await _signoff(db)
    assert facts["tested_by"] == ["local runner"]
    assert lines[1].startswith("Results: 2 passed · 0 failed")
    assert lines[2] == "Tested by: local runner"


@pytest.mark.asyncio
async def test_a_save_naming_no_actor_stays_not_recorded(db, api):
    """An old caller is never guessed to be anyone."""
    await _live_plan(db)
    await api.put(f"/test-plan-progress/{KEY}", json={"checked_ids": ["happy_path:0"]})
    rows = await _rows(db)
    assert [(x["actor"]["kind"], x["source"]) for x in rows] == [("legacy_unknown", "put")]
    facts, lines = await _signoff(db)
    assert lines[2] == "Tested by: not recorded"


@pytest.mark.asyncio
async def test_a_human_save_reads_hand_tested(db, api):
    await _live_plan(db)
    await api.put(f"/test-plan-progress/{KEY}", json={"checked_ids": ["happy_path:0"], "actor": "human"})
    _facts, lines = await _signoff(db)
    assert lines[2] == "Tested by: hand-tested"


@pytest.mark.asyncio
async def test_an_unknown_actor_is_refused(db, api):
    await _live_plan(db)
    r = await api.put(f"/test-plan-progress/{KEY}", json={"checked_ids": ["happy_path:0"], "actor": "robot"})
    assert r.status_code == 422
    assert await _rows(db) == []


@pytest.mark.asyncio
async def test_runner_and_person_marks_on_one_ticket_read_both(db, api):
    plan = await _live_plan(db)
    await api.put(f"/test-plan-progress/{KEY}", json={"checked_ids": ["happy_path:0"], "actor": "local_runner"})
    r = await api.post(f"/plans/{plan.id}/results", json={"case_id": "edge_cases:0", "status": "passed"})
    assert r.status_code == 200
    _facts, lines = await _signoff(db)
    assert lines[2] == "Tested by: local runner + hand-tested"


async def _sent_route(db, plan, cases=("happy_path:0", "edge_cases:0"), state="sent"):
    await db[qa_router.COLLECTION].insert_one({
        "ticket_key": "SK-1", "plan_id": plan.id, "plan_version": 1, "route": "swarm",
        "progress_key": KEY, "cases": {"swarm": list(cases), "local": [], "excluded": {}},
        "created_at": utcnow(), "handoff": {"state": state, "history": []}})


@pytest.mark.asyncio
async def test_swarm_results_entered_on_the_handoff_read_tested_by_swarm(db, api):
    plan = await _live_plan(db)
    await _sent_route(db, plan)
    url = "/tickets/SK-1/test-route/handoff/results-received"
    body = {"results": [{"case_id": "happy_path:0", "status": "passed", "note": "order saved"},
                        {"case_id": "edge_cases:0", "status": "failed", "note": "no error shown"}]}
    # Recording needs a person's confirmation; nothing is written without it.
    assert (await api.post(url, json=body)).status_code == 422
    assert await _rows(db) == []
    r = await api.post(url, json={**body, "confirm": True})
    assert r.status_code == 200, r.text
    assert r.json()["handoff"]["state"] == "results_received"
    rows = await _rows(db)
    assert {(x["case_id"], x["status"], x["actor"]["name"], x["source"]) for x in rows} == {
        ("happy_path:0", "passed", "swarm", "swarm_import"),
        ("edge_cases:0", "failed", "swarm", "swarm_import")}
    facts, lines = await _signoff(db)
    assert facts["counts"]["passed"] == 1 and facts["counts"]["failed"] == 1
    assert lines[2] == "Tested by: Swarm"


@pytest.mark.asyncio
async def test_swarm_results_for_a_case_not_handed_off_write_nothing(db, api):
    plan = await _live_plan(db)
    await _sent_route(db, plan, cases=("happy_path:0",))
    r = await api.post("/tickets/SK-1/test-route/handoff/results-received", json={
        "confirm": True, "results": [{"case_id": "happy_path:0", "status": "passed"},
                                     {"case_id": "edge_cases:0", "status": "passed"}]})
    assert r.status_code == 422
    assert await _rows(db) == []


@pytest.mark.asyncio
async def test_a_uat_runs_agent_pass_still_waits_for_review(db):
    """Only direct marks tick at once; a UAT run's results (source runner)
    still need a person's approval of the run."""
    from src.app.repositories import case_result_repository, test_plan_progress_repository

    await case_result_repository.record(db, progress_key=KEY, plan_id=1, case_id="happy_path:0",
                                        status="passed", actor={"kind": "agent", "name": "ios"},
                                        source="runner", run_id=5)
    await case_result_repository.record(db, progress_key=KEY, plan_id=1, case_id="happy_path:1",
                                        status="not_run", actor={"kind": "agent", "name": "local runner"},
                                        source="runner_mark", not_run={"code": "x", "detail": "y"})
    view = await test_plan_progress_repository.get_progress(db, progress_key=KEY)
    assert json.loads(view.checked_ids) == []
