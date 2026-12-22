"""authz-check guardrails (n38 phase 1).

The check must only ever read (GET/HEAD), only from named integ hosts on the
allow list (never prod, never anything else, no redirects followed), send one
request per route per role with no retry and under a total cap, need Ram's
one-day go token for the exact route set, use only the dedicated A/B tokens
from the Keychain (non-prod issuer, never a protected shared account), stop on
the kill switch, and never print or write a token, cookie, email or auth header.

No test sends a request to a real host: live-mode tests use an in-process
httpx MockTransport, and the end-to-end tests use the loopback mock server.
"""

from __future__ import annotations

import base64
import json
import stat
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from src.app import authz_check as ac
from src.app import security_exploratory as se
from src.app.services import progress_key
from src.cli.main import app

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "securitytests"))
import mock_authz_server  # noqa: E402

HOST = "integ-app.example.com"
ISSUER = "https://id-integ.example.com/oauth2/abc"
PROTECTED = [{"alias": "shared-agent", "fields": [], "identities": ["qa.shared-agent.login@corp.test"]},
             {"alias": "shared-broker", "fields": [], "identities": ["broker.shared@corp.test"]},
             {"alias": "TEAMX", "fields": [], "identities": ["00u-teamx-okta-sub"]}]


def jwt(**claims) -> str:
    def b64(d):
        return base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    base = {"iss": ISSUER, "exp": int(time.time()) + 3600}
    base.update(claims)
    return f"{b64({'alg': 'RS256'})}.{b64(base)}.c2lnbmF0dXJlLXZhbHVlLWZvci10ZXN0cw"


TOKEN_A = jwt(sub="sec-pair-a", email="sec.pair.a@corp.test")
TOKEN_B = jwt(sub="sec-pair-b", email="sec.pair.b@corp.test")


def route(i=1, **over) -> dict:
    r = {"id": f"route-{i}", "product": "one", "title": f"Route {i}", "method": "GET",
         "url": f"https://{HOST}/v1/things/{{b_object_id}}", "b_object_id": f"obj-{i}"}
    r.update(over)
    return r


def config(routes=None, **over) -> dict:
    c = {"allowed_hosts": [HOST], "products": {"one": {"display": "One", "token_issuers": [ISSUER],
                                                         "repos": ["org/one-api"],
                                                         "open_items": {"org/one-api": ["TM-00: re-check"]}}},
         "routes": routes or [route(1), route(2)]}
    c.update(over)
    return c


def fake_keychain(values: dict):
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        svc = cmd[cmd.index("-s") + 1]
        if svc in values:
            return subprocess.CompletedProcess(cmd, 0, values[svc] + "\n", "")
        return subprocess.CompletedProcess(cmd, 44, "", "not found")
    run.calls = calls
    return run


KEYCHAIN = {"tpb-authz:account-a": TOKEN_A, "tpb-authz:account-b": TOKEN_B}


# --- hosts ---------------------------------------------------------------------------


@pytest.mark.parametrize("url,why", [
    ("https://integ-prod.example.com/x", "production"),
    ("https://prod-integ.example.com/x", "production"),
    ("https://app.example.com/x", "not an integ host"),
    ("https://app-staging.example.com/x", "not an integ host"),
    ("https://integration.example.com/x", "not an integ host"),
    ("https://10.0.0.5/x", "named integ host"),
    ("https://127.0.0.1/x", "named integ host"),
    ("http://integ-app.example.com/x", "https"),
    ("https://integ-app.example.com:8443/x", "default https port"),
    ("https://user:pw@integ-app.example.com/x", "credentials"),
    ("https://integ-other.example.com/x", "allow list"),
    ("not a url", "no host"),
])
def test_host_guard_refuses(url, why):
    with pytest.raises(ac.Refused, match=why):
        ac.check_host(url, allow_list={HOST, "prod-integ.example.com", "integ-prod.example.com"})


def test_host_guard_allows_named_integ_hosts():
    allow = {HOST, "agent-calculator-integ.example.com", "id-integ.example.com"}
    for h in allow:
        assert ac.check_host(f"https://{h}/v1/x", allow_list=allow) == h


def test_allow_list_with_a_non_integ_entry_refuses_the_whole_file():
    for bad in ("app-prod.example.com", "app.example.com", "*.example.com", "app-staging.example.com"):
        with pytest.raises(ac.Refused, match="not a named integ host"):
            ac.allowed_hosts({"allowed_hosts": [HOST, bad]})
    with pytest.raises(ac.Refused, match="no allowed_hosts"):
        ac.allowed_hosts({})


def test_allow_list_env_can_only_narrow(monkeypatch):
    monkeypatch.setenv("AUTHZ_ALLOWED_HOSTS", "integ-other.example.com")
    assert ac.allowed_hosts({"allowed_hosts": [HOST]}) == set()
    with pytest.raises(ac.Refused, match="allow list"):
        ac.build_plan(config())


def test_local_mode_is_loopback_only():
    plan = ac.build_plan(config(), local_base_url="http://127.0.0.1:9")
    assert all(r.url.startswith("http://127.0.0.1:9/v1/things/") for r in plan.routes)
    for bad in ("http://10.0.0.1:9", "https://integ-app.example.com", "http://prod.example.com"):
        with pytest.raises(ac.Refused, match="loopback"):
            ac.build_plan(config(), local_base_url=bad)


# --- methods, bodies, headers --------------------------------------------------------------


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "post"])
def test_only_read_methods(method):
    with pytest.raises(ac.Refused, match="only GET/HEAD"):
        ac.build_plan(config([route(1, method=method)]))


def test_head_is_allowed():
    assert ac.build_plan(config([route(1, method="head")])).routes[0].method == "HEAD"


@pytest.mark.parametrize("key", ["body", "data", "json", "form"])
def test_request_body_refused(key):
    with pytest.raises(ac.Refused, match="reads only"):
        ac.build_plan(config([route(1, **{key: {"x": 1}})]))


@pytest.mark.parametrize("name", ["Authorization", "Cookie", "X-HTTP-Method-Override", "X-Api-Key",
                                  "x-pilot-guest-session", "X-Auth-Token"])
def test_credential_and_override_headers_refused(name):
    with pytest.raises(ac.Refused, match="refused"):
        ac.build_plan(config([route(1, headers={name: "v"})]))


def test_send_rechecks_method_and_host():
    plan = ac.build_plan(config())
    r = plan.routes[0]
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200)))
    r.method = "DELETE"
    with pytest.raises(ac.Refused, match="not a read method"):
        ac.send(ac.Call(r, "anon"), None, client=client, allow_list={HOST}, local=False)
    r.method = "GET"
    r.url = "https://app-prod.example.com/v1/things/obj-1"
    with pytest.raises(ac.Refused, match="production"):
        ac.send(ac.Call(r, "anon"), None, client=client, allow_list={HOST}, local=False)


@pytest.mark.parametrize("obj", ["", "REPLACE-me", "<id>", "TODO", "xxx-1"])
def test_placeholder_object_id_refused(obj):
    with pytest.raises(ac.Refused, match="placeholder"):
        ac.build_plan(config([route(1, b_object_id=obj)]))


def test_url_must_name_bs_object():
    with pytest.raises(ac.Refused, match="b_object_id"):
        ac.build_plan(config([route(1, url=f"https://{HOST}/v1/things/fixed")]))


def test_denial_codes_cannot_include_2xx():
    with pytest.raises(ac.Refused, match="never a denial"):
        ac.build_plan(config([route(1, expect_denied=[200, 403])]))


def test_object_id_is_url_quoted():
    plan = ac.build_plan(config([route(1, b_object_id="a/../b?x=1")]))
    assert plan.routes[0].url == f"https://{HOST}/v1/things/a%2F..%2Fb%3Fx%3D1"


# --- volume ---------------------------------------------------------------------------------


def test_one_request_per_route_per_role_and_caps():
    plan = ac.build_plan(config([route(i) for i in range(1, 6)]))
    calls = ac.calls_for(plan)
    assert len(calls) == plan.total_requests == 15
    assert sorted((c.route.id, c.role) for c in calls) == sorted({(c.route.id, c.role) for c in calls})
    with pytest.raises(ac.Refused, match=f"at most {ac.MAX_ROUTES}"):
        ac.build_plan(config([route(i) for i in range(1, ac.MAX_ROUTES + 2)]))
    assert ac.MAX_TOTAL_REQUESTS == ac.MAX_ROUTES * 3


def test_pacing_floor_is_one_second_live():
    assert ac.build_plan(config(min_interval_s=0.01)).interval_s == ac.MIN_INTERVAL_S
    assert ac.build_plan(config(min_interval_s=3)).interval_s == 3
    assert ac.build_plan(config(), local_base_url="http://127.0.0.1:9").interval_s == 0


def test_no_retry_on_network_error(tmp_path):
    attempts = []

    def handler(req):
        attempts.append(req.url.path)
        raise httpx.ConnectError("boom", request=req)
    plan = ac.build_plan(config([route(1)]))
    client = httpx.Client(transport=httpx.MockTransport(handler))
    sleeps = []
    out = ac.probe(plan, {"one": {"a": TOKEN_A, "b": TOKEN_B}}, client=client, allow_list={HOST},
                   stop=tmp_path / "stop", sleep=sleeps.append)
    assert len(attempts) == 3  # one per role, none repeated
    assert all(o["error"] == "ConnectError" for o in out["route-1"].values())
    assert len(sleeps) == 2 and all(0 < s <= ac.MIN_INTERVAL_S for s in sleeps)


def test_redirects_are_not_followed(tmp_path):
    seen = []

    def handler(req):
        seen.append(str(req.url.host))
        return httpx.Response(302, headers={"location": "https://app-prod.example.com/x"})
    plan = ac.build_plan(config([route(1)]))
    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    out = ac.probe(plan, {"one": {"a": TOKEN_A, "b": TOKEN_B}}, client=client, allow_list={HOST},
                   stop=tmp_path / "stop", sleep=lambda s: None)
    assert set(seen) == {HOST}
    assert out["route-1"]["b_own"]["redirect_host"] == "app-prod.example.com"


def test_real_client_never_follows_redirects_or_retries():
    c = ac.make_client()
    try:
        assert c.follow_redirects is False
        assert c._trust_env is False
    finally:
        c.close()


# --- approval --------------------------------------------------------------------------------


def test_go_token_names_route_set_and_day():
    p1 = ac.build_plan(config())
    p2 = ac.build_plan(config([route(1), route(2, b_object_id="obj-other")]))
    assert p1.go_token("20261218") != p2.go_token("20261218")
    assert p1.go_token("20261218") != p1.go_token("20261219")
    assert p1.go_token("20261218").endswith("-2r-20261218")
    assert ac.pt_today(datetime(2026, 12, 18, 7, 0, tzinfo=timezone.utc)) == "20261217"  # still the 17th in PT


# --- tokens ------------------------------------------------------------------------------------


def test_token_checks():
    ok = ac.check_token(TOKEN_A, which="A", issuers=[ISSUER], protected=PROTECTED)
    assert ok["issuer_host"] == "id-integ.example.com" and ok["minutes_left"] >= 59
    cases = [
        ("not-a-jwt", "not a JWT"),
        (jwt(sub="x", iss=""), "no issuer"),
        (jwt(sub="x", iss="https://id-prod.example.com/oauth2/abc"), "production"),
        (jwt(sub="x", iss="https://id.example.com/oauth2/abc"), "not a listed non-prod issuer"),
        (jwt(sub="x", exp=int(time.time()) + 60), "expires in"),
        (jwt(sub="x", exp=None), "no expiry"),
        (jwt(email="shared-agent@corp.test"), "protected shared account shared-agent"),
        (jwt(sub="Shared-Broker"), "protected shared account shared-broker"),
        (jwt(sub="x", email="broker.shared@corp.test"), "protected shared account shared-broker"),
        (jwt(preferred_username="teamx"), "protected shared account TEAMX"),
        (jwt(sub="00u-teamx-okta-sub"), "protected shared account TEAMX"),
        (jwt(email="QA.Shared-Agent.Login@corp.test"), "protected shared account shared-agent"),
        (jwt(name="only a display name"), "no identity claim"),
    ]
    for token, why in cases:
        with pytest.raises(ac.Refused, match=why):
            ac.check_token(token, which="A", issuers=[ISSUER], protected=PROTECTED)
    with pytest.raises(ac.Refused, match="looks like production"):
        ac.check_token(TOKEN_A, which="A", issuers=["https://id-prod.example.com"], protected=PROTECTED)
    with pytest.raises(ac.Refused, match="no protected accounts"):
        ac.check_token(TOKEN_A, which="A", issuers=[ISSUER], protected=[])
    with pytest.raises(ac.Refused, match="TEAMX list no identities"):
        ac.check_token(TOKEN_A, which="A", issuers=[ISSUER],
                       protected=PROTECTED[:2] + [{"alias": "TEAMX", "fields": []}])


def test_protected_accounts_read_from_n35_file(tmp_path):
    from src.app import account_guard
    p = tmp_path / "protected.json"
    p.write_text(json.dumps({"accounts": PROTECTED}))
    accounts = account_guard.load_accounts(p)
    with pytest.raises(ac.Refused, match="shared-agent"):
        ac.check_not_protected({"email": "SHARED-AGENT@corp.test"}, accounts, "B")


def test_tokens_come_from_the_keychain_and_must_differ():
    plan = ac.build_plan(config())
    run = fake_keychain(KEYCHAIN)
    tokens, lines = ac.resolve_tokens(config(), plan, PROTECTED, run=run)
    assert tokens == {"one": {"a": TOKEN_A, "b": TOKEN_B}}
    assert len(run.calls) == 2 and all(c[:2] == ["security", "find-generic-password"] for c in run.calls)
    assert not any(TOKEN_A in l or TOKEN_B in l or "@" in l for l in lines)
    with pytest.raises(ac.Refused, match="same account"):
        ac.resolve_tokens(config(), plan, PROTECTED, run=fake_keychain({"tpb-authz:account-a": TOKEN_A,
                                                                       "tpb-authz:account-b": TOKEN_A}))
    with pytest.raises(ac.Refused, match="no token in the Keychain under tpb-authz:account-b"):
        ac.resolve_tokens(config(), plan, PROTECTED, run=fake_keychain({"tpb-authz:account-a": TOKEN_A}))


def test_per_product_keychain_override():
    c = config()
    c["products"]["one"]["keychain"] = {"a": "svc-a-one"}
    assert ac.keychain_services(c, "one") == {"a": "svc-a-one", "b": "tpb-authz:account-b"}


# --- judging ------------------------------------------------------------------------------------


def _r():
    return ac.build_plan(config([route(1)])).routes[0]


@pytest.mark.parametrize("b,a,n,outcome", [
    (200, 403, 401, "pass"),
    (200, 404, 403, "pass"),
    (200, 200, 401, "finding"),
    (200, 403, 200, "finding"),
    (404, 200, 401, "finding"),
    (404, 403, 401, "inconclusive"),
    (200, 500, 401, "review"),
    (200, 403, 404, "review"),
    (200, 302, 401, "review"),
])
def test_judge(b, a, n, outcome):
    obs = {"b_own": {"status": b, "body_sha": "x"}, "a_cross": {"status": a, "body_sha": "x"},
           "anon": {"status": n}}
    assert ac.judge(_r(), obs)["outcome"] == outcome


def test_judge_stopped_and_overall():
    v = ac.judge(_r(), {"b_own": {"status": 200}, "a_cross": {"status": None, "error": "not sent: kill switch"},
                        "anon": {"status": None, "error": "not sent: kill switch"}})
    assert v["outcome"] == "stopped"
    assert ac.overall([{"outcome": "pass"}, {"outcome": "review"}, {"outcome": "finding"}]) == "finding"
    assert ac.overall([{"outcome": "pass"}]) == "pass"


# --- redaction ------------------------------------------------------------------------------------


def test_scrub_masks_tokens_cookies_emails_and_auth_headers():
    raw_token = "opaque-session-token-1234567890"
    value = {
        "line": f"Authorization: Bearer {TOKEN_A} and {raw_token}",
        "headers": {"Authorization": f"Bearer {TOKEN_B}", "Cookie": "sid=abc123", "Set-Cookie": "x=y",
                    "x-pilot-guest-session": "guest-123456", "X-Auth-Token": "t-123456", "Accept": "json"},
        "note": "Cookie: sid=abcdef; other=1\nnext line",
        "who": "sec.pair.a@corp.test owns it",
        "list": [TOKEN_B, "mail me at someone@example.co.uk"],
    }
    out = json.dumps(ac.scrub(value, [raw_token]))
    for secret in (TOKEN_A, TOKEN_B, raw_token, "sid=abc", "guest-123456", "t-123456", "@corp.test",
                   "someone@example"):
        assert secret not in out
    assert '"Accept": "json"' in out and "next line" in out


# --- end to end against the loopback mock ------------------------------------------------------------


@pytest.fixture
def mock_server(tmp_path):
    log = tmp_path / "mock.jsonl"
    server = mock_authz_server.serve(0, str(log))
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{server.server_address[1]}", log
    server.shutdown()
    server.server_close()


@pytest.fixture
def protected_file(tmp_path):
    p = tmp_path / "protected.json"
    p.write_text(json.dumps({"accounts": PROTECTED}))
    return p


def _mock_targets(tmp_path) -> Path:
    data = yaml.safe_load((REPO / "securitytests" / "authz_targets.mock.yaml").read_text())
    data["evidence_dir"] = str(tmp_path / "evidence")
    data["stop_file"] = str(tmp_path / "STOP")
    p = tmp_path / "targets.yaml"
    p.write_text(yaml.safe_dump(data))
    return p


def _all_text(d: Path) -> str:
    return "\n".join(p.read_text() for p in d.rglob("*") if p.is_file())


def test_end_to_end_against_mock(tmp_path, mock_server, protected_file):
    base, log = mock_server
    targets = _mock_targets(tmp_path)
    res = CliRunner().invoke(app, ["authz-check", "--targets-file", str(targets), "--local-base-url", base,
                                   "--protected-accounts-file", str(protected_file)])
    assert res.exit_code == 1, res.output  # findings
    out = res.output
    assert "secure-read: pass (B own 200, A cross 403, anon 401)" in out
    assert "leaky-read: finding (B own 200, A cross 200, anon 401)" in out
    assert "open-read: finding" in out
    assert "broken-control: inconclusive (B own 404" in out
    assert "redirect-read: inconclusive (B own 302, A cross 302, anon 302)" in out  # never followed

    sent = [json.loads(l) for l in log.read_text().splitlines()]
    assert len(sent) == 15
    assert {s["method"] for s in sent} <= {"GET", "HEAD"}
    assert sorted(s["caller"] or "anon" for s in sent).count("anon") == 5

    run_dir = next(d for d in (tmp_path / "evidence").iterdir() if d.is_dir())
    summary = json.loads((run_dir / "summary.json").read_text())
    leaky = next(r for r in summary["routes"] if r["route"] == "leaky-read")
    assert leaky["calls"]["a_cross"]["body_sha"] == leaky["calls"]["b_own"]["body_sha"]
    assert "same body hash" in leaky["notes"][0]
    redirect = next(r for r in summary["routes"] if r["route"] == "redirect-read")
    assert redirect["calls"]["b_own"]["redirect_host"] == "prod.example.com"
    assert leaky["calls"]["b_own"]["fields"][:2] == ["result.", "data."]
    drafts = sorted(run_dir.glob("finding-draft-*.md"))
    assert [d.name for d in drafts] == ["finding-draft-leaky-read.md", "finding-draft-open-read.md"]
    for d in drafts:
        assert stat.S_IMODE(d.stat().st_mode) == 0o600
    # Every output is owner-only, not just the drafts (report.md/summary.json were 0644).
    assert stat.S_IMODE(run_dir.stat().st_mode) == 0o700
    for name in ("report.md", "summary.json"):
        assert stat.S_IMODE((run_dir / name).stat().st_mode) == 0o600, name
    assert stat.S_IMODE((tmp_path / "evidence" / "runs.jsonl").stat().st_mode) == 0o600
    assert drafts[0].read_text().startswith("# [Mock][Security] Leaky read: account A can read")
    assert "DRAFT for Ram" in drafts[0].read_text()
    assert (tmp_path / "evidence" / "runs.jsonl").exists()

    # Nothing written or printed carries a token, an email or a body value.
    written = _all_text(tmp_path / "evidence") + out
    for k in ("a", "b"):
        assert ac.local_token(k).split(".")[1] not in written
    assert "mock-b@authz.test" not in written and "@authz.test" not in written
    assert "B's fixture" not in written  # no body values, only field names and hashes
    assert "Bearer" not in written


def test_kill_switch_blocks_start(tmp_path, mock_server, protected_file):
    base, log = mock_server
    targets = _mock_targets(tmp_path)
    (tmp_path / "STOP").touch()
    res = CliRunner().invoke(app, ["authz-check", "--targets-file", str(targets), "--local-base-url", base,
                                   "--protected-accounts-file", str(protected_file)])
    assert res.exit_code == 2 and "kill switch is on" in res.output
    assert not log.exists() or not log.read_text()


def test_kill_switch_stops_a_running_check(tmp_path):
    stop = tmp_path / "STOP"
    n = []

    def handler(req):
        n.append(1)
        if len(n) == 2:
            stop.touch()
        return httpx.Response(200)
    plan = ac.build_plan(config([route(1), route(2)]))
    out = ac.probe(plan, {"one": {"a": TOKEN_A, "b": TOKEN_B}},
                   client=httpx.Client(transport=httpx.MockTransport(handler)), allow_list={HOST}, stop=stop,
                   sleep=lambda s: None)
    assert len(n) == 2
    assert out["route-2"]["anon"]["error"] == "not sent: kill switch"
    # route-1 finished (and A got a 200, so it is a finding); route-2 never did.
    assert [ac.judge(r, out[r.id])["outcome"] for r in plan.routes] == ["finding", "stopped"]


def test_dry_run_sends_nothing(tmp_path, monkeypatch, protected_file):
    p = tmp_path / "t.yaml"
    p.write_text(yaml.safe_dump(config()))
    monkeypatch.setattr(ac, "make_client", lambda: (_ for _ in ()).throw(AssertionError("no client in a dry run")))
    monkeypatch.setattr(ac, "read_keychain", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no keychain")))
    res = CliRunner().invoke(app, ["authz-check", "--targets-file", str(p), "--dry-run"])
    assert res.exit_code == 0, res.output
    assert "nothing sent" in res.output and "requests: 6 (one per route per role" in res.output
    assert f"--go {ac.build_plan(config()).go_token(ac.pt_today())} --heads-up-sent" in res.output


# --- the live path, with an in-process transport (no network) --------------------------------------


@pytest.fixture
def live(tmp_path, monkeypatch, protected_file):
    sent = []

    def handler(req):
        sent.append((req.method, req.url.host, req.headers.get("authorization", "")))
        auth = req.headers.get("authorization", "")
        if not auth:
            return httpx.Response(401)
        return httpx.Response(200 if TOKEN_B in auth else 403, json={"id": "obj", "email": "b@corp.test"})
    monkeypatch.setattr(ac, "make_client", lambda: httpx.Client(transport=httpx.MockTransport(handler),
                                                                follow_redirects=False))
    monkeypatch.setattr(ac, "read_keychain", lambda svc, run=None: KEYCHAIN[svc])
    monkeypatch.setattr(ac.time, "sleep", lambda s: None)
    c = config(evidence_dir=str(tmp_path / "ev"), stop_file=str(tmp_path / "STOP"))
    p = tmp_path / "t.yaml"
    p.write_text(yaml.safe_dump(c))
    base = ["authz-check", "--targets-file", str(p), "--protected-accounts-file", str(protected_file)]
    return base, sent, ac.build_plan(c).go_token(ac.pt_today()), tmp_path


def test_live_run_needs_go_token_and_heads_up(live):
    base, sent, go, _ = live
    r = CliRunner().invoke(app, base)
    assert r.exit_code == 2 and "--go must be" in r.output
    r = CliRunner().invoke(app, base + ["--go", go.replace("2r", "3r"), "--heads-up-sent"])
    assert r.exit_code == 2
    r = CliRunner().invoke(app, base + ["--go", go])
    assert r.exit_code == 2 and "--heads-up-sent" in r.output
    assert sent == []


def test_live_run_passes_and_never_prints_tokens(live):
    base, sent, go, tmp = live
    r = CliRunner().invoke(app, base + ["--go", go, "--heads-up-sent"])
    assert r.exit_code == 0, r.output
    assert len(sent) == 6 and {m for m, _, _ in sent} == {"GET"} and {h for _, h, _ in sent} == {HOST}
    written = _all_text(tmp / "ev") + r.output
    for secret in (TOKEN_A, TOKEN_B, TOKEN_A.split(".")[1], "@corp.test"):
        assert secret not in written
    assert "standalone report only" in r.output


def test_live_run_refuses_protected_account_token(live, monkeypatch):
    base, sent, go, _ = live
    monkeypatch.setattr(ac, "read_keychain",
                        lambda svc, run=None: jwt(email="shared-agent@corp.test") if svc.endswith("-b") else TOKEN_A)
    r = CliRunner().invoke(app, base + ["--go", go, "--heads-up-sent"])
    assert r.exit_code == 2 and "protected shared account shared-agent" in r.output
    assert sent == []


def test_live_run_refuses_without_protected_accounts(live, tmp_path):
    base, sent, go, _ = live
    base = base[:-1] + [str(tmp_path / "missing.json")]
    r = CliRunner().invoke(app, base + ["--go", go, "--heads-up-sent"])
    assert r.exit_code == 2 and "no protected accounts" in r.output
    assert sent == []


def test_live_run_refuses_a_mismatched_slot_naming_it(live, monkeypatch):
    """A and B stored as the same account (authz-setup token only warns):
    --go refuses before any request, naming both slots."""
    base, sent, go, _ = live
    monkeypatch.setattr(ac, "read_keychain", lambda svc, run=None: TOKEN_A)
    r = CliRunner().invoke(app, base + ["--go", go, "--heads-up-sent"])
    assert r.exit_code == 2, r.output
    assert "slot tpb-authz:account-a (one account A) and slot tpb-authz:account-b" in r.output
    assert "same account" in r.output and TOKEN_A not in r.output
    assert sent == []


def test_live_run_refuses_an_unknown_identity_naming_the_slot(live, monkeypatch, tmp_path):
    """A protected account with no identities (stored with a warning): --go
    refuses before any request, naming the slot it checked."""
    base, sent, go, _ = live
    loose = tmp_path / "loose.json"
    loose.write_text(json.dumps({"accounts": PROTECTED + [{"alias": "ALPHA", "fields": []}]}))
    base = base[:-1] + [str(loose)]
    r = CliRunner().invoke(app, base + ["--go", go, "--heads-up-sent"])
    assert r.exit_code == 2, r.output
    assert "REFUSED: slot tpb-authz:account-a (one account A): protected account(s) ALPHA list no identities" \
        in r.output
    assert sent == []
    # a token with no identity claim at all
    monkeypatch.setattr(ac, "read_keychain",
                        lambda svc, run=None: jwt(name="display only") if svc.endswith("-b") else TOKEN_A)
    r = CliRunner().invoke(app, base[:-1] + [str(tmp_path / "protected.json"), "--go", go, "--heads-up-sent"])
    assert r.exit_code == 2 and "slot tpb-authz:account-b (one account B)" in r.output
    assert "no identity claim" in r.output and sent == []


def test_check_token_lenient_mode_warns_but_still_refuses_protected():
    loose = PROTECTED + [{"alias": "ALPHA", "fields": []}]
    facts = ac.check_token(TOKEN_A, which="A", issuers=[ISSUER], protected=loose, strict=False)
    assert len(facts["warnings"]) == 1 and "ALPHA list no identities" in facts["warnings"][0]
    assert ac.check_token(TOKEN_A, which="A", issuers=[ISSUER], protected=PROTECTED)["warnings"] == []
    with pytest.raises(ac.Refused, match="protected shared account shared-agent"):
        ac.check_token(jwt(email="shared-agent@corp.test"), which="A", issuers=[ISSUER], protected=loose,
                       strict=False)
    with pytest.raises(ac.Refused, match="no protected accounts"):
        ac.check_token(TOKEN_A, which="A", issuers=[ISSUER], protected=[], strict=False)


# --- recording on a run --------------------------------------------------------------------------


def test_run_record_carries_no_draft_text_and_records_on_run():
    plan = ac.build_plan(config([route(1)]))
    v = ac.judge(plan.routes[0], {"b_own": {"status": 200, "fields": ["id"], "body_sha": "aa"},
                                  "a_cross": {"status": 200, "fields": ["id"], "body_sha": "aa"},
                                  "anon": {"status": 401}})
    now = datetime.now(timezone.utc)
    summary = ac.summarize(plan, [v], started=now, ended=now, approval="go", preflight=[])
    rec = ac.run_record(summary, {"report": "/x/report.md", "drafts": ["/x/finding-draft-route-1.md"]})
    assert rec["private_drafts"] == 1 and "Security]" not in json.dumps(rec)
    assert rec["routes"][0]["statuses"] == {"b_own": 200, "a_cross": 200, "anon": 401}

    class Coll:
        def __init__(self):
            self.calls = []

        async def update_one(self, flt, upd):
            self.calls.append((flt, upd))
            return type("R", (), {"matched_count": 1})()
    coll = Coll()
    import asyncio
    assert asyncio.run(ac.record_on_run({"uat_runs": coll}, 812, rec))
    flt, upd = coll.calls[0]
    assert flt == {"_id": 812} and upd["$push"]["security_exploratory"]["outcome"] == "finding"


# --- the plan's Security exploratory list ------------------------------------------------------------


DEV = {"pull_requests": [{"repository": "Org/One-API", "files_changed": [{"filename": "src/x.ts"}]}]}


def test_security_exploratory_list_from_local_config():
    entries = se.build([DEV], config())
    assert [e["kind"] for e in entries] == ["authz_pair", "authz_pair", "open_item"]
    assert entries[0]["how"] == "testplan authz-check --route route-1" and entries[0]["product"] == "One"
    assert se.build([{"pull_requests": [{"repository": "org/other"}]}], config()) == []
    assert se.build([DEV], {}) == []


def test_security_exploratory_empty_without_targets_file():
    class P:
        security_exploratory = None
    p = P()
    assert se.attach(p, [DEV]) == 0 and p.security_exploratory is None  # conftest points at a missing file


def test_security_exploratory_stays_outside_the_progress_key():
    body = {"happy_path": [{"title": "a"}], "edge_cases": [{"title": "b"}], "integration_tests": [],
            "regression_checklist": ["r"], "security_negative_tests": [{"title": "s"}]}
    before = progress_key.fingerprint(body)
    ids_before = [c["id"] for c in progress_key.cases_by_id(body)]
    body["security_exploratory"] = se.build([DEV], config())
    assert body["security_exploratory"]
    assert progress_key.fingerprint(body) == before
    assert [c["id"] for c in progress_key.cases_by_id(body)] == ids_before


def test_test_plan_model_keeps_the_list():
    import dataclasses

    from src.app.models import TestPlan
    assert "security_exploratory" in {f.name for f in dataclasses.fields(TestPlan)}


def test_write_outputs_owner_only_even_over_old_0644_files(tmp_path):
    """report.md, summary.json and runs.jsonl are 0600 under a 0700 folder, with a
    permissive umask and over files an older run left at 0644; runs.jsonl appends."""
    import os as _os
    run_dir = tmp_path / "runs" / "20261221T000000Z"
    run_dir.mkdir(parents=True)
    for p in (run_dir / "report.md", run_dir / "summary.json", tmp_path / "runs" / "runs.jsonl"):
        p.write_text("old\n")
        _os.chmod(p, 0o644)
    summary = {"started_at": "2026-12-21T00:00:00+00:00", "ended_at": "2026-12-21T00:00:01+00:00",
               "mode": "go", "outcome": "pass", "routes": []}
    old = _os.umask(0o022)
    try:
        with mock.patch.object(ac, "report_md", return_value="# r\n"):
            ac.write_outputs({}, summary, run_dir)
    finally:
        _os.umask(old)
    assert stat.S_IMODE(run_dir.stat().st_mode) == 0o700
    for p in (run_dir / "report.md", run_dir / "summary.json", tmp_path / "runs" / "runs.jsonl"):
        assert stat.S_IMODE(p.stat().st_mode) == 0o600, p.name
    assert (run_dir / "report.md").read_text() == "# r\n"
    lines = (tmp_path / "runs" / "runs.jsonl").read_text().splitlines()
    assert lines[0] == "old" and json.loads(lines[1])["outcome"] == "pass"
