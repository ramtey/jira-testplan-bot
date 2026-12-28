"""A refused Jira token reads as a refused token, everywhere.

2026-12-28: JIRA_API_TOKEN expired. /myself answered 401 with an empty body,
the health check's .json() raised, and /health/tokens said
``service_unavailable: Unexpected error: Expecting value...`` (which the
watcher reads as "could not reach Jira", so no alert). Meanwhile /search/jql
answered 200 with no issues as an anonymous user, and every sweep read an
empty queue. All stubbed: no test here talks to a real Jira.
"""

import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.app import jira_auth  # noqa: E402
from src.app import jira_client as jc  # noqa: E402
from src.app import token_service as ts  # noqa: E402
from src.app.jira_client import JiraAuthError, JiraClient, JiraNotFoundError  # noqa: E402
from src.app.services import queue_watcher  # noqa: E402

AUTHED = {"x-aaccountid": "557058:test"}


# ---------------------------------------------------------------------------
# /health/tokens Jira check
# ---------------------------------------------------------------------------


def _stub_myself(monkeypatch, status, *, body=b"", headers=None):
    async def _get(self, url, **kwargs):
        return httpx.Response(status, content=body, headers=headers or {},
                              request=httpx.Request("GET", url))
    monkeypatch.setattr(httpx.AsyncClient, "get", _get)


@pytest.mark.asyncio
async def test_health_401_with_empty_body_is_invalid_not_unavailable(monkeypatch):
    _stub_myself(monkeypatch, 401, body=b"")
    st = await ts.TokenHealthService().validate_jira_token()
    assert st.is_valid is False
    assert st.error_type == ts.TokenErrorType.INVALID
    assert st.error_message == (
        "Jira API token expired or invalid (401): regenerate JIRA_API_TOKEN and restart")
    assert st.help_url == "https://id.atlassian.com/manage-profile/security/api-tokens"
    assert "Expecting value" not in (st.error_message or "")


@pytest.mark.asyncio
async def test_health_401_with_html_body_is_invalid(monkeypatch):
    _stub_myself(monkeypatch, 401, body=b"<html>Unauthorized</html>",
                 headers={"content-type": "text/html"})
    st = await ts.TokenHealthService().validate_jira_token()
    assert st.error_type == ts.TokenErrorType.INVALID
    assert "(401)" in st.error_message


@pytest.mark.asyncio
async def test_health_401_json_body_saying_expired_is_expired(monkeypatch):
    _stub_myself(monkeypatch, 401, body=json.dumps(
        {"errorMessages": ["API token has expired"]}).encode())
    st = await ts.TokenHealthService().validate_jira_token()
    assert st.error_type == ts.TokenErrorType.EXPIRED
    assert st.error_message.startswith("Jira API token expired or invalid (401)")
    assert st.help_url == jira_auth.JIRA_TOKEN_HELP_URL


@pytest.mark.asyncio
async def test_health_401_json_body_generic_is_invalid(monkeypatch):
    _stub_myself(monkeypatch, 401, body=json.dumps(
        {"errorMessages": ["Client must be authenticated to access this resource."]}).encode())
    st = await ts.TokenHealthService().validate_jira_token()
    assert st.error_type == ts.TokenErrorType.INVALID


@pytest.mark.asyncio
async def test_health_403_is_refused(monkeypatch):
    _stub_myself(monkeypatch, 403, body=b"")
    st = await ts.TokenHealthService().validate_jira_token()
    assert st.is_valid is False
    assert st.error_type == ts.TokenErrorType.INSUFFICIENT_PERMISSIONS
    assert st.error_message.startswith("Jira API token refused (403)")
    assert st.help_url == jira_auth.JIRA_TOKEN_HELP_URL


@pytest.mark.asyncio
async def test_health_200_is_valid(monkeypatch):
    _stub_myself(monkeypatch, 200, body=json.dumps(
        {"emailAddress": "bot@example.invalid", "displayName": "Bot"}).encode())
    st = await ts.TokenHealthService().validate_jira_token()
    assert st.is_valid is True
    assert st.error_type == ts.TokenErrorType.VALID


@pytest.mark.asyncio
async def test_health_200_without_a_user_record_is_not_called_valid(monkeypatch):
    _stub_myself(monkeypatch, 200, body=b"<html>login</html>")
    st = await ts.TokenHealthService().validate_jira_token()
    assert st.is_valid is False
    assert st.error_type == ts.TokenErrorType.SERVICE_UNAVAILABLE


def test_the_watcher_treats_an_expired_jira_token_as_a_problem():
    st = ts.TokenStatus(service_name="Jira", is_valid=False, is_required=True,
                        error_type=ts.TokenErrorType.INVALID,
                        error_message=jira_auth.JIRA_401_MESSAGE)
    assert queue_watcher._is_token_problem(st) is True


# ---------------------------------------------------------------------------
# JiraClient
# ---------------------------------------------------------------------------


class _Jira:
    """A stub Jira site: a handler per path, and a log of what was asked."""

    def __init__(self, routes):
        self.routes = routes
        self.calls: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request.url.path)
        for prefix, response in self.routes.items():
            if request.url.path.startswith(prefix):
                return response() if callable(response) else response
        return httpx.Response(200, json={"values": []}, headers=AUTHED)


@pytest.fixture
def jira_site(monkeypatch):
    """Route JiraClient's HTTP to a stub, and turn the token-confirm cache
    back on (conftest starts every test with the token vouched for)."""
    monkeypatch.setattr(jira_auth, "auth_recently_confirmed", lambda: False)
    jira_auth.clear_auth_confirmed()

    from src.app.services import escaped_bugs

    def install(routes):
        site = _Jira(routes)

        def _client(**kw):
            return httpx.AsyncClient(transport=httpx.MockTransport(site.handler))
        monkeypatch.setattr(jc, "retrying_client", _client)
        monkeypatch.setattr(escaped_bugs, "retrying_client", _client)
        return site
    return install


def _search(issues=(), headers=AUTHED, status=200):
    return httpx.Response(status, json={"issues": list(issues)}, headers=headers)


@pytest.mark.asyncio
async def test_search_401_with_empty_body_raises_auth_error(jira_site):
    jira_site({"/rest/api/3/search/jql": httpx.Response(401, content=b"")})
    with pytest.raises(JiraAuthError) as exc:
        await JiraClient().search_project_issues("SK", "Ready To Test")
    assert exc.value.status_code == 401
    assert "expired or invalid (401)" in str(exc.value)


@pytest.mark.asyncio
async def test_search_403_raises_auth_error(jira_site):
    jira_site({"/rest/api/3/search/jql": httpx.Response(403, content=b"")})
    with pytest.raises(JiraAuthError) as exc:
        await JiraClient().search_keys_entered_status("SK", "In Testing", within_hours=1)
    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_missing_credentials_raise_before_any_request(jira_site, monkeypatch):
    site = jira_site({})
    monkeypatch.setattr(jc.settings, "jira_api_token", "")
    with pytest.raises(JiraAuthError) as exc:
        await JiraClient().search_project_issues("SK", "Ready To Test")
    assert exc.value.error_type == "missing"
    assert site.calls == []


@pytest.mark.asyncio
async def test_anonymous_empty_search_raises_when_myself_refuses(jira_site):
    """The incident: search 200 + no issues + no account header, /myself 401."""
    site = jira_site({
        "/rest/api/3/search/jql": _search(headers={}),
        "/rest/api/3/myself": httpx.Response(401, content=b""),
    })
    with pytest.raises(JiraAuthError) as exc:
        await JiraClient().search_project_issues("SK", "Ready To Test")
    assert exc.value.status_code == 401
    assert "anonymous" in str(exc.value)
    assert "/rest/api/3/myself" in site.calls


@pytest.mark.asyncio
async def test_failed_login_header_raises_without_a_myself_call(jira_site):
    site = jira_site({
        "/rest/api/3/search/jql": _search(headers={"x-seraph-loginreason": "AUTHENTICATED_FAILED"}),
    })
    with pytest.raises(JiraAuthError):
        await JiraClient().search_keys_entered_status("SK", "In Testing", within_hours=1)
    assert "/rest/api/3/myself" not in site.calls


@pytest.mark.asyncio
async def test_an_authenticated_search_costs_no_extra_call(jira_site):
    site = jira_site({
        "/rest/api/3/search/jql": _search([{"key": "SK-1", "fields": {"summary": "x"}}]),
    })
    keys = await JiraClient().search_keys_entered_status("SK", "In Testing", within_hours=1)
    assert keys == ["SK-1"]
    assert "/rest/api/3/myself" not in site.calls


@pytest.mark.asyncio
async def test_a_headerless_answer_with_a_good_token_is_confirmed_once(jira_site, monkeypatch):
    """A proxy that strips the header costs one /myself per TTL, not per search."""
    site = jira_site({
        "/rest/api/3/search/jql": lambda: _search(headers={}),
        "/rest/api/3/myself": httpx.Response(200, json={"accountId": "x"}),
    })
    # jira_site turned the cache off; turn the real one back on for this test.
    monkeypatch.setattr(jira_auth, "auth_recently_confirmed", _real_recently_confirmed)
    client = JiraClient()
    assert await client.search_keys_entered_status("SK", "In Testing", within_hours=1) == []
    assert await client.search_keys_entered_status("SK", "In Testing", within_hours=1) == []
    assert site.calls.count("/rest/api/3/myself") == 1


def _real_recently_confirmed() -> bool:
    return (jira_auth._auth_confirmed_at is not None
            and __import__("time").monotonic() - jira_auth._auth_confirmed_at
            < jira_auth.AUTH_CONFIRM_TTL_S)


@pytest.mark.asyncio
async def test_a_404_served_to_nobody_is_an_auth_error_not_not_found(jira_site):
    jira_site({
        "/rest/api/3/issue/SK-1": httpx.Response(404, json={"errorMessages": ["Issue does not exist"]}),
        "/rest/api/3/myself": httpx.Response(401, content=b""),
    })
    with pytest.raises(JiraAuthError):
        await JiraClient().get_issue_status("SK-1")


@pytest.mark.asyncio
async def test_a_real_404_is_still_not_found(jira_site):
    jira_site({
        "/rest/api/3/issue/SK-1": httpx.Response(
            404, json={"errorMessages": ["Issue does not exist"]}, headers=AUTHED),
    })
    with pytest.raises(JiraNotFoundError):
        await JiraClient().get_issue_status("SK-1")


# ---------------------------------------------------------------------------
# Callers
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_n4_search_raises_on_an_anonymous_answer(jira_site):
    from src.app.services.escaped_bugs import JiraReader

    site = jira_site({
        "/rest/api/3/search/jql": _search(headers={}),
        "/rest/api/3/myself": httpx.Response(401, content=b""),
    })
    with pytest.raises(JiraAuthError):
        await JiraReader().search("project = SK", ["summary"])
    assert site.calls == ["/rest/api/3/search/jql", "/rest/api/3/myself"]


def test_impact_metrics_search_raises_on_an_anonymous_answer(monkeypatch):
    monkeypatch.setattr(jira_auth, "auth_recently_confirmed", lambda: False)
    from scripts.plan_wait_metrics import _jql_keys

    def handler(request):
        if request.url.path == "/rest/api/3/myself":
            return httpx.Response(401, content=b"")
        return httpx.Response(200, json={"issues": [], "isLast": True})

    with httpx.Client(base_url="https://jira.example.invalid",
                      transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(JiraAuthError):
            _jql_keys(client, "project = SK")


def test_impact_metrics_search_with_a_good_token_counts(monkeypatch):
    from scripts.plan_wait_metrics import _jql_keys

    def handler(request):
        return httpx.Response(200, json={"issues": [{"key": "SK-1"}], "isLast": True},
                              headers=AUTHED)

    with httpx.Client(base_url="https://jira.example.invalid",
                      transport=httpx.MockTransport(handler)) as client:
        assert _jql_keys(client, "project = SK") == ["SK-1"]


@pytest.mark.asyncio
async def test_watcher_alert_says_jira_token_not_jira_down(monkeypatch):
    sent = []
    monkeypatch.setattr(queue_watcher, "notify", lambda t, m, **k: sent.append((t, m)))

    class _Health:
        async def validate_all_tokens(self):
            return [ts.TokenStatus(service_name="Jira", is_valid=False, is_required=True,
                                   error_type=ts.TokenErrorType.INVALID,
                                   error_message=jira_auth.JIRA_401_MESSAGE,
                                   help_url=jira_auth.JIRA_TOKEN_HELP_URL)]
    monkeypatch.setattr(ts, "TokenHealthService", lambda: _Health())
    queue_watcher._token_health.clear()
    try:
        await queue_watcher.check_tokens_once()
    finally:
        queue_watcher._token_health.clear()
    assert len(sent) == 1
    title, message = sent[0]
    assert "Jira token" in title
    assert "expired or invalid (401)" in message
    assert "generated without it" not in message


@pytest.mark.asyncio
async def test_a_jira_refusal_forces_one_token_check_per_outage(monkeypatch):
    forced = []

    async def _check(*, force=False):
        forced.append(force)
        queue_watcher._write_token_state({"health": {"Jira": False}})
        return []
    monkeypatch.setattr(queue_watcher, "check_tokens_if_due", _check)

    await queue_watcher._alert_jira_refused()
    await queue_watcher._alert_jira_refused()
    assert forced == [True], "already recorded broken: no re-check every sweep"


@pytest.mark.asyncio
async def test_auto_intake_reports_a_refused_token_as_a_queue_error(monkeypatch):
    from src.app.services import auto_intake

    class _J:
        async def search_project_issues(self, project, queue):
            raise JiraAuthError(jira_auth.JIRA_401_MESSAGE, status_code=401)

    monkeypatch.setattr(auto_intake.settings, "watch_auto_intake_enabled", True)
    monkeypatch.setattr(auto_intake.settings, "watch_auto_intake_assignee_account_id", "acct")
    monkeypatch.setattr(auto_intake.settings, "watch_status", "Ready To Test")
    monkeypatch.setattr(auto_intake.settings, "auto_post_status", "In Testing")
    monkeypatch.setattr(auto_intake.settings, "watch_auto_intake_max_uat_backlog", 0)
    monkeypatch.setattr(auto_intake, "mac_load", lambda: 0.0)
    monkeypatch.setattr(auto_intake, "get_db", lambda: object())
    result = await auto_intake.sweep(projects=["SK"], jira=_J())
    assert result.queue_error and "expired or invalid (401)" in result.queue_error
    assert result.scanned == 0
