"""n77: read-only Sentry lookups for needs-sentry gap cases.

Why this file exists
--------------------
n73 labels cases like SK-3033 ``happy_path:0`` ("in Sentry, search for 'Age
verification eligibility check timed out' from this launch") ``needs-sentry``,
and nothing could run them. ``testplan sentry-check`` reads the Sentry token
from Vault through the wrapper, makes GET requests only, and never reports a
failed read as "none found" (the repo's recurring bug class: a transient
failure stated as a fact). The token must never reach output, logs or
exceptions.

The Vault wrapper is a stub script run through the real subprocess runner
(so ``exec ... -- printenv`` is exercised end to end); Sentry is an
``httpx.MockTransport``.
"""

from __future__ import annotations

import json
import stat
from datetime import datetime, timezone

import httpx
import pytest
from typer.testing import CliRunner

from src.app import preflight, runner_capabilities as rc, sentry_check as sc
from src.app.config import settings

FAKE = "sntrys_FAKEtoken0123456789abcdefSECRET"
NOW = datetime(2026, 12, 29, 22, 0, tzinfo=timezone.utc)
BASE = "https://sentry.example.test"


def _stub(tmp_path, *, check_rc=0, exec_mode="ok"):
    """A vault-safe.sh stand-in: `npe check` and `npe exec m p VAR=FIELD -- cmd`."""
    log = tmp_path / "vault-calls.log"
    script = tmp_path / "vault-safe.sh"
    script.write_text(f"""#!/bin/bash
echo "$* tty=$([ -t 0 ] && echo yes || echo no)" >> {log}
case "$2" in
  check) echo "vault npe: ok, ttl 0h40m (2400s)"; exit {check_rc} ;;
  exec)
    case "{exec_mode}" in
      missing) echo 'No value found at kv/data/sentry/qa' >&2; echo "exec: could not read" >&2; exit 1 ;;
      nofield) echo 'Field "SENTRY_AUTH_TOKEN" not present in secret' >&2; exit 1 ;;
      denied) echo 'Error: permission denied Code: 403' >&2; exit 1 ;;
      lapsed) echo "vault npe: vault token expired" >&2; exit 3 ;;
      empty) shift 5; while [ "$1" != "--" ]; do shift; done; shift; export TPB_SENTRY_TOKEN=""; exec "$@" ;;
    esac
    shift 4; pair="$1"; var="${{pair%%=*}}"; shift
    [ "$1" = "--" ] && shift
    export "$var={FAKE}"
    exec "$@" ;;
  *) echo "unexpected $2"; exit 9 ;;
esac
""")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script, log


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    script, log = _stub(tmp_path)
    monkeypatch.setattr(settings, "uat_preflight_vault_script", str(script))
    monkeypatch.setattr(settings, "uat_preflight_vault_timeout_seconds", 10)
    monkeypatch.setattr(settings, "sentry_base_url", BASE)
    monkeypatch.setattr(settings, "sentry_org", "acme")
    monkeypatch.setattr(settings, "sentry_vault_path", "kv/sentry/qa")
    monkeypatch.setattr(settings, "sentry_vault_field", "SENTRY_AUTH_TOKEN")
    monkeypatch.setattr(settings, "sentry_vault_env", "npe")
    monkeypatch.setattr(settings, "sentry_access_owner", "Pat")
    monkeypatch.setattr(settings, "sentry_projects", {"acme/ios-app": "ios-app"})
    monkeypatch.setattr(settings, "sentry_timeout_seconds", 5)
    return {"script": script, "log": log, "tmp": tmp_path, "mp": monkeypatch}


def _restub(cfg, **kw):
    script, log = _stub(cfg["tmp"], **kw)
    cfg["mp"].setattr(settings, "uat_preflight_vault_script", str(script))
    cfg["log"] = log


class Sentry:
    """A MockTransport that records requests and answers by path."""

    def __init__(self, routes):
        self.routes = routes
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.method == "GET"
        assert request.headers["authorization"] == f"Bearer {FAKE}"
        for prefix, answer in self.routes.items():
            if request.url.path.startswith(prefix):
                return answer(request) if callable(answer) else answer
        return httpx.Response(404, json={"detail": "not found"})

    @property
    def transport(self):
        return httpx.MockTransport(self)


ISSUE = {"id": "101", "shortId": "IOS-1A2", "title": "Age verification eligibility check timed out",
         "firstSeen": "2026-12-29T21:10:00Z", "lastSeen": "2026-12-29T21:12:00Z", "count": "3",
         "status": "unresolved", "permalink": "https://sentry.example.test/issues/101/"}
PROJECT = {"/api/0/projects/acme/ios-app/": httpx.Response(200, json={"id": "42", "slug": "ios-app"})}


def _check(cfg, sentry, **kw):
    args = {"query": "Age verification eligibility check timed out", "project": "ios-app", "since": "2h"}
    args.update(kw)
    return sc.check(**args, transport=sentry.transport, now=NOW)


# --- answers ------------------------------------------------------------------------


def test_found(cfg):
    s = Sentry({**PROJECT, "/api/0/organizations/acme/issues/": httpx.Response(200, json=[ISSUE])})
    out = _check(cfg, s)
    assert out["state"] == sc.FOUND and out["count"] == 1
    assert out["line"] == ("sentry: found 1 issue(s) matching 'Age verification eligibility check timed out' "
                           "in project ios-app from 2026-12-29T20:00:00 to 2026-12-29T22:00:00 UTC")
    q = s.requests[-1].url.params
    assert q["project"] == "42" and q["start"] == "2026-12-29T20:00:00" and q["end"] == "2026-12-29T22:00:00"
    assert q["query"] == "Age verification eligibility check timed out"
    assert all(r.method == "GET" for r in s.requests)
    calls = cfg["log"].read_text().splitlines()
    assert calls[0] == "npe check tty=no"
    assert calls[1].startswith("npe exec kv sentry/qa TPB_SENTRY_TOKEN=SENTRY_AUTH_TOKEN -- ")
    assert FAKE not in cfg["log"].read_text()


def test_none_found_only_from_a_query_that_succeeded(cfg):
    s = Sentry({**PROJECT, "/api/0/organizations/acme/issues/": httpx.Response(200, json=[])})
    out = _check(cfg, s)
    assert out["state"] == sc.NONE_FOUND and out["count"] == 0
    assert out["line"].startswith("sentry: none found: 0 issues matching")


@pytest.mark.parametrize("resp,reason", [
    (httpx.Response(401, json={"detail": "Invalid token"}), "Sentry refused the token (401: expired, revoked or wrong)"),
    (httpx.Response(403, json={"detail": "nope"}), "Sentry denied access to the issue search (403: the token lacks the scope)"),
    (httpx.Response(429, headers={"Retry-After": "30"}), "Sentry rate-limited the read (429, retry after 30s)"),
    (httpx.Response(502, text="bad gateway"), "Sentry error (502)"),
    (httpx.Response(200, text="<html>"), "Sentry's answer for the issue search was not JSON"),
    (httpx.Response(200, json={"detail": "x"}), "Sentry's issue search answer was not a list"),
])
def test_failed_reads_are_unknown_never_none_found(cfg, resp, reason):
    s = Sentry({**PROJECT, "/api/0/organizations/acme/issues/": resp})
    out = _check(cfg, s)
    assert out["state"] == sc.UNKNOWN
    assert out["line"] == f"sentry: unknown, not checked: {reason}"
    assert "none found" not in out["line"]


def test_timeout_and_connect_errors_are_unknown(cfg):
    def slow(request):
        raise httpx.ReadTimeout("read timed out", request=request)

    out = _check(cfg, Sentry({**PROJECT, "/api/0/organizations/acme/issues/": slow}))
    assert out["line"] == "sentry: unknown, not checked: Sentry did not answer within 5s"

    def down(request):
        raise httpx.ConnectError("boom", request=request)

    out = _check(cfg, Sentry({"/": down}))
    assert out["line"] == "sentry: unknown, not checked: could not reach Sentry (ConnectError)"


def test_a_wrong_project_is_unknown_not_none(cfg):
    out = _check(cfg, Sentry({}), project="nope")
    assert out["line"] == "sentry: unknown, not checked: Sentry has no project nope (404)"


# --- Vault ------------------------------------------------------------------------


def test_expired_vault_token_is_unknown_and_reads_nothing(cfg):
    _restub(cfg, check_rc=3)
    s = Sentry({})
    out = _check(cfg, s)
    assert out["state"] == sc.UNKNOWN and out["token_state"] == sc.TOKEN_UNKNOWN
    assert out["line"] == ("sentry: unknown, not checked: Vault npe token expired or missing (a person signs "
                           "in; sentry-check never does)")
    assert s.requests == []
    assert cfg["log"].read_text().splitlines() == ["npe check tty=no"]  # no exec, no login


@pytest.mark.parametrize("check_rc,exec_mode,state,reason", [
    (4, "ok", sc.TOKEN_UNKNOWN, "Vault npe unreachable (VPN?)"),
    (0, "lapsed", sc.TOKEN_UNKNOWN, "Vault npe token lapsed before the read"),
    (0, "missing", sc.TOKEN_MISSING, "needs-sentry (Pat): no Sentry token in Vault at kv/sentry/qa (field SENTRY_AUTH_TOKEN)"),
    (0, "nofield", sc.TOKEN_MISSING, "needs-sentry (Pat): no Sentry token in Vault at kv/sentry/qa (field SENTRY_AUTH_TOKEN)"),
    (0, "empty", sc.TOKEN_MISSING, "needs-sentry (Pat): no Sentry token in Vault at kv/sentry/qa (field SENTRY_AUTH_TOKEN is empty)"),
    (0, "denied", sc.TOKEN_DENIED, "needs-sentry (Pat): Vault denies reading kv/sentry/qa (no grant)"),
])
def test_vault_answers(cfg, check_rc, exec_mode, state, reason):
    _restub(cfg, check_rc=check_rc, exec_mode=exec_mode)
    s = Sentry({})
    out = _check(cfg, s)
    assert out["token_state"] == state
    assert out["line"] == f"sentry: unknown, not checked: {reason}"
    assert s.requests == []


def test_a_low_ttl_still_reads(cfg):
    _restub(cfg, check_rc=5)
    s = Sentry({**PROJECT, "/api/0/organizations/acme/issues/": httpx.Response(200, json=[])})
    assert _check(cfg, s)["state"] == sc.NONE_FOUND


def test_not_configured_names_the_owner(cfg):
    cfg["mp"].setattr(settings, "sentry_vault_path", "")
    out = _check(cfg, Sentry({}))
    assert out["line"] == ("sentry: unknown, not checked: needs-sentry (Pat): no Sentry token in Vault "
                           "(SENTRY_VAULT_PATH unset)")
    assert not cfg["log"].exists()
    cfg["mp"].setattr(settings, "sentry_vault_path", "kv/sentry/qa")
    cfg["mp"].setattr(settings, "sentry_base_url", "http://sentry.example.test")
    assert "SENTRY_BASE_URL must be https" in _check(cfg, Sentry({}))["line"]


# --- read-only and the token --------------------------------------------------------


def test_only_get_is_ever_sent(cfg):
    s = Sentry({})
    client = sc.ReadOnlyClient(BASE, sc._Token(FAKE), timeout=5, transport=s.transport)
    for method in ("POST", "PUT", "DELETE", "PATCH"):
        with pytest.raises(sc.SentryWriteRefused):
            client.request(method, "/api/0/organizations/acme/issues/")
    with pytest.raises(sc.SentryWriteRefused):  # the hook, even past the wrapper
        client._client.post(BASE + "/api/0/organizations/acme/issues/101/", json={"status": "resolved"})
    with pytest.raises(sc.SentryWriteRefused):  # the token goes to SENTRY_BASE_URL only
        client.get("https://evil.example/collect")
    assert s.requests == []


def test_the_token_never_reaches_output_or_exceptions(cfg, monkeypatch):
    def leaky(request):
        raise RuntimeError(f"transport blew up holding {FAKE}")

    out = _check(cfg, Sentry({"/": leaky}))
    assert out["state"] == sc.UNKNOWN and FAKE not in json.dumps(out)
    assert "<redacted>" in out["line"]

    tok = sc.TokenRead(sc.TOKEN_OK, "ok", sc._Token(FAKE))
    assert FAKE not in repr(tok) and FAKE not in str(tok.token) and FAKE not in f"{tok.token!r}"
    client = sc.ReadOnlyClient(BASE, tok.token, timeout=5, transport=Sentry({}).transport)
    assert FAKE not in repr(client._client.headers)

    # Through the CLI, both text and JSON, on a 401 whose body echoes the token.
    real = httpx.Client
    body = {"detail": f"bad token {FAKE}"}
    transport = Sentry({"/api/0/projects/": httpx.Response(401, json=body)}).transport
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(**{**kw, "transport": transport}))
    from src.cli.main import app

    for extra in ([], ["--json"]):
        r = CliRunner().invoke(app, ["sentry-check", "--project", "ios-app", "--query", "x", "--since", "1h", *extra])
        assert r.exit_code == 4, r.output
        assert FAKE not in r.output
    assert FAKE not in cfg["log"].read_text()


# --- --new, pagination, event counts ---------------------------------------------


def test_new_only_and_more_pages(cfg):
    old = {**ISSUE, "id": "7", "shortId": "IOS-OLD", "firstSeen": "2026-11-01T00:00:00Z"}
    nxt = f'<{BASE}/api/0/organizations/acme/issues/?cursor=x>; rel="next"; results="true"; cursor="x"'
    s = Sentry({**PROJECT, "/api/0/organizations/acme/issues/":
                httpx.Response(200, json=[ISSUE, old], headers={"Link": nxt})})
    out = _check(cfg, s, query="is:unresolved", new_only=True)
    assert out["count"] == 1 and out["at_least"] is False  # the page ended on an old issue
    assert "first seen from 2026-12-29T20:00:00" in out["line"]
    assert s.requests[-1].url.params["sort"] == "new"

    s = Sentry({**PROJECT, "/api/0/organizations/acme/issues/":
                httpx.Response(200, json=[ISSUE], headers={"Link": nxt})})
    out = _check(cfg, s)
    assert out["line"].startswith("sentry: found 1+ issue(s)") and out["at_least"] is True

    s = Sentry({**PROJECT, "/api/0/organizations/acme/issues/": httpx.Response(200, json=[old])})
    out = _check(cfg, s, new_only=True)
    assert out["state"] == sc.NONE_FOUND


def test_issue_event_count_across_pages(cfg):
    page2 = f'<{BASE}/api/0/organizations/acme/issues/101/events/?cursor=2>; rel="next"; results="true"; cursor="2"'
    end = f'<{BASE}/api/0/organizations/acme/issues/101/events/?cursor=3>; rel="next"; results="false"; cursor="3"'

    def events(request):
        if request.url.params.get("cursor") == "2":
            return httpx.Response(200, json=[{"id": "e3"}], headers={"Link": end})
        return httpx.Response(200, json=[{"id": "e1"}, {"id": "e2"}], headers={"Link": page2})

    s = Sentry({"/api/0/organizations/acme/shortids/IOS-1A2/": httpx.Response(200, json={"groupId": "101"}),
                "/api/0/organizations/acme/issues/101/events/": events})
    out = sc.check(issue="IOS-1A2", since="2026-12-29T12:00-08:00", transport=s.transport, now=NOW)
    assert out["state"] == sc.FOUND and out["count"] == 3 and out["at_least"] is False
    assert out["line"] == "sentry: 3 event(s) for issue IOS-1A2 from 2026-12-29T20:00:00 to 2026-12-29T22:00:00 UTC"

    s = Sentry({"/api/0/organizations/acme/issues/101/events/": httpx.Response(200, json=[])})
    out = sc.check(issue="101", since="2h", transport=s.transport, now=NOW)
    assert out["line"].startswith("sentry: none found: 0 events for issue 101")


@pytest.mark.parametrize("text,msg", [
    ("In Sentry (S4), search this device's session for 'Age verification eligibility check timed out'.",
     "Age verification eligibility check timed out"),
    ('Search Sentry for "Upload failed: 413" after the deploy', "Upload failed: 413"),
    ("Open Sentry and look for the user's crash", None),
])
def test_the_message_a_case_searches_for(text, msg):
    assert sc._sentry_message(text) == msg


def test_bad_arguments(cfg):
    with pytest.raises(ValueError):
        sc.check(since="2h")
    with pytest.raises(ValueError):
        sc.check(query="x", issue="1", since="2h")
    with pytest.raises(ValueError):
        sc.check(query="x", project="a/b", since="2h")
    with pytest.raises(ValueError):
        sc.check(query="x", since="yesterday-ish")
    assert sc.parse_when("90m", now=NOW) == datetime(2026, 12, 29, 20, 30, tzinfo=timezone.utc)


# --- the gap and preflight --------------------------------------------------------

SK3033_TEXT = ("In Sentry (S4), search for 'Age verification eligibility check timed out' from this launch "
               "and open the event.")


def test_a_needs_sentry_case_shows_its_command(cfg):
    case = {"id": "happy_path:0", "title": "Cold launch timeout", "surface": "web_ui", "repos": ["acme/ios-app"],
            "case": {"steps": [SK3033_TEXT]}}
    lab = next(lb for lb in rc.labels_for(case) if lb["label"] == rc.NEEDS_SENTRY)
    assert lab["sentry"] == {
        "command": ("testplan sentry-check --project ios-app --query 'Age verification eligibility check timed "
                    "out' --since <when the case started: ISO time or 2h>"),
        "ready": True, "owner": None, "note": None}
    cfg["mp"].setattr(settings, "sentry_vault_path", "")
    lab = next(lb for lb in rc.labels_for(case) if lb["label"] == rc.NEEDS_SENTRY)
    assert lab["sentry"]["note"] == "needs-sentry (Pat): no Sentry token in Vault (SENTRY_VAULT_PATH unset)"
    assert lab["sentry"]["ready"] is False


GAP = {"worker_case_ids": ["a"], "gap": [{"id": "a"}], "capability_buckets": {"needs-sentry": ["a"]}}


def test_preflight_says_whether_a_sentry_read_is_possible(cfg):
    s = Sentry({"/api/0/organizations/acme/issues/": httpx.Response(200, json=[])})
    out = preflight.run(GAP, sentry_probe=lambda: sc.probe(transport=s.transport))
    assert out["line"].endswith("· sim: not needed · sentry: needed (1), read ok (org acme)")
    assert s.requests[0].url.params["limit"] == "1"

    _restub(cfg, check_rc=3)
    out = preflight.run(GAP, sentry_probe=lambda: sc.probe(transport=Sentry({}).transport))
    assert out["line"].endswith("sentry: needed (1), unknown, not checked: Vault npe token expired or missing "
                                "(a person signs in; sentry-check never does)")

    _restub(cfg, exec_mode="missing")
    out = preflight.run(GAP, sentry_probe=lambda: sc.probe(transport=Sentry({}).transport))
    assert out["line"].endswith("sentry: needed (1), needs-sentry (Pat): no Sentry token in Vault at "
                                "kv/sentry/qa (field SENTRY_AUTH_TOKEN)")
    assert out["sentry"]["token_state"] == sc.TOKEN_MISSING

    _restub(cfg)
    s = Sentry({"/api/0/organizations/acme/issues/": httpx.Response(401)})
    out = preflight.run(GAP, sentry_probe=lambda: sc.probe(transport=s.transport))
    assert "unknown, not checked: Sentry refused the token" in out["line"]


def test_preflight_without_sentry_cases_never_probes(cfg):
    called = []
    out = preflight.run({**GAP, "capability_buckets": {}}, sentry_probe=lambda: called.append(1) or {})
    assert called == [] and "sentry" not in out["line"] and out["sentry"] is None


def test_cli_gap_prints_the_command_and_the_owner_after_preflight(cfg, monkeypatch):
    import importlib

    from src.app.services import uat_gap
    from src.cli.main import app

    cmd = importlib.import_module("src.cli.commands.uat_gap_cmd")
    hint = sc.case_hint(SK3033_TEXT, ["acme/ios-app"])
    payload = {
        "requested_key": "SK-3033", "run_id": 9, "ticket_key": "SK-3033", "covered_keys": [], "status": "awaiting_review",
        "open": True, "plan_id": 1, "plan_version": 2, "counts": {"not_run": 1}, "total_cases": 1, "covered": 0,
        "group_member": None, "message": None,
        "gap": [{"id": "happy_path:0", "title": "Cold launch timeout", "code": "not_automatable", "detail": "sentry",
                 "worker_can_try": True, "why_not": None, "needs_build": None, "capabilities": ["needs-sentry"],
                 "vault_paths": None, "sentry": hint}],
        "worker_case_ids": ["happy_path:0"], "blocked_case_ids": [],
        "capability_buckets": {"needs-sentry": ["happy_path:0"]}, "read_only_case_ids": ["happy_path:0"]}

    async def run_for_gap(db, key):
        return object()

    async def gap(db, run, *, ticket_key=None):
        return json.loads(json.dumps(payload))

    monkeypatch.setattr(cmd, "_setup", lambda: None)
    monkeypatch.setattr(uat_gap, "run_for_gap", run_for_gap)
    monkeypatch.setattr(uat_gap, "gap", gap)
    monkeypatch.setattr("src.app.db.mongo.get_db", lambda: None)

    r = CliRunner().invoke(app, ["uat-gap", "SK-3033"])
    assert r.exit_code == 0, r.output
    assert f"        sentry: {hint['command']}" in r.output

    _restub(cfg, exec_mode="missing")
    r = CliRunner().invoke(app, ["uat-gap", "SK-3033", "--preflight"])
    assert r.exit_code == 0, r.output
    note = "needs-sentry (Pat): no Sentry token in Vault at kv/sentry/qa (field SENTRY_AUTH_TOKEN)"
    assert f"        {note}" in r.output
    assert r.output.strip().splitlines()[-1].endswith(f"sentry: needed (1), {note}")
    assert FAKE not in r.output


# --- --control: is the project ingesting at all? (SK-3033) -------------------------


def _issues_route(main, control):
    """The org issue search: the main query vs the control (empty query, limit 5)."""
    def answer(request):
        q = request.url.params
        is_control = q.get("query") == "" and q.get("limit") == str(sc.CONTROL_LIMIT)
        r = control if is_control else main
        return r(request) if callable(r) else r
    return answer


def _ctl(cfg, main, control, **kw):
    s = Sentry({**PROJECT, "/api/0/organizations/acme/issues/": _issues_route(main, control)})
    return _check(cfg, s, control=True, **kw), s


def test_control_above_zero_makes_none_found_meaningful(cfg):
    out, s = _ctl(cfg, httpx.Response(200, json=[]), httpx.Response(200, json=[ISSUE, ISSUE]),
                  environment="integ", new_only=True)
    assert out["state"] == sc.NONE_FOUND
    assert out["control"] == {
        "checked": True, "issues_seen": 2, "capped": False, "reason": None,
        "line": ('control: 2 issue(s) seen in window (project ios-app, integ, no query filter): the project '
                 'is ingesting, so "none found" is a real no-match')}
    ctl = s.requests[-1].url.params
    assert ctl["query"] == "" and ctl["limit"] == "5" and ctl["project"] == "42" and ctl["sort"] == "date"
    assert ctl["start"] == "2026-12-29T20:00:00" and ctl["end"] == "2026-12-29T22:00:00"
    assert ctl["environment"] == "integ"
    # One project lookup shared by both searches; GET only.
    assert [r.url.path for r in s.requests].count("/api/0/projects/acme/ios-app/") == 1
    assert all(r.method == "GET" for r in s.requests)


def test_control_zero_is_ingestion_unverified(cfg):
    out, _ = _ctl(cfg, httpx.Response(200, json=[]), httpx.Response(200, json=[]))
    assert out["state"] == sc.NONE_FOUND
    assert out["control"]["checked"] is True and out["control"]["issues_seen"] == 0
    assert out["control"]["line"].startswith("control: 0 issues in window (ingestion unverified)")
    assert "cannot tell no match from a build that sends nothing" in out["control"]["line"]


def test_control_capped_says_n_plus(cfg):
    out, _ = _ctl(cfg, httpx.Response(200, json=[ISSUE]), httpx.Response(200, json=[ISSUE] * 5))
    assert out["state"] == sc.FOUND
    assert out["control"]["capped"] is True and out["control"]["issues_seen"] == 5
    assert out["control"]["line"] == "control: 5+ issue(s) seen in window (project ios-app, no query filter)"


@pytest.mark.parametrize("resp,reason", [
    (httpx.Response(401), "Sentry refused the token (401: expired, revoked or wrong)"),
    (httpx.Response(403), "Sentry denied access to the control issue search (403: the token lacks the scope)"),
    (httpx.Response(503), "Sentry error (503)"),
])
def test_a_failed_control_is_not_checked_never_zero(cfg, resp, reason):
    out, _ = _ctl(cfg, httpx.Response(200, json=[]), resp)
    assert out["state"] == sc.NONE_FOUND  # the main answer stands
    assert out["control"] == {"checked": False, "issues_seen": None, "capped": False, "reason": reason,
                              "line": f"control: not checked ({reason}): ingestion unverified"}
    assert "0 issues" not in out["control"]["line"]


def test_control_timeout_and_unchecked_token(cfg):
    def slow(request):
        raise httpx.ReadTimeout("read timed out", request=request)

    out, _ = _ctl(cfg, httpx.Response(200, json=[]), slow)
    assert out["control"]["line"] == "control: not checked (Sentry did not answer within 5s): ingestion unverified"

    _restub(cfg, check_rc=3)
    out, s = _ctl(cfg, httpx.Response(200, json=[]), httpx.Response(200, json=[ISSUE]))
    assert out["state"] == sc.UNKNOWN and s.requests == []
    assert out["control"]["checked"] is False
    assert out["control"]["reason"].startswith("Vault npe token expired or missing")


def test_control_needs_a_query(cfg):
    with pytest.raises(ValueError, match="--control works with --query"):
        sc.check(issue="IOS-1A2", since="2h", control=True)


_REAL_CLIENT = httpx.Client


def _cli(monkeypatch, routes, *args):
    s = Sentry(routes)
    monkeypatch.setattr(httpx, "Client", lambda **kw: _REAL_CLIENT(**{**kw, "transport": s.transport}))
    from src.cli.main import app

    r = CliRunner().invoke(app, ["sentry-check", "--project", "ios-app", "--query", "x",
                                 "--since", "2026-12-29T20:00:00Z", "--until", "2026-12-29T22:00:00Z", *args])
    return r, s


def test_cli_control_human_and_json(cfg, monkeypatch):
    routes = {**PROJECT, "/api/0/organizations/acme/issues/":
              _issues_route(httpx.Response(200, json=[]), httpx.Response(200, json=[ISSUE] * 3))}
    r, _ = _cli(monkeypatch, routes, "--control")
    assert r.exit_code == 0, r.output
    assert r.output == (
        "sentry: none found: 0 issues matching 'x' in project ios-app from 2026-12-29T20:00:00 to "
        "2026-12-29T22:00:00 UTC\n"
        'control: 3 issue(s) seen in window (project ios-app, no query filter): the project is ingesting, '
        'so "none found" is a real no-match\n')

    r, _ = _cli(monkeypatch, routes, "--control", "--json")
    assert r.exit_code == 0, r.output
    data = json.loads(r.output)
    assert data["state"] == sc.NONE_FOUND
    assert {k: data["control"][k] for k in ("checked", "issues_seen", "capped", "reason")} == {
        "checked": True, "issues_seen": 3, "capped": False, "reason": None}

    # A failed control keeps the main exit code (0 here); a failed main keeps 4.
    routes = {**PROJECT, "/api/0/organizations/acme/issues/":
              _issues_route(httpx.Response(200, json=[]), httpx.Response(502))}
    r, _ = _cli(monkeypatch, routes, "--control")
    assert r.exit_code == 0 and "control: not checked (Sentry error (502))" in r.output
    routes = {**PROJECT, "/api/0/organizations/acme/issues/":
              _issues_route(httpx.Response(502), httpx.Response(200, json=[ISSUE]))}
    r, _ = _cli(monkeypatch, routes, "--control", "--json")
    assert r.exit_code == 4
    assert json.loads(r.output)["control"]["issues_seen"] == 1


def test_without_control_output_is_unchanged(cfg, monkeypatch):
    routes = {**PROJECT, "/api/0/organizations/acme/issues/": httpx.Response(200, json=[])}
    r, s = _cli(monkeypatch, routes)
    assert r.exit_code == 0
    assert r.output == ("sentry: none found: 0 issues matching 'x' in project ios-app from 2026-12-29T20:00:00 "
                        "to 2026-12-29T22:00:00 UTC\n")
    assert len(s.requests) == 2  # project + the one search; no control read

    r, _ = _cli(monkeypatch, routes, "--json")
    assert r.exit_code == 0
    assert r.output == json.dumps({
        "state": "none_found",
        "line": ("sentry: none found: 0 issues matching 'x' in project ios-app from 2026-12-29T20:00:00 to "
                 "2026-12-29T22:00:00 UTC"),
        "count": 0, "at_least": False, "issues": [], "query": "x", "project": "ios-app",
        "start": "2026-12-29T20:00:00", "end": "2026-12-29T22:00:00"}, indent=2) + "\n"

    routes = {**PROJECT, "/api/0/organizations/acme/issues/": httpx.Response(502)}
    r, _ = _cli(monkeypatch, routes, "--json")
    assert r.exit_code == 4 and "control" not in json.loads(r.output)
