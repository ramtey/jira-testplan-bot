from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import httpx
import pytest

from src.app import jira_client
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


async def _failed_run(db, monkeypatch, mock_jira, *, actual="No confirmation appeared."):
    body = deepcopy(BODY)
    body["happy_path"][0]["expected"] = "The confirmation appears."
    await _live_plan(db, body=body)
    run = await _start(db, monkeypatch)
    evidence = Path(run.evidence_dir)
    evidence.mkdir(parents=True)
    (evidence / "failure.png").write_bytes(b"frame")
    (evidence / "failure.log").write_text("confirmation timeout")
    out = await uat_runs.record_result(db, run, leg="mobile", payload={"attempt_id": run.legs["mobile"]["attempt_id"],
        "case_id": "happy_path:0",
        "status": "failed",
        "observed_environment": "Integration",
        "observed_build": "2.15.0 (1)",
        "evidence": [
            {"kind": "screenshot", "ref": "failure.png", "text": actual},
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


@pytest.mark.asyncio
async def test_shared_failure_uses_earlier_screenshot_and_folds_legacy_draft(db, monkeypatch, mock_jira, api):
    body = deepcopy(BODY)
    body["happy_path"][0]["expected"] = "The confirmation appears."
    await _live_plan(db, body=body)
    run = await _start(db, monkeypatch)
    evidence = Path(run.evidence_dir)
    evidence.mkdir(parents=True)
    for name in ("early.png", "retake.png"):
        (evidence / name).write_bytes(b"frame")

    async def fail(case_id, ref, actual):
        result = await uat_runs.record_result(db, run, leg="mobile", payload={"attempt_id": run.legs["mobile"]["attempt_id"],
            "case_id": case_id, "status": "failed",
            "evidence": [{"kind": "screenshot", "ref": ref, "text": actual}],
        })
        return result["result_id"]

    original = await fail("happy_path:0", "early.png", "No confirmation appeared.")
    regression = await fail("regression_checklist:0", "early.png", "The order never finished saving.")
    await fail("happy_path:0", "retake.png", "No confirmation appeared on a second attempt.")
    collection = db[uat_bug_drafts.COLLECTION]
    assert await collection.count_documents({"run_id": run.id}) == 1
    # Legacy code persisted even a standalone regression title as a draft.
    await collection.insert_one({"_id": regression, "run_id": run.id, "state": "draft",
                                 "case_id": "regression_checklist:0", "steps": []})
    await _finish_rounds(db, run)
    prefix = f"/uat-runs/{run.id}"
    view = (await api.get(f"{prefix}/review")).json()
    draft, = view["bug_drafts"]
    assert draft["result_id"] == original
    assert draft["can_file"]
    assert {case["id"] for case in draft["cases"]} == {"happy_path:0", "regression_checklist:0"}
    incomplete = next(c for c in view["cases"] if c["id"] == "regression_checklist:0")
    assert "Needs details" in incomplete["result"]["draft_note"]
    assert "included in the shared draft" in incomplete["result"]["draft_note"]
    merged = await collection.find_one({"_id": regression})
    assert merged["state"] == "merged" and merged["merged_into"] == original

    confirm = {"confirmed": True, "reviewed_candidates": []}
    assert (await api.post(f"{prefix}/bug-drafts/{regression}/file", json=confirm)).status_code == 409
    for _ in range(2):
        response = await api.post(f"{prefix}/bug-drafts/{original}/file", json=confirm)
        assert response.status_code == 200
    (_key, _title, description), = mock_jira.created
    assert "Failed cases:" in description
    assert "Order history still loads" in description


@pytest.mark.asyncio
@pytest.mark.parametrize("case_id,missing", [("happy_path:0", "expected result"),
                                              ("regression_checklist:0", "reproduction steps")])
async def test_incomplete_failure_stays_in_results_and_cannot_file_old_draft(
    db, monkeypatch, mock_jira, api, case_id, missing
):
    await _live_plan(db)
    run = await _start(db, monkeypatch)
    result = await uat_runs.record_result(db, run, leg="mobile", payload={"attempt_id": run.legs["mobile"]["attempt_id"],
        "case_id": case_id, "status": "failed",
        "evidence": [{"kind": "assertion", "text": "The order never finished saving."}],
    })
    result_id = result["result_id"]
    collection = db[uat_bug_drafts.COLLECTION]
    assert await collection.count_documents({"run_id": run.id}) == 0
    assert mock_jira.searches == []
    await collection.insert_one({"_id": result_id, "run_id": run.id, "state": "draft"})
    await _finish_rounds(db, run)
    prefix = f"/uat-runs/{run.id}"
    view = (await api.get(f"{prefix}/review")).json()
    assert view["bug_drafts"] == []
    case = next(c for c in view["cases"] if c["id"] == case_id)
    assert "Needs details" in case["result"]["draft_note"]
    assert missing in case["result"]["draft_note"]
    response = await api.post(f"{prefix}/bug-drafts/{result_id}/file",
                              json={"confirmed": True, "reviewed_candidates": []})
    assert response.status_code == 409
    assert not mock_jira.created


@pytest.mark.asyncio
async def test_draft_ranks_matches_and_requires_reviewer_to_acknowledge_them(db, monkeypatch, mock_jira, api):
    mock_jira.candidates = []
    run, result_id = await _failed_run(db, monkeypatch, mock_jira, actual="Checkout confirmation screen stays blank.")
    # Recheck old drafts that were stored before ranked candidates were introduced.
    await db[uat_bug_drafts.COLLECTION].update_one(
        {"_id": result_id}, {"$unset": {"duplicates_checked_at": ""}})
    mock_jira.candidates = [
        {"key": "SK-79", "summary": "Review checkout confirmation"},
        {"key": "SK-80", "summary": "Deprecated TLS configuration"},
        {"key": "SK-81", "summary": "[Mobile] Checkout confirmation screen remains blank after saving an order"},
    ]
    prefix = f"/uat-runs/{run.id}"
    draft, = (await api.get(f"{prefix}/review")).json()["bug_drafts"]
    assert [(m["key"], m["strength"]) for m in draft["candidates"]] == [
        ("SK-81", "strong"), ("SK-79", "possible"),
    ]
    assert draft["can_file"]
    route = f"{prefix}/bug-drafts/{result_id}/file"
    refused = await api.post(route, json={"confirmed": True, "reviewed_candidates": ["SK-79"]})
    assert refused.status_code == 409
    assert mock_jira.created == []
    accepted = await api.post(route, json={"confirmed": True, "reviewed_candidates": ["SK-81", "SK-79"]})
    assert accepted.status_code == 200
    assert len(mock_jira.created) == 1


@pytest.mark.asyncio
async def test_jira_duplicate_query_scopes_to_source_and_configured_projects(monkeypatch):
    monkeypatch.setattr(jira_client.settings, "jira_url", "https://jira.example.test")
    monkeypatch.setattr(jira_client.settings, "uat_bug_project_keys", [" alt ", "DEMO"])

    def search(request):
        assert request.method == "POST"
        assert request.url.path == "/rest/api/3/search/jql"
        jql = json.loads(request.content)["jql"]
        assert jql.startswith('project in ("ALT", "DEMO") AND issuetype = Bug AND statusCategory != Done')
        assert 'linkedIssues("DEMO-1")' in jql
        return httpx.Response(200, json={"issues": [
            {"key": "ALT-2", "fields": {"summary": "Checkout page blank"}},
            {"key": "DEMO-2", "fields": {"summary": "Checkout button unusable"}},
            {"key": "UNRELATED-2", "fields": {"summary": "Unrelated bug"}},
        ]})

    monkeypatch.setattr(jira_client, "retrying_client",
                        lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(search)))
    result = await jira_client.JiraClient().search_open_bug_candidates("DEMO-1", ["Checkout page blank"])
    assert [item["key"] for item in result] == ["ALT-2", "DEMO-2"]
