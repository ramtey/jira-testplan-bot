"""n57: doc-only tickets (doc_deliverable, the planner's doc-only spec mode)."""
from __future__ import annotations

import pytest

from src.app.doc_deliverable import doc_links_in, doc_only_links, names_doc_deliverable
from src.app.models import GenerateTestPlanRequest
from src.app.services import plan_service
from src.app.source_grounding import spec_only_notice

GDOC = "https://docs.google.com/document/d/1Ko82ZH9KgDxmMSnblutg/edit"
WIKI = "https://skyslope.atlassian.net/wiki/spaces/ENG/pages/123/Embedding"


def _adf(url):
    return {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [
        {"type": "text", "text": "Doc updated for review: "},
        {"type": "inlineCard", "attrs": {"url": url}}]}]}


def test_doc_links_from_text_adf_and_comment_objects_deduped():
    got = doc_links_in(f"see {GDOC}.", [{"body": _adf(GDOC)}], _adf(WIKI),
                       "https://github.com/org/app/pull/1 https://example.com/x")
    assert got == [GDOC, WIKI]


@pytest.mark.parametrize("summary,expected", [
    ("Mobile embedding doc: add a Forms onboarding section", True),
    ("Update the Docs for the Partner API", True),
    ("Runbook for Forms sync failures", True),
    ("Confluence page for the release process", True),
    ("Add document upload to the transaction page", False),  # SkySlope product noun
    ("Documents tab crashes on iPad", False),
    ("Doctor the dashboard numbers", False),
])
def test_summary_names_a_doc_deliverable(summary, expected):
    assert names_doc_deliverable(summary) is expected


def test_a_doc_label_counts():
    assert names_doc_deliverable("Forms onboarding section", ["Documentation"])


@pytest.mark.parametrize("issue_type", ["Epic", "Bug"])
def test_epic_and_bug_are_never_doc_only(issue_type):
    assert doc_only_links(issue_type=issue_type, summary="Update docs", texts=[GDOC]) == []


def test_remote_links_count():
    assert doc_only_links(issue_type="Task", summary="Update docs", texts=["no link"],
                          remote_urls=[WIKI]) == [WIKI]


def _request(**kw):
    base = dict(ticket_key="SK-3414", summary="Mobile embedding doc: add a section",
                description=f"Add a section to {GDOC}", issue_type="Task")
    return GenerateTestPlanRequest(**{**base, **kw})


def test_planner_derives_doc_links_from_a_browser_payload():
    assert plan_service._doc_only_links(_request(), None) == [GDOC]


def test_planner_prefers_the_watchers_links():
    assert plan_service._doc_only_links(_request(doc_links=[WIKI]), None) == [WIKI]


def test_planner_any_pr_even_declined_is_not_doc_only():
    dev = {"pull_requests": [{"url": "https://github.com/org/app/pull/1", "status": "DECLINED"}]}
    assert plan_service._doc_only_links(_request(), dev) == []


def test_planner_unread_comments_is_not_doc_only():
    assert plan_service._doc_only_links(_request(comments_unavailable=True), None) == []


def test_doc_only_notice_names_the_doc_and_no_siblings():
    notice = spec_only_notice({"ac_count": 2, "doc_links": [GDOC], "parent_key": "SK-2931",
                               "borrowed_from": [], "siblings_considered": 0})
    assert notice["mode"] == "spec_only"
    assert GDOC in notice["message"] and "SK-2931" not in notice["message"]


@pytest.mark.asyncio
async def test_doc_only_spec_mode_borrows_no_sibling_prs(monkeypatch):
    async def never(*a, **k):
        raise AssertionError("a doc-only ticket must not borrow sibling PRs")

    monkeypatch.setattr(plan_service, "_borrow_sibling_sources", never)
    req, _prov, spec = await plan_service._write_from_acs(
        _request(), None, {"pull_requests": []}, ac_count=2, parent_key="SK-2931",
        doc_links=[GDOC])
    assert spec["doc_links"] == [GDOC]
    assert req.development_info["spec_only"]["doc_links"] == [GDOC]
    assert not (req.development_info.get("pull_requests") or [])
