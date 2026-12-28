"""What a refused Jira token looks like, in one place.

On 2026-12-28 JIRA_API_TOKEN expired. Two things went wrong at once:

* ``/health/tokens`` called ``response.json()`` on the 401's empty body, the
  JSONDecodeError fell into the catch-all, and the check reported
  ``service_unavailable`` — which the watcher reads as "could not reach Jira,
  learned nothing about the token", so no alert fired.
* ``/rest/api/3/search/jql`` does not 401 a bad Basic login: Jira Cloud runs
  the search anonymously and answers 200 with no issues. Every sweep read
  "0 tickets" as an empty queue.

The health check, ``JiraClient`` and the scripts that talk to Jira directly
share these messages and this detector so a refused token reads the same
everywhere: "token expired or invalid", never "Jira down" or "nothing to do".
"""

from __future__ import annotations

import time

JIRA_TOKEN_HELP_URL = "https://id.atlassian.com/manage-profile/security/api-tokens"

JIRA_401_MESSAGE = (
    "Jira API token expired or invalid (401): regenerate JIRA_API_TOKEN and restart"
)
JIRA_403_MESSAGE = (
    "Jira API token refused (403): check JIRA_USERNAME / JIRA_API_TOKEN access, "
    "or regenerate JIRA_API_TOKEN and restart"
)
JIRA_MISSING_MESSAGE = (
    "Jira credentials not configured: set JIRA_URL, JIRA_USERNAME and "
    "JIRA_API_TOKEN in .env and restart"
)
JIRA_ANONYMOUS_MESSAGE = (
    "Jira answered as an anonymous user, so the token was not accepted "
    "(401 on /myself): regenerate JIRA_API_TOKEN and restart"
)

#: Jira Cloud sets this on every response to an authenticated caller (the
#: caller's accountId). Seen on a valid-token /search/jql on 2026-12-28. An
#: anonymous answer cannot carry it, so its absence is the cheap hint that a
#: 200 may have been served to nobody; /myself then confirms.
AUTHENTICATED_HEADER = "x-aaccountid"

#: Jira Server / older Cloud edges report a failed Basic login here and then
#: carry on anonymously. Any of these values is proof on its own.
_SERAPH_HEADER = "x-seraph-loginreason"
_SERAPH_FAILED = ("AUTHENTICATED_FAILED", "AUTHENTICATION_DENIED")


class JiraAuthError(Exception):
    """Raised when Jira refuses the token (401/403), answers anonymously, or
    no credentials are configured. ``jira_client.JiraAuthError`` is this class.
    """

    def __init__(self, message: str, status_code: int, error_type: str = "invalid") -> None:
        """
        Args:
            message: Error message
            status_code: HTTP status code (401 or 403; 401 for missing credentials)
            error_type: "invalid", "expired", "insufficient_permissions" or "missing"
        """
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type


#: A /myself 200 vouches for the token this long. Short, because the point is
#: to notice an expired token within a watcher sweep or two; per process.
AUTH_CONFIRM_TTL_S = 300.0
_auth_confirmed_at: float | None = None


def mark_auth_confirmed() -> None:
    global _auth_confirmed_at
    _auth_confirmed_at = time.monotonic()


def clear_auth_confirmed() -> None:
    global _auth_confirmed_at
    _auth_confirmed_at = None


def auth_recently_confirmed() -> bool:
    return (_auth_confirmed_at is not None
            and time.monotonic() - _auth_confirmed_at < AUTH_CONFIRM_TTL_S)


def credentials_configured(url: str | None, username: str | None, token: str | None) -> bool:
    return bool((url or "").strip() and (username or "").strip() and (token or "").strip())


def safe_error_messages(response) -> list[str]:
    """Jira's ``errorMessages``, or [] for an empty / HTML / non-JSON body.

    A 401 from Atlassian's edge often has no body at all; ``response.json()``
    on it raises, and that exception must never decide what the error is.
    """
    try:
        data = response.json()
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    msgs = data.get("errorMessages")
    if isinstance(msgs, list):
        return [str(m) for m in msgs if m]
    msg = data.get("message")
    return [str(msg)] if msg else []


def auth_failure_kind(status_code: int, response=None) -> str:
    """``expired`` | ``invalid`` | ``insufficient_permissions`` for a 401/403."""
    if status_code == 403:
        return "insufficient_permissions"
    text = " ".join(safe_error_messages(response)) if response is not None else ""
    return "expired" if "expired" in text.lower() else "invalid"


def auth_failure_message(status_code: int) -> str:
    return JIRA_403_MESSAGE if status_code == 403 else JIRA_401_MESSAGE


def login_failed_header(response) -> bool:
    """True when Jira says outright that it ignored our credentials."""
    reason = str(_headers_of(response).get(_SERAPH_HEADER) or "").upper()
    return any(flag in reason for flag in _SERAPH_FAILED)


def looks_authenticated(response) -> bool:
    return bool(_headers_of(response).get(AUTHENTICATED_HEADER))


def _headers_of(response):
    headers = getattr(response, "headers", None)
    return headers if hasattr(headers, "get") else {}


def require_authenticated_sync(client, response) -> None:
    """``JiraClient._ensure_authenticated`` for scripts on a sync
    ``httpx.Client`` whose ``base_url`` is the Jira site (impact metrics).

    Raises JiraAuthError on 401/403, on an anonymous 200, or when /myself
    refuses the token; otherwise returns and the result stands.
    """
    code = response.status_code
    if code in (401, 403):
        raise JiraAuthError(auth_failure_message(code), status_code=code,
                            error_type=auth_failure_kind(code, response))
    if code >= 300 and code != 404:
        return
    if looks_authenticated(response):
        mark_auth_confirmed()
        return
    if login_failed_header(response):
        raise JiraAuthError(JIRA_ANONYMOUS_MESSAGE, status_code=401)
    if auth_recently_confirmed():
        return
    me = client.get("/rest/api/3/myself")
    if me.status_code in (401, 403):
        clear_auth_confirmed()
        raise JiraAuthError(
            JIRA_ANONYMOUS_MESSAGE if me.status_code == 401 else JIRA_403_MESSAGE,
            status_code=me.status_code, error_type=auth_failure_kind(me.status_code, me))
    if me.status_code == 200:
        mark_auth_confirmed()
