"""SK-3020: a grounding PR in an archived or inaccessible repo says so.

The plan was grounded on (among others) a PR in a repo that was later
archived and is no longer visible to the token: GitHub answers 404 (GraphQL:
"Could not resolve to a Repository"). Auto-post's verification said only
"could not verify grounding PRs: <repo>#6 ... Check GitHub/Jira access and
retry", the same words as a GitHub outage, and retried a read that could not
succeed.

What these tests hold:

* a 404 names the repo and says "repo archived or inaccessible", never
  "transient";
* a 5xx, timeout or rate limit is said to be transient, never a fact about
  the repo (memory ``transient-failure-stated-as-fact``);
* a failure nobody classified claims neither.
"""

from __future__ import annotations

import copy
import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from src.app.github_client import GitHubClient
from src.app.pr_state_recheck import PHASE_POST, recheck_pr_states, unreadable_reason
from src.app.services import auto_post

from .test_auto_post import PLAN_BODY, _Harness

REAL_FETCH = GitHubClient.fetch_pr_details
REPO = "example-org/partnerships-sdk"
URL = f"https://github.com/{REPO}/pull/6"


async def _fetch(respond):
    client = GitHubClient()
    client.token = "test-token"
    http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    with patch("src.app.github_client.httpx.AsyncClient", return_value=http):
        got = await client.fetch_pr_details(URL, include_comments=False)
    return got, client.pr_read_failures.get(URL)


# ---------------------------------------------------------------------------
# GitHubClient says why a PR read failed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("status,body,headers,kind", [
    (404, {"message": "Not Found"}, {}, "not_found"),
    (500, {"message": "Server Error"}, {}, "transient"),
    (502, {}, {}, "transient"),
    (429, {"message": "slow down"}, {}, "rate_limited"),
    (403, {"message": "API rate limit exceeded for user"}, {}, "rate_limited"),
    (403, {"message": "Forbidden"}, {"x-ratelimit-remaining": "0"}, "rate_limited"),
    (403, {"message": "Resource protected by organization SAML enforcement"}, {}, "forbidden"),
    (401, {"message": "Bad credentials"}, {}, "forbidden"),
    (422, {"message": "Unprocessable"}, {}, "error"),
])
async def test_failed_pr_read_records_its_kind(status, body, headers, kind):
    got, failure = await _fetch(lambda r: httpx.Response(status, json=body, headers=headers))
    assert got is None
    assert failure["kind"] == kind and failure["status"] == status


@pytest.mark.asyncio
async def test_timeout_is_transient():
    def respond(request):
        raise httpx.ReadTimeout("timed out", request=request)

    got, failure = await _fetch(respond)
    assert got is None and failure == {"kind": "transient", "status": None, "message": "ReadTimeout"}


@pytest.mark.asyncio
async def test_a_successful_read_clears_the_last_failure():
    client = GitHubClient()
    client.token = "test-token"
    pr = {"number": 6, "title": "t", "state": "closed", "merged": True, "head": {"sha": "a" * 40},
          "merge_commit_sha": "b" * 40, "base": {"sha": "c" * 40}, "user": {"login": "x"}}
    answers = iter([httpx.Response(404, json={"message": "Not Found"}),
                    httpx.Response(200, json=pr), httpx.Response(200, json=[])])
    transport, real = httpx.MockTransport(lambda r: next(answers)), httpx.AsyncClient
    with patch("src.app.github_client.httpx.AsyncClient",
               side_effect=lambda **kw: real(transport=transport)):
        assert await client.fetch_pr_details(URL, include_comments=False) is None
        assert client.pr_read_failures[URL]["kind"] == "not_found"
        assert (await client.fetch_pr_details(URL, include_comments=False)).number == 6
    assert URL not in client.pr_read_failures


# ---------------------------------------------------------------------------
# The words
# ---------------------------------------------------------------------------


def test_404_names_the_repo_as_archived_or_inaccessible_never_transient():
    why = unreadable_reason(f"{REPO}#6", REPO, {"kind": "not_found", "status": 404, "message": "Not Found"})
    assert why == f"{REPO}#6 (repo {REPO} archived or inaccessible: GitHub returned 404)"
    assert "transient" not in why


@pytest.mark.parametrize("failure,expected", [
    ({"kind": "transient", "status": 503, "message": ""}, "GitHub did not answer: HTTP 503, transient"),
    ({"kind": "transient", "status": None, "message": "ReadTimeout"},
     "GitHub did not answer: ReadTimeout, transient"),
    ({"kind": "rate_limited", "status": 403, "message": "API rate limit exceeded"},
     "GitHub rate limit, transient: retry later"),
])
def test_transient_failures_are_said_to_be_transient_not_archived(failure, expected):
    why = unreadable_reason(f"{REPO}#6", REPO, failure)
    assert expected in why
    assert "archived" not in why and "inaccessible" not in why


def test_forbidden_says_github_refused_with_its_message():
    why = unreadable_reason("r#1", "r", {"kind": "forbidden", "status": 403, "message": "SAML enforcement"})
    assert why == "r#1 (GitHub refused access: HTTP 403: SAML enforcement)"


@pytest.mark.parametrize("failure", [None, {"kind": "error", "status": None, "message": ""}])
def test_unknown_failure_claims_neither(failure):
    why = unreadable_reason("r#1", "r", failure)
    assert why == "r#1 (not re-read: reason unknown)"


# ---------------------------------------------------------------------------
# The re-check report
# ---------------------------------------------------------------------------


class _GitHub:
    """One PR GitHub will not show (404), recorded like the real client."""

    def __init__(self, failure):
        self.pr_read_failures = {}
        self.failure = failure

    async def fetch_pr_details(self, url, include_patch=False, include_comments=True):
        self.pr_read_failures[url] = self.failure
        return None


def _plan():
    plan = copy.deepcopy(PLAN_BODY)
    plan["source_provenance"]["pull_requests"][0].update(url=URL, repository=REPO, number=6)
    return plan


@pytest.mark.asyncio
async def test_recheck_report_names_the_inaccessible_repo():
    plan = _plan()
    report = await recheck_pr_states(plan, phase=PHASE_POST,
                                     github=_GitHub({"kind": "not_found", "status": 404, "message": ""}))
    label = f"{REPO}#6"
    assert report["unreadable"] == [label]
    assert report["inaccessible"] == [label]
    assert "archived or inaccessible" in report["unreadable_why"][label]
    # The plan's visible note keeps its shape: labels only.
    assert plan["pr_state_refresh"]["unreadable"] == [label]
    assert "unreadable_why" not in plan["pr_state_refresh"]
    assert "inaccessible" not in plan["pr_state_refresh"]


@pytest.mark.asyncio
async def test_recheck_report_keeps_a_5xx_transient():
    report = await recheck_pr_states(_plan(), phase=PHASE_POST,
                                     github=_GitHub({"kind": "transient", "status": 502, "message": ""}))
    assert report["inaccessible"] == []
    assert "transient" in report["unreadable_why"][f"{REPO}#6"]


@pytest.mark.asyncio
async def test_a_client_that_raises_is_not_called_inaccessible():
    class Raises:
        async def fetch_pr_details(self, *a, **k):
            raise RuntimeError("boom")

    report = await recheck_pr_states(_plan(), phase=PHASE_POST, github=Raises())
    assert report["inaccessible"] == []
    assert report["unreadable_why"][f"{REPO}#6"] == f"{REPO}#6 (not re-read: RuntimeError)"


# ---------------------------------------------------------------------------
# Auto-post's reason
# ---------------------------------------------------------------------------


def _stored_with_repo():
    from .test_auto_post import _stored

    stored = _stored()
    stored.body = json.dumps(_plan())
    return stored


@pytest.mark.asyncio
async def test_auto_post_reason_names_the_archived_repo():
    failure = (None, {"kind": "not_found", "status": 404, "message": "Not Found"})
    with _Harness() as h, \
            patch.object(auto_post.GitHubClient, "fetch_pr_details", REAL_FETCH), \
            patch.object(auto_post.GitHubClient, "_fetch_pr_details", AsyncMock(return_value=failure)):
        auto_post.plan_repository.get_plan_with_cases.return_value = (_stored_with_repo(), [])
        out = await auto_post.auto_post_own_plan(h.jira, "SK-1")
    assert out.reason == auto_post.FAIL_FRESHNESS_UNKNOWN
    assert f"{REPO}#6 (repo {REPO} archived or inaccessible: GitHub returned 404)" in out.detail
    assert "Retrying will not help while the repo stays archived or inaccessible" in out.detail
    assert "Check GitHub/Jira access" not in out.detail
    assert "transient" not in out.detail
    h.post_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_post_reason_keeps_a_github_outage_transient():
    failure = (None, {"kind": "transient", "status": 503, "message": ""})
    with _Harness() as h, \
            patch.object(auto_post.GitHubClient, "fetch_pr_details", REAL_FETCH), \
            patch.object(auto_post.GitHubClient, "_fetch_pr_details", AsyncMock(return_value=failure)):
        auto_post.plan_repository.get_plan_with_cases.return_value = (_stored_with_repo(), [])
        out = await auto_post.auto_post_own_plan(h.jira, "SK-1")
    assert out.reason == auto_post.FAIL_FRESHNESS_UNKNOWN
    assert f"{REPO}#6 (GitHub did not answer: HTTP 503, transient)" in out.detail
    assert "archived" not in out.detail
    assert "Automatic verification retries exhausted" in out.detail
    h.post_one.assert_not_awaited()


@pytest.mark.asyncio
async def test_auto_post_mixed_inaccessible_and_unverified_keeps_the_retry_wording():
    report = {"refuse": [], "retryable_refusals": [], "changes": [], "modified": False,
              "unreadable": [f"{REPO}#6"], "inaccessible": [f"{REPO}#6"],
              "unreadable_why": {f"{REPO}#6": f"{REPO}#6 (repo {REPO} archived or inaccessible: GitHub returned 404)"},
              "unverified": ["example-org/svc#2: merged state could not be confirmed"]}
    with _Harness() as h, patch.object(auto_post, "recheck_pr_states", AsyncMock(return_value=report)):
        out = await auto_post.auto_post_own_plan(h.jira, "SK-1")
    assert "archived or inaccessible" in out.detail
    assert "example-org/svc#2: merged state could not be confirmed" in out.detail
    assert "Check GitHub/Jira access and retry" in out.detail

