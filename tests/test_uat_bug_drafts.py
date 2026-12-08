from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import httpx
import pytest

from src.app.repositories import bug_analysis_repository
from src.app.services import uat_bug_drafts, uat_runs
from tests.test_uat_review import TrackerJira, _finish_rounds
from tests.test_uat_runs import BODY, _live_plan, _start, api, db  # noqa: F401


class MockJira(TrackerJira):
    base_url = "https://jira.example.test"

    def __init__(self):
        super().__init__()
        self.candidates = []
        self.searches = []
        self.created = []
        self.search_error = False
        self.create_error = False

    async def search_open_bug_candidates(self, ticket_key, phrases):
        self.searches.append((ticket_key, phrases))
        if self.search_error:
            raise httpx.ConnectError("offline")
        return self.candidates

    async def create_uat_bug(self, ticket_key, title, description):
        self.created.append((ticket_key, title, description))
        if self.create_error:
            raise httpx.ReadTimeout("request outcome unknown")
        return "SK-42"


@pytest.fixture
def mock_jira(monkeypatch):
    jira = MockJira()
    monkeypatch.setattr(uat_bug_drafts, "JiraClient", lambda: jira)
    return jira


async def _failed_run(db, monkeypatch, mock_jira):
    body = deepcopy(BODY)
    body["happy_path"][0]["expected"] = "The confirmation appears."
    await _live_plan(db, body=body)
    run = await _start(db, monkeypatch)
    evidence = Path(run.evidence_dir)
    evidence.mkdir(parents=True)
    (evidence / "failure.png").write_bytes(b"frame")
    (evidence / "failure.log").write_text("confirmation timeout")
    out = await uat_runs.record_result(db, run, leg="mobile", payload={
        "case_id": "happy_path:0",
        "status": "failed",
        "observed_environment": "Integration",
        "observed_build": "2.15.0 (1)",
        "evidence": [
            {"kind": "screenshot", "ref": "failure.png", "text": "No confirmation appeared."},
            {"kind": "log", "ref": "failure.log"},
            {"kind": "log", "ref": "../../outside.log"},
        ],
    })
    assert mock_jira.searches
    return await _finish_rounds(db, run), out["result_id"]


@pytest.mark.asyncio
async def test_failed_run_drafts_before_review_and_files_only_on_confirmation(db, monkeypatch, mock_jira, api):
    async def bug_lens(*args, **kwargs):
        return {"regression_introduced_by": "acme/mobile-app@abc123"}
    monkeypatch.setattr(bug_analysis_repository, "find_latest_for_ticket", bug_lens)
    run, result_id = await _failed_run(db, monkeypatch, mock_jira)
    assert await db[uat_bug_drafts.COLLECTION].count_documents({"_id": result_id}) == 1
    review = f"/uat-runs/{run.id}/review"
    route = f"/uat-runs/{run.id}/bug-drafts/{result_id}/file"
    draft, = (await api.get(review)).json()["bug_drafts"]
    assert draft["state"] == "draft" and draft["can_file"]
    assert draft["steps"] == ["Open OrderScreen.swift flow"]
    assert draft["expected"] == "The confirmation appears."
    assert draft["actual"] == "No confirmation appeared."
    assert draft["linked_ticket"] == "SK-1"
    assert draft["likely_cause"] == "acme/mobile-app@abc123"
    assert "Integration · Build 2.15.0 (1)" in draft["where"]
    assert (await api.get(draft["evidence"][0]["url"])).content == b"frame"
    assert (await api.get(draft["evidence"][1]["url"])).text == "confirmation timeout"
    assert draft["evidence"][2]["url"] is None
    assert (await api.post(route, json={"confirmed": False, "reviewed_candidates": []})).status_code == 422
    assert mock_jira.created == []
    assert len(mock_jira.searches) == 1
    for _ in range(2):
        filed = await api.post(route, json={"confirmed": True, "reviewed_candidates": []})
        assert filed.status_code == 200, filed.text
        assert filed.json()["bug_drafts"][0]["jira_key"] == "SK-42"
    (_key, _title, description), = mock_jira.created
    assert "**Steps to reproduce**" in description
    assert "[SK-1](https://jira.example.test/browse/SK-1)" in description


@pytest.mark.asyncio
async def test_rechecks_duplicates_and_refuses_an_existing_exact_match(db, monkeypatch, mock_jira, api):
    run, result_id = await _failed_run(db, monkeypatch, mock_jira)
    prefix = f"/uat-runs/{run.id}"
    draft, = (await api.get(f"{prefix}/review")).json()["bug_drafts"]
    mock_jira.candidates = [{"key": "SK-43", "summary": draft["title"]}]
    route = f"{prefix}/bug-drafts/{result_id}/file"
    res = await api.post(route, json={"confirmed": True, "reviewed_candidates": []})
    assert res.status_code == 409
    draft, = (await api.get(f"{prefix}/review")).json()["bug_drafts"]
    assert draft["known_duplicate"] == "SK-43"
    assert draft["can_file"] is False
    res = await api.post(route, json={"confirmed": True, "reviewed_candidates": ["SK-43"]})
    assert res.status_code == 409
    assert mock_jira.created == []


@pytest.mark.asyncio
async def test_search_failure_recovers_on_reload_and_uncertain_file_is_not_retried(db, monkeypatch, mock_jira, api):
    mock_jira.search_error = True
    run, result_id = await _failed_run(db, monkeypatch, mock_jira)
    prefix = f"/uat-runs/{run.id}"
    draft, = (await api.get(f"{prefix}/review")).json()["bug_drafts"]
    assert draft["state"] == "duplicate_check_unavailable"
    assert await db[uat_bug_drafts.COLLECTION].count_documents({}) == 0
    mock_jira.search_error = False
    draft, = (await api.get(f"{prefix}/review")).json()["bug_drafts"]
    assert draft["can_file"]
    mock_jira.create_error = True
    route = f"{prefix}/bug-drafts/{result_id}/file"
    confirm = {"confirmed": True, "reviewed_candidates": []}
    assert (await api.post(route, json=confirm)).status_code == 502
    assert (await api.post(route, json=confirm)).status_code == 409
    assert len(mock_jira.created) == 1


@pytest.mark.asyncio
async def test_approving_run_does_not_file_draft_and_old_failure_cannot_be_filed(db, monkeypatch, mock_jira, api):
    from src.app.services import uat_review

    run, result_id = await _failed_run(db, monkeypatch, mock_jira)
    await uat_review.record_override(db, run, case_id="happy_path:0", status="passed")
    await uat_review.approve(db, run, next_step=None, notes=None, jira=mock_jira)
    route = f"/uat-runs/{run.id}/bug-drafts/{result_id}/file"
    assert (await api.post(route, json={"confirmed": True, "reviewed_candidates": []})).status_code == 409
    assert mock_jira.created == []
