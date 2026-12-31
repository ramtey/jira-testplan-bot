"""Read-only Sentry lookups for needs-sentry gap cases (n77).

n73 labels a case ``needs-sentry`` when its own text (or a shared
precondition it cites) reads Sentry: "search Sentry for 'Age verification
eligibility check timed out' from this launch" (SK-3033), "no new Sentry
issue after the cold launch", "event count for issue Y since the deploy".
Nothing could run those. ``testplan sentry-check`` answers them:

* issues matching a Sentry search in a time window (``--query``,
  ``--project``, ``--since``/``--until``, ``--new`` for first seen in it);
* the event count of one issue in a time window (``--issue``).

**Token.** Read from Vault through the wrapper (``UAT_PREFLIGHT_VAULT_SCRIPT
<env> exec <mount> <path> VAR=FIELD -- printenv VAR``) with no terminal, so
it never opens a login. The value arrives on a pipe, lives in a
:class:`_Token` whose repr is redacted, is sent only in the Authorization
header to ``SENTRY_BASE_URL`` and is scrubbed from every reason text. It is
never printed, logged or stored.

**Read-only.** Every request goes through :class:`ReadOnlyClient`, which
refuses any method but GET before a request is built, and an httpx request
hook refuses one again before it is sent. Pagination follows ``Link`` only on
the same host.

**Honest answers** (the repo's recurring bug class is a transient failure
stated as a fact). Vault token expired, Vault unreachable, no token at the
path, Sentry 401/403/404/429/5xx, a timeout, an unparsed answer: the state is
``unknown`` and the line says "unknown, not checked: <reason>". Only a
successful query with no results is ``none_found``.

**Control** (``--control``). ``none_found`` alone cannot tell "no matching
error" from "this build sends nothing to Sentry" (SK-3033). With
``control=True`` one more GET asks for any issue (no query filter, limit
:data:`CONTROL_LIMIT`) in the same project, environment and window. A count
above 0 shows the project is ingesting, so "none found" is a real no-match; 0
leaves ingestion unverified; a failed control read is "not checked", never 0.
The control never changes ``state`` (or the CLI exit code).
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable
from urllib.parse import quote, urlsplit

import httpx

from .config import settings

FOUND = "found"
NONE_FOUND = "none_found"
UNKNOWN = "unknown"

#: Token states from Vault: ok, or why there is none.
TOKEN_OK = "ok"
TOKEN_NOT_CONFIGURED = "not_configured"  # org / path / wrapper unset
TOKEN_MISSING = "missing"                # Vault answered: nothing at the path or field
TOKEN_DENIED = "denied"                  # Vault answered: no grant on the path
TOKEN_UNKNOWN = "unknown"                # expired, unreachable, timed out, odd answer
#: States a person has to fix (get a token into Vault, or a grant): the gap names the owner.
OWNER_STATES = frozenset({TOKEN_NOT_CONFIGURED, TOKEN_MISSING, TOKEN_DENIED})

ISSUES_PAGE = 100
CONTROL_LIMIT = 5
MAX_EVENT_PAGES = 10
_ENV_VAR = "TPB_SENTRY_TOKEN"
_PATH_OK = re.compile(r"^[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+$")
_FIELD_OK = re.compile(r"^[A-Za-z0-9_.-]+$")
_SLUG_OK = re.compile(r"^[A-Za-z0-9_.-]+$")
_ISSUE_OK = re.compile(r"^(?:\d+|[A-Za-z0-9][A-Za-z0-9_-]*-[A-Za-z0-9]+)$")
_TOKEN_OK = re.compile(r"^[\x21-\x7e]+$")  # printable, no spaces or newlines (no header injection)
_REL_RE = re.compile(r"^(\d+)\s*([mhdw])$", re.I)
_REL_UNITS = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}

# (argv, timeout) -> (exit code or None on timeout/launch failure, stdout, stderr or why)
Runner = Callable[[list[str], int], tuple["int | None", str, str]]


class SentryWriteRefused(RuntimeError):
    """A non-GET request was attempted. sentry-check only reads."""


class _Token:
    """The Sentry token, in memory only. Its repr and str never show it."""

    __slots__ = ("_value",)

    def __init__(self, value: str):
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "<sentry token: redacted>"

    __str__ = __repr__

    def __reduce__(self):  # never pickled into a store or a cache
        raise TypeError("the Sentry token is not serialisable")


@dataclass
class TokenRead:
    state: str
    reason: str
    token: _Token | None = field(default=None, repr=False)


def redact(text: Any, token: _Token | str | None) -> str:
    """``text`` with the token (if any) replaced by ``<redacted>``."""
    s = str(text)
    raw = token.reveal() if isinstance(token, _Token) else token
    if raw:
        s = s.replace(raw, "<redacted>")
    return s


# --- configuration ------------------------------------------------------------------


def vault_script() -> str:
    return os.path.expanduser((settings.uat_preflight_vault_script or "").strip())


def owner() -> str:
    return (settings.sentry_access_owner or "").strip() or "whoever owns Sentry access"


def config_problem() -> str | None:
    """Why no Sentry read can be tried at all, or None."""
    org = (settings.sentry_org or "").strip()
    path = (settings.sentry_vault_path or "").strip()
    if not path:
        return "no Sentry token in Vault (SENTRY_VAULT_PATH unset)"
    if not _PATH_OK.match(path) or ".." in path:
        return f"SENTRY_VAULT_PATH {path!r} is not <mount>/<path>"
    if not _FIELD_OK.match(settings.sentry_vault_field or ""):
        return "SENTRY_VAULT_FIELD is not a field name"
    if (settings.sentry_vault_env or "") not in ("npe", "prod"):
        return "SENTRY_VAULT_ENV must be npe or prod"
    if not org:
        return "SENTRY_ORG unset"
    if not _SLUG_OK.match(org):
        return f"SENTRY_ORG {org!r} is not a slug"
    script = vault_script()
    if not script:
        return "UAT_PREFLIGHT_VAULT_SCRIPT unset (the Vault wrapper reads the token)"
    if not os.path.isfile(script):
        return "UAT_PREFLIGHT_VAULT_SCRIPT names no file"
    base = urlsplit(settings.sentry_base_url or "")
    local = base.hostname in ("localhost", "127.0.0.1")
    if base.scheme != "https" and not (base.scheme == "http" and local):
        return "SENTRY_BASE_URL must be https (the token is never sent in the clear)"
    return None


# --- Vault ------------------------------------------------------------------------


def _run(argv: list[str], timeout: int) -> tuple[int | None, str, str]:
    """Run the wrapper with no terminal (so it can never open a login). Never raises."""
    env = {**os.environ, "VAULT_CHECK_TIMEOUT": str(max(3, min(10, timeout - 5)))}
    env.pop(_ENV_VAR, None)
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return None, "", f"timed out after {timeout}s"
    except OSError as e:
        return None, "", f"could not start ({type(e).__name__})"
    return p.returncode, p.stdout or "", p.stderr or ""


def read_token(*, runner: Runner | None = None) -> TokenRead:
    """The Sentry token from Vault, or why there is none. Never raises, never logs in."""
    problem = config_problem()
    if problem:
        return TokenRead(TOKEN_NOT_CONFIGURED, problem)
    run = runner or _run
    env, path, fld = settings.sentry_vault_env, settings.sentry_vault_path.strip(), settings.sentry_vault_field
    timeout = max(5, settings.uat_preflight_vault_timeout_seconds)
    rc, _out, why = run([vault_script(), env, "check"], timeout)
    if rc == 3:
        return TokenRead(TOKEN_UNKNOWN, f"Vault {env} token expired or missing (a person signs in; "
                                        "sentry-check never does)")
    if rc == 4:
        return TokenRead(TOKEN_UNKNOWN, f"Vault {env} unreachable (VPN?)")
    if rc is None:
        return TokenRead(TOKEN_UNKNOWN, f"Vault {env} check {why}")
    if rc not in (0, 5):  # 5 = TTL under 5 min: still good for one read
        return TokenRead(TOKEN_UNKNOWN, f"Vault {env} check exited {rc}")
    mount, _, rest = path.partition("/")
    printenv = shutil.which("printenv") or "/usr/bin/printenv"
    rc, out, err = run([vault_script(), env, "exec", mount, rest, f"{_ENV_VAR}={fld}", "--",
                        printenv, _ENV_VAR], timeout)
    if rc == 0:
        value = out[:-1] if out.endswith("\n") else out
        out = ""
        if not value:
            return TokenRead(TOKEN_MISSING, f"no Sentry token in Vault at {path} (field {fld} is empty)")
        if not _TOKEN_OK.match(value):
            return TokenRead(TOKEN_UNKNOWN, f"the value at {path} (field {fld}) is not a token")
        return TokenRead(TOKEN_OK, f"token read from Vault {env} {path}", _Token(value))
    # Classify the wrapper's stderr; never echo it (or stdout) back.
    low = (err or "").lower()
    if rc is None:
        return TokenRead(TOKEN_UNKNOWN, f"Vault read {err}")
    if rc == 3:
        return TokenRead(TOKEN_UNKNOWN, f"Vault {env} token lapsed before the read")
    if "no value found" in low or "not present in secret" in low:
        return TokenRead(TOKEN_MISSING, f"no Sentry token in Vault at {path} (field {fld})")
    if "permission denied" in low or "code: 403" in low:
        return TokenRead(TOKEN_DENIED, f"Vault denies reading {path} (no grant)")
    return TokenRead(TOKEN_UNKNOWN, f"Vault read of {path} exited {rc}")


# --- HTTP (GET only) ----------------------------------------------------------------


def _refuse_non_get(request: httpx.Request) -> None:
    if request.method != "GET":
        raise SentryWriteRefused(f"sentry-check only reads; refused {request.method}")


class ReadOnlyClient:
    """GET-only access to one Sentry host. Any other method raises before it is sent."""

    def __init__(self, base_url: str, token: _Token, *, timeout: float,
                 transport: httpx.BaseTransport | None = None):
        self.base = base_url.rstrip("/")
        self.host = urlsplit(self.base).netloc
        self.token = token
        self._client = httpx.Client(
            timeout=timeout, transport=transport, follow_redirects=False,
            headers={"Authorization": f"Bearer {token.reveal()}", "Accept": "application/json"},
            event_hooks={"request": [_refuse_non_get]})

    def request(self, method: str, url: str, **kw) -> httpx.Response:
        if method.upper() != "GET":
            raise SentryWriteRefused(f"sentry-check only reads; refused {method.upper()}")
        if url.startswith("/"):
            url = self.base + url
        if urlsplit(url).netloc != self.host:
            raise SentryWriteRefused("sentry-check sends the token only to SENTRY_BASE_URL")
        return self._client.request("GET", url, **kw)

    def get(self, url: str, **kw) -> httpx.Response:
        return self.request("GET", url, **kw)

    def close(self) -> None:
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class _Unknown(Exception):
    """A read that gave no answer; the message is the reason (already redacted)."""


def _status_reason(resp: httpx.Response, what: str) -> str:
    code = resp.status_code
    if code == 401:
        return "Sentry refused the token (401: expired, revoked or wrong)"
    if code == 403:
        return f"Sentry denied access to {what} (403: the token lacks the scope)"
    if code == 404:
        return f"Sentry has no {what} (404)"
    if code == 429:
        after = resp.headers.get("Retry-After")
        return "Sentry rate-limited the read (429" + (f", retry after {after}s" if after else "") + ")"
    if code >= 500:
        return f"Sentry error ({code})"
    return f"Sentry answered {code}"


def _get_json(client: ReadOnlyClient, url: str, what: str, params: dict | None = None) -> tuple[Any, httpx.Response]:
    try:
        resp = client.get(url, params=params)
    except SentryWriteRefused:
        raise
    except httpx.TimeoutException:
        raise _Unknown(f"Sentry did not answer within {settings.sentry_timeout_seconds}s") from None
    except httpx.HTTPError as e:
        raise _Unknown(f"could not reach Sentry ({type(e).__name__})") from None
    if resp.status_code != 200:
        raise _Unknown(_status_reason(resp, what))
    try:
        return resp.json(), resp
    except ValueError:
        raise _Unknown(f"Sentry's answer for {what} was not JSON") from None


def _next_url(resp: httpx.Response) -> str | None:
    nxt = resp.links.get("next") or {}
    if str(nxt.get("results", "")).lower() == "true" and nxt.get("url"):
        return nxt["url"]
    return None


# --- time window ------------------------------------------------------------------


def parse_when(value: str, *, now: datetime | None = None) -> datetime:
    """``2h``/``90m``/``7d``/``2w`` ago, or an ISO time (no offset = this machine's
    local time). Returns an aware UTC datetime; ValueError when unreadable."""
    now = now or datetime.now(timezone.utc)
    v = (value or "").strip()
    m = _REL_RE.match(v)
    if m:
        return now - timedelta(**{_REL_UNITS[m.group(2).lower()]: int(m.group(1))})
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError(f"{value!r} is not a time: use e.g. 2h, 90m, 7d or 2026-12-29T14:05-08:00") from None
    if dt.tzinfo is None:
        dt = dt.astimezone()  # local machine time
    return dt.astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _parse_ts(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


# --- the lookups --------------------------------------------------------------------


def _result(state: str, line: str, **kw) -> dict:
    return {"state": state, "line": line, **kw}


def _unknown(reason: str, **kw) -> dict:
    return _result(UNKNOWN, f"sentry: unknown, not checked: {reason}", reason=reason, **kw)


def _window_text(start: datetime, end: datetime) -> str:
    return f"from {_iso(start)} to {_iso(end)} UTC"


def _issue_row(raw: dict) -> dict:
    return {"id": raw.get("id"), "short_id": raw.get("shortId"), "title": raw.get("title"),
            "first_seen": raw.get("firstSeen"), "last_seen": raw.get("lastSeen"),
            "count": raw.get("count"), "status": raw.get("status"), "permalink": raw.get("permalink")}


def _project_id(client: ReadOnlyClient, org: str, project: str) -> str:
    """The numeric id of a project slug (one GET per client; the control reuses it)."""
    cache = client.__dict__.setdefault("_project_ids", {})
    if project not in cache:
        data, _ = _get_json(client, f"/api/0/projects/{quote(org)}/{quote(project)}/", f"project {project}")
        pid = data.get("id") if isinstance(data, dict) else None
        if not pid:
            raise _Unknown(f"Sentry's answer for project {project} had no id")
        cache[project] = pid
    return cache[project]


def search_issues(client: ReadOnlyClient, *, org: str, query: str, start: datetime, end: datetime,
                  project: str | None = None, environment: str | None = None,
                  new_only: bool = False) -> dict:
    scope = f"in project {project}" if project else "in all projects"
    what = (f"first seen {_window_text(start, end)}" if new_only else _window_text(start, end))
    desc = f"matching {query!r} {scope}" + (f" ({environment})" if environment else "") + f" {what}"
    params: dict[str, Any] = {"query": query, "start": _iso(start), "end": _iso(end),
                              "limit": ISSUES_PAGE, "sort": "new" if new_only else "date"}
    if environment:
        params["environment"] = environment
    if project:
        params["project"] = _project_id(client, org, project)
    data, resp = _get_json(client, f"/api/0/organizations/{quote(org)}/issues/", "the issue search", params)
    if not isinstance(data, list):
        raise _Unknown("Sentry's issue search answer was not a list")
    rows = [_issue_row(i) for i in data if isinstance(i, dict)]
    more = _next_url(resp) is not None
    if new_only:
        if any(_parse_ts(r["first_seen"]) is None for r in rows):
            raise _Unknown("an issue in Sentry's answer had no readable firstSeen")
        kept = [r for r in rows if _parse_ts(r["first_seen"]) >= start]
        # Sorted newest first: more pages can hold new issues only if this page ended on one.
        more = more and len(kept) == len(rows)
        rows = kept
    n = len(rows)
    if n == 0:
        return _result(NONE_FOUND, f"sentry: none found: 0 issues {desc}", count=0, at_least=False,
                       issues=[], query=query, project=project, start=_iso(start), end=_iso(end))
    plus = "+" if more else ""
    return _result(FOUND, f"sentry: found {n}{plus} issue(s) {desc}", count=n, at_least=more,
                   issues=rows, query=query, project=project, start=_iso(start), end=_iso(end))


def _control_not_checked(reason: str) -> dict:
    return {"checked": False, "issues_seen": None, "capped": False, "reason": reason,
            "line": f"control: not checked ({reason}): ingestion unverified"}


def control_issues(client: ReadOnlyClient, *, org: str, start: datetime, end: datetime,
                   project: str | None = None, environment: str | None = None,
                   main_state: str | None = None) -> dict:
    """Is the project sending anything at all? Any issue seen in the window, no query
    filter, at most :data:`CONTROL_LIMIT` rows. Never raises; a failed read is
    ``checked: False`` with the reason, never 0."""
    scope = f"project {project}" if project else "all projects"
    if environment:
        scope += f", {environment}"
    try:
        params: dict[str, Any] = {"query": "", "start": _iso(start), "end": _iso(end),
                                  "limit": CONTROL_LIMIT, "sort": "date"}
        if environment:
            params["environment"] = environment
        if project:
            params["project"] = _project_id(client, org, project)
        data, resp = _get_json(client, f"/api/0/organizations/{quote(org)}/issues/",
                               "the control issue search", params)
        if not isinstance(data, list):
            raise _Unknown("Sentry's control issue search answer was not a list")
    except _Unknown as e:
        return _control_not_checked(redact(e, client.token))
    except SentryWriteRefused:
        raise
    except Exception as e:  # noqa: BLE001 — never lose the main answer to the control
        return _control_not_checked(redact(f"unexpected {type(e).__name__}: {e}", client.token))
    n = sum(1 for i in data if isinstance(i, dict))
    capped = n >= CONTROL_LIMIT or _next_url(resp) is not None
    if n == 0:
        line = f"control: 0 issues in window (ingestion unverified): {scope} had no issues at all"
        if main_state == NONE_FOUND:
            line += ', so "none found" cannot tell no match from a build that sends nothing to Sentry'
        return {"checked": True, "issues_seen": 0, "capped": False, "reason": None, "line": line}
    line = f"control: {n}{'+' if capped else ''} issue(s) seen in window ({scope}, no query filter)"
    if main_state == NONE_FOUND:
        line += ': the project is ingesting, so "none found" is a real no-match'
    return {"checked": True, "issues_seen": n, "capped": capped, "reason": None, "line": line}


def issue_events(client: ReadOnlyClient, *, org: str, issue: str, start: datetime, end: datetime,
                 environment: str | None = None) -> dict:
    gid = issue
    if not issue.isdigit():
        data, _ = _get_json(client, f"/api/0/organizations/{quote(org)}/shortids/{quote(issue)}/",
                            f"issue {issue}")
        gid = str((data or {}).get("groupId") or "") if isinstance(data, dict) else ""
        if not gid:
            raise _Unknown(f"Sentry's answer for issue {issue} had no group id")
    params: dict[str, Any] = {"start": _iso(start), "end": _iso(end), "full": "false"}
    if environment:
        params["environment"] = environment
    url: str | None = f"/api/0/organizations/{quote(org)}/issues/{quote(gid)}/events/"
    n, pages, more = 0, 0, False
    while url and pages < MAX_EVENT_PAGES:
        data, resp = _get_json(client, url, f"issue {issue}'s events", params if pages == 0 else None)
        if not isinstance(data, list):
            raise _Unknown(f"Sentry's answer for issue {issue}'s events was not a list")
        n += len(data)
        pages += 1
        url = _next_url(resp)
        more = url is not None
    desc = f"for issue {issue}" + (f" ({environment})" if environment else "") + f" {_window_text(start, end)}"
    if n == 0:
        return _result(NONE_FOUND, f"sentry: none found: 0 events {desc}", count=0, at_least=False,
                       issue=issue, start=_iso(start), end=_iso(end))
    plus = "+" if more else ""
    return _result(FOUND, f"sentry: {n}{plus} event(s) {desc}", count=n, at_least=more, issue=issue,
                   start=_iso(start), end=_iso(end))


def check(*, query: str | None = None, issue: str | None = None, project: str | None = None,
          since: str = "24h", until: str | None = None, environment: str | None = None,
          new_only: bool = False, control: bool = False, runner: Runner | None = None,
          transport: httpx.BaseTransport | None = None, now: datetime | None = None) -> dict:
    """One read-only Sentry lookup. Never raises (bad arguments aside, which are
    ValueError before anything is read); every failure is ``unknown``.

    ``control=True`` (with ``query``) adds a ``control`` dict: one more GET for
    any issue in the same project and window (see :func:`control_issues`). It
    never changes ``state``. Without it the result is exactly as before."""
    if (query is None) == (issue is None):
        raise ValueError("give --query or --issue (one of them)")
    if control and issue is not None:
        raise ValueError("--control works with --query (it checks the project the search ran in)")
    if project is not None and not _SLUG_OK.match(project):
        raise ValueError(f"--project {project!r} is not a slug")
    if issue is not None and not _ISSUE_OK.match(issue):
        raise ValueError(f"--issue {issue!r} is not an issue id or short id (e.g. IOS-1A2)")
    now = now or datetime.now(timezone.utc)
    start = parse_when(since, now=now)
    end = parse_when(until, now=now) if until else now
    if start >= end:
        raise ValueError("--since must be before --until")
    tok = read_token(runner=runner)
    if tok.state != TOKEN_OK or tok.token is None:
        prefix = f"needs-sentry ({owner()}): " if tok.state in OWNER_STATES else ""
        out = _unknown(prefix + tok.reason, token_state=tok.state)
        if control:
            out["control"] = _control_not_checked(prefix + tok.reason)
        return out
    token = tok.token
    try:
        with ReadOnlyClient(settings.sentry_base_url, token, timeout=settings.sentry_timeout_seconds,
                            transport=transport) as client:
            org = settings.sentry_org.strip()
            if issue is not None:
                return issue_events(client, org=org, issue=issue, start=start, end=end,
                                    environment=environment)
            try:
                out = search_issues(client, org=org, query=query or "", start=start, end=end,
                                    project=project, environment=environment, new_only=new_only)
            except _Unknown as e:
                out = _unknown(redact(e, token), token_state=TOKEN_OK)
            if control:
                out["control"] = control_issues(client, org=org, start=start, end=end, project=project,
                                                environment=environment, main_state=out["state"])
            return out
    except _Unknown as e:
        return _unknown(redact(e, token), token_state=TOKEN_OK)
    except SentryWriteRefused:
        raise
    except Exception as e:  # noqa: BLE001 — an unexpected failure is still only "unknown"
        out = _unknown(redact(f"unexpected {type(e).__name__}: {e}", token), token_state=TOKEN_OK)
        if control and issue is None:
            out["control"] = _control_not_checked(out["reason"])
        return out
    finally:
        del token


def probe(*, runner: Runner | None = None, transport: httpx.BaseTransport | None = None) -> dict:
    """Is a Sentry read possible right now? ``{"state": ok|unknown, "token_state", "text"}``.

    Reads the token and makes one cheap GET (an issue search of the last hour,
    one row), so the token's scope is tested too."""
    tok = read_token(runner=runner)
    if tok.state != TOKEN_OK or tok.token is None:
        if tok.state in OWNER_STATES:
            return {"state": UNKNOWN, "token_state": tok.state,
                    "text": f"needs-sentry ({owner()}): {tok.reason}"}
        return {"state": UNKNOWN, "token_state": tok.state, "text": f"unknown, not checked: {tok.reason}"}
    token = tok.token
    try:
        with ReadOnlyClient(settings.sentry_base_url, token, timeout=settings.sentry_timeout_seconds,
                            transport=transport) as client:
            _get_json(client, f"/api/0/organizations/{quote(settings.sentry_org.strip())}/issues/",
                      "the issue search", {"query": "", "statsPeriod": "1h", "limit": 1})
        return {"state": "ok", "token_state": TOKEN_OK, "text": f"read ok (org {settings.sentry_org.strip()})"}
    except _Unknown as e:
        return {"state": UNKNOWN, "token_state": TOKEN_OK, "text": f"unknown, not checked: {redact(e, token)}"}
    except Exception as e:  # noqa: BLE001
        return {"state": UNKNOWN, "token_state": TOKEN_OK,
                "text": f"unknown, not checked: {redact(f'unexpected {type(e).__name__}: {e}', token)}"}
    finally:
        del token


# --- the command a gap case shows -------------------------------------------------

#: A quoted message: the opening quote starts a word (not the apostrophe in
#: "device's") and the closing one ends it.
_QUOTED_RE = re.compile(r"(?:^|(?<=[\s(\[:]))[\"'‘“]([^\"‘’“”\n]{6,160}?)[\"'’”](?=[\s.,;:)\]!?]|$)")


def _sentry_message(text: str) -> str | None:
    """The first quoted string on a line that mentions Sentry or a search, else anywhere."""
    lines = (text or "").splitlines()
    near = [ln for ln in lines if re.search(r"\bsentry\b|\bsearch\b", ln, re.I)]
    for ln in near + lines:
        m = _QUOTED_RE.search(ln)
        if m:
            return m.group(1).strip()
    return None


def command_for(text: str, repos: Iterable[str] = ()) -> str:
    """The ``testplan sentry-check`` command for a needs-sentry case, with the
    message the case searches for and the project its repo maps to; what the
    plan cannot know is a ``<placeholder>``."""
    msg = _sentry_message(text)
    project = next((settings.sentry_projects.get(r) for r in repos if settings.sentry_projects.get(r)), None)
    q = shlex.quote(msg) if msg else "'<message or Sentry search>'"
    p = shlex.quote(project) if project else "<sentry-project>"
    return f"testplan sentry-check --project {p} --query {q} --since <when the case started: ISO time or 2h>"


def case_hint(text: str, repos: Iterable[str] = ()) -> dict:
    """``{"command", "ready", "note"}`` for one needs-sentry gap case (config only, no I/O)."""
    cmd = command_for(text, repos)
    problem = config_problem()
    if problem:
        return {"command": cmd, "ready": False, "owner": owner(),
                "note": f"needs-sentry ({owner()}): {problem}"}
    return {"command": cmd, "ready": True, "owner": None, "note": None}
