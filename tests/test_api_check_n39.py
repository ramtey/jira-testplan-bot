"""n39: partner API checks, phase 1 (generic parts only; no network anywhere).

* The send guard refuses anything that could email or text a person, in
  Python and in the in-page executor alike, for every role and method, and the
  runner's http_request applies it before a request leaves.
* api-check plans only guarded requests: integ hosts, reads for credentialed
  roles, anonymous writes without bodies, credentials only on the signed-in
  page's origin, a cap, an approval token per exact request set.
* The executor keeps tokens in the page: none reaches its output.
* SK-3506: the sign-in client is found in the spec, else the docs page's
  Scalar config (fixture of the real page shape), else signin.oauth; none
  found, or a production IdP, stops before any check. A refused live run still
  writes report.md + summary.json, 0600 in a 0700 folder, like a normal run.
* SK-3506: the Okta widget is walked step by step (fixture of the live
  screens, metadata only): password, then the authenticator app, never email;
  every stop names the step and the page, never a value.
* Deploy discovery reaches a monorepo service built from a sub-folder whose
  values live under its Argo app name, with a digest-pinned tag.
* A risk profile written for old repo names matches PRs in the repo they moved to.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from typer.testing import CliRunner

from src.app import api_check as api
from src.app import send_guard
from src.app.authz_check import Refused

ROOT = Path(__file__).resolve().parents[1]
CASES = json.loads((ROOT / "tests/fixtures/send_guard_cases.json").read_text())
GUARD_CJS = ROOT / "agents/qa-runner/scripts/send-guard.cjs"
EXECUTOR = ROOT / "agents/qa-runner/scripts/api-check.cjs"
HARNESS = ROOT / "tests/js/api_check_executor_harness.cjs"
EXAMPLE = ROOT / "securitytests/api_checks.example.yaml"
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


# --- send guard -------------------------------------------------------------------------


@pytest.mark.parametrize("case", CASES, ids=[f"{c['method']} {c['url'][-40:]}" for c in CASES])
def test_send_guard_cases(case):
    why = send_guard.refusal(case["method"], case["url"], case.get("extra") or [])
    assert bool(why) == case["refused"], f"{case['why']}: {why}"


@needs_node
def test_js_guard_agrees_with_python_on_every_case_and_has_the_same_floor():
    script = ("const g=require(process.argv[1]);const c=JSON.parse(require('fs').readFileSync(0,'utf8'));"
              "process.stdout.write(JSON.stringify({floor:g.FLOOR,got:c.map(x=>!!g.refusal(x.method,x.url,x.extra||[]))}))")
    r = subprocess.run(["node", "-e", script, str(GUARD_CJS)], input=json.dumps(CASES), capture_output=True,
                       text=True, timeout=30, check=True)
    out = json.loads(r.stdout)
    assert out["got"] == [c["refused"] for c in CASES]
    assert out["floor"] == send_guard.FLOOR


def test_send_guard_is_not_role_aware_an_anonymous_send_is_refused():
    # "It would be a 401 anyway" is what the check tests; if auth failed open it would send.
    assert send_guard.refusal("POST", "https://integ-x.example.com/api/v1/envelopes/e/send")


# --- runner http_request ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_http_request_send_guard_refuses_before_sending(tmp_path, monkeypatch):
    from src.uat_mcp import server

    class Boom:
        def __init__(self, *a, **k):
            raise AssertionError("a guarded request reached the network")

    monkeypatch.setattr(server.httpx, "AsyncClient", Boom)
    monkeypatch.setenv("UAT_HTTP_SEND_GUARD", "1")
    monkeypatch.delenv("UAT_HTTP_REFUSED_PATHS", raising=False)
    env = {**server._env(), "evidence": str(tmp_path), "hosts": {"integ-api.example.com"}, "methods": set()}
    for method, url in (("POST", "https://integ-api.example.com/api/v1/envelopes/e/send"),
                        ("GET", "https://integ-api.example.com/api/v1/envelopes/e/resend"),
                        ("POST", "https://integ-api.example.com/api/envelopes/e/inPersonVerificationCode")):
        out = await server._http(env, {"method": method, "url": url})
        assert out["error"] == "send_guard_refused", url
        assert "Nothing was sent" in out["message"]
    assert not list(tmp_path.rglob("*.json"))


def test_refused_paths_env_that_is_not_a_list_refuses_everything(monkeypatch):
    from src.uat_mcp import server

    monkeypatch.delenv("UAT_HTTP_SEND_GUARD", raising=False)
    monkeypatch.setenv("UAT_HTTP_REFUSED_PATHS", "not json")
    env = server._guard_env()
    assert env["send_guard"] is True
    assert send_guard.refusal("GET", "/healthcheck", env["refused_paths"])
    monkeypatch.setenv("UAT_HTTP_REFUSED_PATHS", "")
    assert server._guard_env() == {"send_guard": False, "refused_paths": []}


def test_profile_send_guard_keys_are_validated_and_reach_the_leg(tmp_path):
    from src.cli.commands import uat_run_cmd

    (tmp_path / "s.json").write_text(json.dumps({"permissions": {"deny": list(uat_run_cmd.KEYCHAIN_DENY)}}))
    base = {"repos": ["acme/api"], "surfaces": ["backend_http"], "agent": "qa-runner", "cwd": str(tmp_path),
            "settings": str(tmp_path / "s.json"), "http_allowed_hosts": ["integ-api.example.com"]}
    assert uat_run_cmd._check_profile("p", {**base, "http_send_guard": True}) is None
    assert "true or false" in uat_run_cmd._check_profile("p", {**base, "http_send_guard": "yes"})
    assert "regex" in uat_run_cmd._check_profile("p", {**base, "http_refused_paths": ["(bad"]})
    assert "list of path regexes" in uat_run_cmd._check_profile("p", {**base, "http_refused_paths": "x"})
    run = {"ticket_key": "SK-1", "run_id": 1, "evidence_dir": str(tmp_path)}
    prompt = uat_run_cmd.build_prompt(run, "p", {**base, "http_send_guard": True})
    assert "send_guard: on" in prompt
    assert "send_guard: on" not in uat_run_cmd.build_prompt(run, "p", base)


# --- plan -------------------------------------------------------------------------------------------


def _config(tmp_path, **over) -> dict:
    data = yaml.safe_load(EXAMPLE.read_text())
    data["objects"] = {"thingId": "B1"}
    data.update(over)
    data["_path"] = str(tmp_path / "partner-api.yaml")
    return data


def test_example_file_is_a_valid_preview_with_no_go_token(tmp_path):
    config = yaml.safe_load(EXAMPLE.read_text())
    config["_path"] = str(tmp_path / "x.yaml")
    plan = api.build_plan(config, preview=True)
    assert "thingId" in plan.missing
    with pytest.raises(Refused, match="no go token"):
        plan.go_token("20261221")
    with pytest.raises(Refused, match="unset"):
        api.build_plan(config)


def test_plan_go_token_names_the_exact_request_set(tmp_path):
    plan = api.build_plan(_config(tmp_path))
    token = plan.go_token("20261221")
    assert token.startswith("go-api-") and token.endswith(f"-{len(plan.requests)}q-20261221")
    other = api.build_plan(_config(tmp_path, objects={"thingId": "B2"}))
    assert other.go_token("20261221") != token
    assert plan.accounts == ["a", "b"]


@pytest.mark.parametrize("check, why", [
    ({"role": "anon", "method": "POST", "url": "{base}/things/{thingId}/send", "expect": [401]}, "send guard"),
    ({"role": "anon", "method": "POST", "url": "{base}/things/{thingId}/cancel", "expect": [401]}, "send guard"),
    ({"role": "b", "method": "DELETE", "url": "{base}/things/{thingId}", "expect": [401]}, "only an anonymous"),
    ({"role": "garbage", "method": "POST", "url": "{base}/things", "expect": [401]}, "only an anonymous"),
    ({"role": "anon", "method": "POST", "url": "{base}/things", "expect": [401], "body": {"a": 1}}, "body"),
    ({"role": "b", "method": "GET", "url": "https://integ-other.example.com/x", "expect": [200]}, "origin"),
    ({"role": "anon", "method": "GET", "url": "https://integ-other.example.com/x", "expect": [401]}, "allow list"),
    ({"role": "anon", "method": "GET", "url": "https://prod-api.example.com/x", "expect": [401]}, "production"),
    ({"role": "anon", "method": "GET", "url": "{base}/things", "expect": [200]}, "2xx"),
    ({"role": "b", "method": "GET", "url": "{base}/things", "expect": [200], "headers": {"Authorization": "x"}}, "header"),
    ({"role": "root", "method": "GET", "url": "{base}/things", "expect": [200]}, "role"),
    ({"role": "anon", "kind": "spec", "method": "POST", "url": "{origin}/docs/openapi.json", "expect": [200]}, "spec"),
])
def test_plan_refuses_unsafe_checks(tmp_path, check, why):
    config = _config(tmp_path, checks=[{"id": "x", **check}])
    with pytest.raises(Refused, match=why):
        api.build_plan(config)


def test_plan_caps_requests(tmp_path):
    checks = [{"id": f"c{i}", "role": "anon", "method": "GET", "url": "{base}/things", "expect": [401]}
              for i in range(api.MAX_REQUESTS + 1)]
    with pytest.raises(Refused, match="cap"):
        api.build_plan(_config(tmp_path, checks=checks, max_requests=999))


def test_runtime_user_id_signs_that_account_in(tmp_path):
    checks = [{"id": "obo", "role": "b", "method": "GET", "url": "{base}/things/{thingId}?onBehalfOf={a_uid}",
               "expect": [403]}]
    plan = api.build_plan(_config(tmp_path, checks=checks))
    assert plan.accounts == ["a", "b"]
    assert "{a_uid}" in plan.requests[0].url


def test_change_picks_areas_and_spec_operations(tmp_path):
    routes = {"operations": [
        {"operationId": "listThings", "method": "GET", "path": "/api/v1/things", "source_file": "src/routes/v1/things/list.ts"},
        {"operationId": "getThing", "method": "GET", "path": "/api/v1/things/{id}", "source_file": "src/routes/v1/things/get.ts"},
        {"operationId": "health", "method": "GET", "path": "/api/v1/other", "source_file": "src/routes/v1/other.ts"}]}
    config = _config(tmp_path)
    narrow_off = api.build_plan(config, changed=["services/unrelated/x.ts"], routes=routes)
    assert "narrow-scope" not in [r.id for r in narrow_off.requests]
    assert any("narrow-scope" in s for s in narrow_off.skipped)
    plan = api.build_plan(config, changed=["svc/src/routes/v1/things/list.ts"], routes=routes)
    assert "narrow-scope" in [r.id for r in plan.requests]
    assert [r for r in plan.requests if r.kind == "spec"][0].operations == ["listThings"]
    full = api.build_plan(config, routes=routes)
    assert [r for r in full.requests if r.kind == "spec"][0].operations == ["listThings", "getThing", "health"]
    b_own = [r for r in full.requests if r.id == "b-own"][0]
    assert b_own.operation == "getThing"          # matched on the template, not the filled-in id


def test_routes_from_source_and_openapi(tmp_path):
    src = tmp_path / "svc" / "src"
    (src / "routes" / "v1").mkdir(parents=True)
    (src / "routes" / "v1" / "things.ts").write_text("""
export const a = defineRoute<{
  Params: X;
}>({
  method: 'GET',
  url: '/things/:thingId',
  scopes: readThings,
  delegation: true,
  schema: { operationId: 'getThing', tags: ['Things'] },
});
export const b = defineRoute({ method: 'POST', url: '/things/:thingId/send', scopes: manageThings,
  schema: { operationId: 'sendThing' } });
""")
    (src / "routes" / "v1" / "things.test.ts").write_text("operationId: 'ignored'")
    ops = api.routes_from_source(src, "/api/v1")
    assert [(o["operationId"], o["method"], o["path"]) for o in ops] == [
        ("getThing", "GET", "/api/v1/things/{thingId}"), ("sendThing", "POST", "/api/v1/things/{thingId}/send")]
    assert ops[0]["source_file"] == "src/routes/v1/things.ts" and ops[0]["delegation"] is True
    spec = {"paths": {"/api/v1/things/{thingId}": {"get": {"operationId": "getThing", "x-scopes": [["t.read"]]},
                                                  "parameters": []}}}
    assert api.routes_from_openapi(spec) == [{"operationId": "getThing", "method": "GET",
                                             "path": "/api/v1/things/{thingId}", "scopes": [["t.read"]],
                                             "source_file": None}]
    with pytest.raises(Refused, match="twice"):
        api.snapshot(ops + ops, source="x")


# --- accounts and Keychain --------------------------------------------------------------------------


def test_accounts_refuse_shared_or_identical_logins(tmp_path):
    plan = api.build_plan(_config(tmp_path))
    protected = [{"alias": "agent2", "identities": ["qa-agent2@example.com"]}]
    ok = {"a": {"login": "sec-a@example.com"}, "b": {"login": "sec-b@example.com"}}
    assert len(api.check_accounts({}, plan, protected, ok)) == 2
    with pytest.raises(Refused, match="protected shared account agent2"):
        api.check_accounts({}, plan, protected, {**ok, "a": {"login": "QA-Agent2@example.com"}})
    with pytest.raises(Refused, match="same login"):
        api.check_accounts({}, plan, protected, {"a": ok["a"], "b": ok["a"]})
    with pytest.raises(Refused, match="no protected accounts"):
        api.check_accounts({}, plan, [], ok)


def test_logins_come_from_keychain_items_by_account_field(tmp_path):
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        assert "input" not in kw
        item = argv[argv.index("-a") + 1]
        svc = argv[argv.index("-s") + 1]
        values = {"email": f"{svc}@example.com", "password": f"pw-{svc}", "totp": ""}
        v = values[item]
        return SimpleNamespace(returncode=0 if v else 44, stdout=v + "\n" if v else "", stderr="")

    plan = api.build_plan(_config(tmp_path))
    logins = api.resolve_logins(_config(tmp_path), plan, run=run)
    assert logins["a"] == {"login": "tpb-authz:account-a@example.com", "password": "pw-tpb-authz:account-a", "totp": ""}
    assert all(c[:2] == ["security", "find-generic-password"] and "-a" in c for c in calls)


# --- executor ---------------------------------------------------------------------------------------


def test_run_executor_sends_secrets_on_stdin_only_and_scrubs_its_output(tmp_path):
    seen = {}

    def run(argv, **kw):
        seen["argv"], seen["input"], seen["env"] = argv, kw["input"], kw.get("env")
        out = [{"id": "x", "status": 200, "error": "echo pw-secret-123"}, {"blocked": "POST h/send"}, {"done": True}]
        return SimpleNamespace(returncode=0, stdout="\n".join(json.dumps(o) for o in out), stderr="")

    blocked: list[str] = []
    res = api.run_executor({"requests": []}, {"a": {"login": "a@x", "password": "pw-secret-123", "totp": "T0TP"}},
                           run=run, blocked=blocked)
    assert "pw-secret-123" not in json.dumps(seen["argv"]) and "pw-secret-123" in seen["input"]
    assert "pw-secret-123" not in json.dumps(res)
    assert blocked == ["POST h/send"]

    def fatal(argv, **kw):
        return SimpleNamespace(returncode=4, stdout=json.dumps({"fatal": "sign-in for a: pw-secret-123"}), stderr="")

    with pytest.raises(Refused) as e:
        api.run_executor({"requests": []}, {"a": {"login": "a", "password": "pw-secret-123"}}, run=fatal)
    assert "pw-secret-123" not in str(e.value)


def test_runner_env_reads_only_runner_keys_and_caller_wins(tmp_path):
    f = tmp_path / "qa-runner.env"
    f.write_text("UAT_PLAYWRIGHT=~/pw\nexport QA_RUNNER_IDP_HOST='id.example.com'\nSECRET=x\nUAT_KEEP=file\n")
    env = api.runner_env({"UAT_KEEP": "caller", "HOME": str(tmp_path)}, file=str(f))
    assert env["QA_RUNNER_IDP_HOST"] == "id.example.com" and env["UAT_KEEP"] == "caller"
    assert env["UAT_PLAYWRIGHT"].endswith("/pw") and "SECRET" not in env


@needs_node
@pytest.mark.parametrize("scenario", ["normal", "leak", "stopped"])
def test_executor_in_a_fake_browser(scenario):
    r = subprocess.run(["node", str(HARNESS), str(EXECUTOR), scenario], capture_output=True, text=True, timeout=60)
    out = json.loads(r.stdout)
    assert "crash" not in out, out.get("crash")
    emitted = {e["id"]: e for e in out["emitted"] if "id" in e}
    text = json.dumps(out["emitted"])
    for token in out["issued"].values():
        assert token not in text                       # the token never leaves the page
    assert "PW-A-secret" not in text and "JBSWY3DPEHPK3PXP" not in text
    sent = [(f["method"], f["url"]) for f in out["fetched"]]
    assert not any(u.endswith("/send") or "evil" in u for _, u in sent)
    assert not any(m == "DELETE" for m, _ in sent)
    assert out["totp"] == ["287082", "081804"]          # RFC 6238 vectors
    d = out["decisions"]
    assert d == {"sendPost": "abort", "credWrite": "abort", "anonWrite": "continue", "offHost": "abort",
                 "oktaToken": "continue", "oktaSendCode": "abort", "oktaCdnGet": "continue", "oktaCdnPost": "abort"}
    if scenario == "stopped":
        assert out["code"] == 3 and all(e.get("stopped") or e.get("refused") for e in emitted.values())
        assert not [u for _, u in sent if "/api/" in u]
        return
    assert out["code"] == 0
    assert emitted["send"]["refused"].startswith("send guard")
    assert "credential" in emitted["cred-write"]["refused"] and "not allowed" in emitted["off-host"]["refused"]
    assert emitted["no-token"]["status"] == 401 and emitted["garbage"]["status"] == 401
    assert emitted["obo"]["status"] == 403 and emitted["narrow"]["code"] == "FORBIDDEN"
    assert emitted["spec"]["spec"] == {"missing": ["goneThing"], "no_scope": ["getThing"], "count": 2}
    auth = {f["url"]: f["auth"] for f in out["fetched"] if "/api/v1/things/B1?onBehalfOf" in f["url"]}
    assert list(auth)[0].endswith("onBehalfOf=00uAAAA")
    anon = [f for f in out["fetched"] if f["method"] == "POST" and f["url"].endswith("/api/v1/things")]
    assert anon and anon[0]["auth"] is None
    if scenario == "leak":
        assert emitted["a-cross"]["status"] == 200


@needs_node
@pytest.mark.parametrize("scenario,source,client", [("normal", "spec", "public-client"),
                                                    ("docs_page", "docs_page", "public-docs-client"),
                                                    ("local_config", "local_config", "local-client")])
def test_signin_client_discovery_order(scenario, source, client):
    r = subprocess.run(["node", str(HARNESS), str(EXECUTOR), scenario], capture_output=True, text=True, timeout=60)
    out = json.loads(r.stdout)
    assert "crash" not in out, out.get("crash")
    assert out["code"] == 0
    assert [e for e in out["emitted"] if "signin_source" in e] == [{"signin_source": source, "idp_host": "id-integ.example.com"}]
    assert set(out["clientIds"]) == {client}
    looked = [f["url"] for f in out["fetched"] if "/docs" in f["url"] and "/api/" not in f["url"]]
    # The docs page is read only when the spec names no client, and only once for every sign-in.
    assert looked.count("https://integ-api.example.com/docs") == (0 if source == "spec" else 1)


@needs_node
@pytest.mark.parametrize("scenario,why", [
    ("none", "no sign-in client found (the spec publishes no oauth2 authorization-code flow; /docs carries no "
             "Scalar oauth2 configuration; signin.oauth is not set in the local targets file)"),
    ("prod_local", "looks like production (client from local_config)")])
def test_signin_client_missing_or_prod_stops_before_any_check(scenario, why):
    r = subprocess.run(["node", str(HARNESS), str(EXECUTOR), scenario], capture_output=True, text=True, timeout=60)
    out = json.loads(r.stdout)
    assert out["code"] == 4 and out["clientIds"] == []
    fatal = [e["fatal"] for e in out["emitted"] if "fatal" in e]
    assert len(fatal) == 1 and why in fatal[0]
    assert not [f for f in out["fetched"] if "/api/" in f["url"] or "id-" in f["url"]]


@needs_node
def test_docs_page_parser_reads_the_fixture_and_a_data_configuration_attribute():
    code = r"""
const ex = require(process.argv[1]);
const fs = require('fs');
const page = ex.flowFromDocsHtml(fs.readFileSync(process.argv[2], 'utf8'));
const cfg = JSON.stringify({ authentication: { securitySchemes: { oauth2: { flows: { authorizationCode: {
  authorizationUrl: 'https://id-integ.example.com/a', tokenUrl: 'https://id-integ.example.com/t',
  'x-scalar-client-id': 'attr-client', 'x-scalar-redirect-uri': 'https://integ-api.example.com/docs', scopes: { s: '' } } } } } } });
const attr = ex.flowFromDocsHtml(`<script id="api-reference" data-url="/openapi.json" data-configuration="${cfg.replace(/"/g, '&quot;')}"></script>`);
const none = ex.flowFromDocsHtml('<script type="application/json">{"spec":{"components":{"securitySchemes":{"bearerAuth":{"type":"http"}}}}}</script>');
const partial = ex.flowFromDocsHtml('<script type="application/json">{"oauth":{"flows":{"authorizationCode":{"authorizationUrl":"https://i/a","tokenUrl":"https://i/t"}}}}</script>');
process.stdout.write(JSON.stringify({ page, attr, none, partial }));
"""
    r = subprocess.run(["node", "-e", code, str(EXECUTOR), str(ROOT / "tests/fixtures/scalar_docs_page.html")],
                       capture_output=True, text=True, timeout=30)
    out = json.loads(r.stdout)
    assert out["page"] == {"authorizationUrl": "https://id-integ.example.com/oauth2/v1/authorize",
                           "tokenUrl": "https://id-integ.example.com/oauth2/v1/token", "clientId": "public-docs-client",
                           "redirectUri": "https://integ-api.example.com/docs", "scopes": ["x", "x.read"]}
    assert out["attr"]["clientId"] == "attr-client" and out["attr"]["scopes"] == ["s"]
    assert out["none"] is None and out["partial"] is None      # no client id or redirect URI: not a usable client


def test_local_oauth_is_public_https_nonprod_only():
    good = {"client_id": "c", "authorization_url": "https://id-integ.example.com/a",
            "token_url": "https://id-integ.example.com/t", "redirect_uri": "https://integ-api.example.com/docs"}
    assert api.local_oauth({"signin": {}}) is None
    assert api.local_oauth({"signin": {"oauth": dict(good, scopes=["s"])}})["scopes"] == ["s"]
    for bad, why in [(dict(good, client_secret="x"), "client secret"), ({"client_id": "c"}, "missing"),
                     (dict(good, token_url="http://id-integ.example.com/t"), "https"),
                     (dict(good, authorization_url="https://id-prod.example.com/a"), "non-production"), ("x", "mapping")]:
        with pytest.raises(Refused, match=why):
            api.local_oauth({"signin": {"oauth": bad}})
    payload = api.executor_payload({"product": "p", "allowed_hosts": ["integ-api.example.com"],
                                    "signin": {"oauth": good}}, SimpleNamespace(
        product="p", page_url="https://integ-api.example.com/docs", interval_s=1, requests=[]), Path("/nonexistent/STOP"))
    assert payload["docs_url"] == "/docs" and payload["oauth_fallback"]["client_id"] == "c"


def test_run_executor_notes_the_signin_source_and_keeps_results_when_it_stops():
    def run(argv, **kw):
        out = [{"signin_source": "docs_page", "idp_host": "id-integ.example.com"},
               {"id": "health", "status": 200, "body_sha": "abc"}, {"fatal": "sign-in for b: pw-secret-123 rejected"}]
        return SimpleNamespace(returncode=4, stdout="\n".join(json.dumps(o) for o in out), stderr="")

    notes: list[str] = []
    with pytest.raises(api.ExecutorStopped) as e:
        api.run_executor({"requests": []}, {"b": {"login": "b", "password": "pw-secret-123"}}, run=run, notes=notes)
    assert notes == ["sign-in client from docs_page (identity provider id-integ.example.com)"]
    assert e.value.results == [{"id": "health", "status": 200, "body_sha": "abc"}]
    assert "pw-secret-123" not in str(e.value)


# --- judging and the CLI -----------------------------------------------------------------------------


def _verdicts(tmp_path, results):
    plan = api.build_plan(_config(tmp_path))
    return {v["check"]: v for v in api.judge(plan, results)}, plan


def test_judge_finding_control_and_spec(tmp_path):
    ok = [{"id": "health", "status": 200}, {"id": "b-own", "status": 200}, {"id": "a-cross", "status": 404, "code": "NOT_FOUND"},
          {"id": "spec", "status": 200, "spec": {"missing": ["x"], "no_scope": []}}, {"id": "anon-create", "refused": "send guard: y"}]
    v, _ = _verdicts(tmp_path, ok)
    assert v["a-cross"]["outcome"] == "pass" and v["spec"]["outcome"] == "fail"
    assert v["anon-create"]["outcome"] == "refused_by_guard" and v["no-token"]["outcome"] == "inconclusive"
    v, _ = _verdicts(tmp_path, [{"id": "b-own", "status": 200}, {"id": "a-cross", "status": 200}])
    assert v["a-cross"]["outcome"] == "finding"
    v, _ = _verdicts(tmp_path, [{"id": "b-own", "status": 500}, {"id": "a-cross", "status": 404, "code": "NOT_FOUND"}])
    assert v["a-cross"]["outcome"] == "inconclusive" and "control" in v["a-cross"]["why"]
    assert api.overall(list(v.values())) == "fail"


def _cli_config(tmp_path) -> Path:
    data = yaml.safe_load(EXAMPLE.read_text())
    data["objects"] = {"thingId": "B1"}
    data["evidence_dir"] = str(tmp_path / "ev")
    data["stop_file"] = str(tmp_path / "STOP")
    data["routes_file"] = "routes.json"
    p = tmp_path / "partner-api.yaml"
    p.write_text(yaml.safe_dump(data))
    return p


def test_cli_dry_run_refresh_and_go(tmp_path, monkeypatch):
    from src.cli.main import app

    cfg = _cli_config(tmp_path)
    src = tmp_path / "svc" / "src" / "routes"
    src.mkdir(parents=True)
    (src / "t.ts").write_text("defineRoute({ method: 'GET', url: '/things/:id', scopes: r, schema: { operationId: 'getThing' } })")
    runner = CliRunner()
    r = runner.invoke(app, ["api-check", "--targets-file", str(cfg), "--refresh-routes", "--from-source",
                            str(tmp_path / "svc" / "src")])
    assert r.exit_code == 0, r.output
    assert json.loads((tmp_path / "routes.json").read_text())["count"] == 1
    r = runner.invoke(app, ["api-check", "--targets-file", str(cfg), "--dry-run"])
    assert r.exit_code == 0, r.output
    assert "NOTHING SENT" in r.output and "(getThing)" in r.output
    token = r.output.split("--go ")[1].split()[0]
    r = runner.invoke(app, ["api-check", "--targets-file", str(cfg), "--go", "go-api-wrong"])
    assert r.exit_code == 2 and "REFUSED" in r.output

    monkeypatch.setattr("src.cli.commands.api_check_cmd._protected",
                        lambda p: [{"alias": "agent2", "identities": ["agent2@example.com"]}])
    monkeypatch.setattr(api, "resolve_logins", lambda c, p, run=None: {
        "a": {"login": "a@example.com", "password": "PW-AAA-123", "totp": ""},
        "b": {"login": "b@example.com", "password": "PW-BBB-123", "totp": ""}})
    leak = {"b-own": 200, "a-cross": 200}

    def fake_exec(payload, logins, blocked=None, **kw):
        assert logins["a"]["password"] == "PW-AAA-123"
        return [{"id": q["id"], "status": leak.get(q["id"], 401), "body_sha": "abc", "error": "PW-AAA-123"}
                for q in payload["requests"]]

    monkeypatch.setattr(api, "run_executor", fake_exec)
    r = runner.invoke(app, ["api-check", "--targets-file", str(cfg), "--go", token])
    assert r.exit_code == 1, r.output                 # A read B's thing: a finding
    # The refused --go above left its own record; when the clock ticked a second
    # in between, that is a second run dir. The live run's is the newest.
    run_dir = max((tmp_path / "ev" / "partner-api").iterdir(), key=lambda d: d.name)
    written = "".join(p.read_text() for p in run_dir.iterdir())
    assert "PW-AAA-123" not in written + r.output
    assert (run_dir / "finding-a-cross.md").exists()
    assert _mode(run_dir) == 0o700
    assert {p.name: _mode(p) for p in run_dir.iterdir()} == {"report.md": 0o600, "summary.json": 0o600,
                                                              "finding-a-cross.md": 0o600}
    (tmp_path / "STOP").write_text("")
    r = runner.invoke(app, ["api-check", "--targets-file", str(cfg), "--go", token])
    assert r.exit_code == 2 and "kill switch" in r.output


def _mode(p: Path) -> int:
    return p.stat().st_mode & 0o777


def test_cli_refused_live_run_writes_a_private_record(tmp_path, monkeypatch):
    from src.cli.main import app

    cfg = _cli_config(tmp_path)
    runner = CliRunner()
    token = runner.invoke(app, ["api-check", "--targets-file", str(cfg), "--dry-run"]).output.split("--go ")[1].split()[0]
    monkeypatch.setattr("src.cli.commands.api_check_cmd._protected",
                        lambda p: [{"alias": "agent2", "identities": ["agent2@example.com"]}])
    monkeypatch.setattr(api, "resolve_logins", lambda c, p, run=None: {
        "a": {"login": "a@example.com", "password": "PW-AAA-123", "totp": ""},
        "b": {"login": "b@example.com", "password": "PW-BBB-123", "totp": ""}})

    def stops(payload, logins, blocked=None, notes=None, **kw):
        notes.append("sign-in client from docs_page (identity provider id-integ.example.com)")
        raise api.ExecutorStopped("the in-page executor stopped: sign-in for b: PW-BBB-123 rejected",
                                  [{"id": "health", "status": 200, "body_sha": "abc123", "ms": 12}])

    monkeypatch.setattr(api, "run_executor", stops)
    r = runner.invoke(app, ["api-check", "--targets-file", str(cfg), "--go", token])
    assert r.exit_code == 2 and "REFUSED: the in-page executor stopped" in r.output and "Report: " in r.output
    run_dir = next((tmp_path / "ev" / "partner-api").iterdir())
    assert _mode(run_dir) == 0o700
    assert {p.name: _mode(p) for p in run_dir.iterdir()} == {"report.md": 0o600, "summary.json": 0o600}
    summary = json.loads((run_dir / "summary.json").read_text())
    assert summary["outcome"] == "refused" and summary["approval"] == token
    assert summary["reason"].startswith("the in-page executor stopped: sign-in for b:")
    assert summary["requests_sent"] == 1
    assert summary["sent"] == [{"id": "health", "status": 200, "body_sha": "abc123", "ms": 12}]
    assert "sign-in client from docs_page (identity provider id-integ.example.com)" in summary["preflight"]
    written = (run_dir / "summary.json").read_text() + (run_dir / "report.md").read_text()
    assert "PW-BBB-123" not in written + r.output and "REFUSED" in (run_dir / "report.md").read_text()

    # Refused before anything is sent (wrong go token): still a record, nothing sent.
    for d in (tmp_path / "ev" / "partner-api").iterdir():
        shutil.rmtree(d)
    r = runner.invoke(app, ["api-check", "--targets-file", str(cfg), "--go", "go-api-wrong"])
    assert r.exit_code == 2
    summary = json.loads(next((tmp_path / "ev" / "partner-api").iterdir()).joinpath("summary.json").read_text())
    assert summary["outcome"] == "refused" and summary["approval"] == "go-api-wrong" and summary["sent"] == []
    # No --go at all is not a live run: no record.
    for d in (tmp_path / "ev" / "partner-api").iterdir():
        shutil.rmtree(d)
    assert runner.invoke(app, ["api-check", "--targets-file", str(cfg)]).exit_code == 2
    assert not list((tmp_path / "ev" / "partner-api").iterdir())


# --- deploy discovery (n39 deploy source) ---------------------------------------------------------


def test_digest_pinned_tag_still_names_its_commit():
    from src.app.deploy_state import commit_of_tag

    assert commit_of_tag("ssAP-4266_docs-navigation-1348441@sha256:" + "6f" * 32) == "1348441"
    assert commit_of_tag("release-1.96.0-6f8dbf9") == "6f8dbf9"
    assert commit_of_tag("latest@sha256:" + "ab" * 32) is None


PIPELINE = """argo-pipeline:
  pipelines:
    svc-apidocs:
      argocdLink: argo-apps?view=list&resource=name%3A*.svc-api
      harborRepoName: old.apidocs
      trigger:
        repoName: mono
      simpleSteps:
        steps:
          - - type: harbor
              parameters:
                subfolder-path: docs/apidocs
"""


def test_pipeline_subfolder_is_the_context_and_the_argo_app_is_an_alias():
    from src.app.build_targets import parse_service_pipeline

    svcs = parse_service_pipeline(PIPELINE, "team/pipelines/svc-apidocs/values.yaml")
    assert [(s["service"], s["context"], s.get("alias_of")) for s in svcs] == [
        ("old.apidocs", "docs/apidocs", None), ("svc-api", "docs/apidocs", "old.apidocs")]


def test_files_under_a_docs_build_context_ship():
    from src.app.build_targets import ships_change

    assert ships_change("docs/apidocs", ["docs/apidocs/src/app.ts"]) is True
    assert ships_change("docs/apidocs", ["docs/apidocs/README.md"]) is None
    assert ships_change("services/user", ["docs/apidocs/src/app.ts"]) is None   # still never guessed


@pytest.mark.asyncio
async def test_trigger_discovery_reaches_values_under_the_argo_app_name():
    from src.app.build_targets import discover_deployments

    tree = ["team/pipelines/svc-apidocs/values.yaml", "team/svc-api/integ.integ-west/values.yaml",
            "team/svc-api/prod.prod-west/values.yaml", "team/other/integ/values.yaml"]
    searched = {}

    class GH:
        async def list_tree(self, repo, ref):
            return tree

        async def search_code_hits(self, q, scope, max_hits=8):
            searched["max_hits"] = max_hits
            return [{"repo": "acme/deploys", "path": "team/pipelines/svc-apidocs/values.yaml"}]

        async def fetch_files_at_ref(self, repo, ref, paths):
            return {p: PIPELINE for p in paths if p.endswith("svc-apidocs/values.yaml")}

    pr = {"repository": "acme/mono", "files_changed": [{"filename": "docs/apidocs/src/app.ts"}]}
    out = await discover_deployments(GH(), [pr], deployments_repos=["acme/deploys"])
    assert out["deploy_sources"]["acme/mono"] == {
        "integ.integ-west (svc-api)": "acme/deploys/team/svc-api/integ.integ-west/values.yaml",
        "prod.prod-west (svc-api)": "acme/deploys/team/svc-api/prod.prod-west/values.yaml"}
    assert out["deploy_services"]["acme/mono"]["integ.integ-west (svc-api)"]["context"] == "docs/apidocs"
    assert searched["max_hits"] >= 50


# --- risk profiles follow repo moves -------------------------------------------------------------------


def test_risk_profile_for_old_repo_names_matches_the_repo_they_moved_to(monkeypatch):
    from src.app import repo_moves
    from src.app.config import settings
    from src.app.risk_profiles import parse_profile

    monkeypatch.setattr(settings, "repo_moves", {"acme/sign.sender.envelope": {"repo": "acme/sign", "commit_map": "m.tsv"},
                                                 "acme/forms-ui": "acme/forms-mono"})
    repo_moves.clear_cache()
    prof = parse_profile("---\nname: Sign\nmatch:\n  repos: [\"sign.sender.envelope\"]\n---\nbody\n", Path("sign.md"))
    assert prof.matches("x", {"pull_requests": [{"repository": "acme/sign"}]})
    assert prof.matches("x", {"pull_requests": [{"url": "https://github.com/acme/sign/pull/53"}]})
    assert not prof.matches("x", {"pull_requests": [{"repository": "acme/forms-mono"}]})
    assert not prof.matches("x", {"pull_requests": [{"repository": "acme/signature"}]})
    monkeypatch.setattr(settings, "repo_moves", {})
    assert not prof.matches("x", {"pull_requests": [{"repository": "acme/sign"}]})


@needs_node
def test_sign_in_asset_prefix_allows_only_reads_under_the_exact_prefix():
    code = r"""
const ex = require(process.argv[1]);
const P = 'https://s3.amazonaws.com/integ-cdn.example.com/';
const plan = { allowed_hosts: ['integ-api.example.com'], idp_hosts: ['id-integ.example.com'], asset_prefixes: [P] };
const d = (method, url) => ex.routeDecision(plan, { method, url, hasAuth: false });
const W = P + 'login/widget/latest/dist/auth-widget-hosted.js';
process.stdout.write(JSON.stringify({
  get: d('GET', W), head: d('HEAD', W), query: d('GET', W + '?v=1'),
  post: d('POST', W), put: d('PUT', W), del: d('DELETE', W),
  otherBucket: d('GET', 'https://s3.amazonaws.com/other-bucket/x.js'),
  lookalike: d('GET', 'https://s3.amazonaws.com/integ-cdn.example.com.evil/x.js'),
  bareS3: d('GET', 'https://s3.amazonaws.com/x.js'),
  climb: d('GET', P + '../other-bucket/x.js'),
  encoded: d('GET', P + '%2e%2e/other-bucket/x.js'),
  slash: d('GET', P + '..%2fother-bucket/x.js'),
  http: d('GET', 'http://s3.amazonaws.com/integ-cdn.example.com/x.js'),
  none: ex.routeDecision({ allowed_hosts: [], idp_hosts: [] }, { method: 'GET', url: W, hasAuth: false }),
  bad: [P.slice(0, -1), 'http://x.example.com/a/', 'https://cdn-prod.example.com/a/', 'https://x.example.com/a/?q=1',
        'https://x.example.com/', P].map((p) => ex.assetPrefixProblem(p)),
  badPrefixIgnored: ex.routeDecision({ allowed_hosts: [], asset_prefixes: ['https://s3.amazonaws.com/'] },
                                      { method: 'GET', url: 'https://s3.amazonaws.com/any/x.js', hasAuth: false }),
}));
"""
    r = subprocess.run(["node", "-e", code, str(EXECUTOR)], capture_output=True, text=True, timeout=30)
    out = json.loads(r.stdout)
    assert out["get"] == out["head"] == out["query"] == "continue"
    for k in ("post", "put", "del", "otherBucket", "lookalike", "bareS3", "climb", "encoded", "slash", "http", "none",
              "badPrefixIgnored"):
        assert out[k] == "abort", k
    assert all(out["bad"][:5]) and out["bad"][5] is None


def test_asset_prefixes_reach_the_executor_and_bad_ones_are_refused():
    cfg = {"signin": {"asset_prefixes": ["https://s3.amazonaws.com/integ-cdn.example.com/"]}}
    assert api.asset_prefixes(cfg) == ["https://s3.amazonaws.com/integ-cdn.example.com/"]
    assert api.asset_prefixes({"signin": {}}) == []
    for bad in ["https://s3.amazonaws.com/", "http://s3.amazonaws.com/b/", "https://s3.amazonaws.com/prod-cdn/",
                "https://s3.amazonaws.com/b", "https://s3.amazonaws.com/b/?x=1"]:
        with pytest.raises(api.Refused):
            api.asset_prefixes({"signin": {"asset_prefixes": [bad]}})


# --- SK-3506: the sign-in widget, step by step ----------------------------------------------
# The harness serves the Okta Identity Engine screens from
# tests/fixtures/okta_oie_widget_screens.json (metadata as walked live once on
# 2026-12-21) and moves on only when the executor fills and presses the right things.

WIDGET_HAPPY = ["identifier:fill:t0:login", "identifier:click:t1", "choose_first:click:t2",
                "password:fill:t0:password", "password:click:t1", "choose_second:click:t0",
                "totp:fill:t0:totp-ok", "totp:click:t1"]


def _widget(scenario):
    r = subprocess.run(["node", str(HARNESS), str(EXECUTOR), scenario], capture_output=True, text=True, timeout=60)
    out = json.loads(r.stdout)
    assert "crash" not in out, out.get("crash")
    return out


@needs_node
def test_widget_full_sequence_password_then_authenticator_app_then_checks_run():
    out = _widget("widget")
    assert out["code"] == 0
    # Both accounts walk the same steps; Password is chosen first, then the authenticator app, never Email.
    assert out["widget"]["actions"] == WIDGET_HAPPY * 2
    assert out["widget"]["emailChosen"] is False
    assert not [e for e in out["emitted"] if "fatal" in e or "blocked" in e]
    assert {e["id"] for e in out["emitted"] if e.get("status")} >= {"b-own", "a-cross", "narrow"}
    # Exactly the two picks went through the authenticator-choice guard, per account.
    picks = [r for r in out["routed"] if r["url"].endswith("/idp/idx/challenge")]
    assert len(picks) == 4 and {r["decision"] for r in picks} == {"continue"}
    # Nothing the executor printed carries a login, password, TOTP secret or code.
    text = json.dumps(out["emitted"])
    for secret in ("a@x.test", "PW-A-secret", "PW-B-secret", "JBSWY3DPEHPK3PXP"):
        assert secret not in text


@needs_node
def test_widget_totp_gets_one_retry_with_the_next_window_code():
    out = _widget("widget_totp_retry")
    assert out["code"] == 0
    assert out["widget"]["actions"][:10] == WIDGET_HAPPY + ["totp_invalid:fill:t0:totp-ok", "totp_invalid:click:t1"]
    w = out["widget"]["totpWindows"]
    assert w[1] > w[0]       # never the same code twice


@needs_node
@pytest.mark.parametrize("scenario,reason,last_action", [
    ("widget_denied", "sign-in for a: step 'totp' - the sign-in page says: \"You are not allowed to access this app. "
                      "To request access, contact an admin.\" (id-integ.example.com/oauth2/v1/authorize)", "totp:click:t1"),
    ("widget_email_only", "sign-in for a: step 'choose-authenticator' - no usable option (offered: Email); email, SMS, "
                          "phone and push are never chosen (id-integ.example.com/oauth2/v1/authorize)", "password:click:t1"),
    ("widget_no_submit", "sign-in for a: step 'password' - no submit button matched (id-integ.example.com/oauth2/v1/authorize)",
     "choose_first:click:t2"),
    ("widget_bad_password", "sign-in for a: step 'password' - the sign-in page says: \"Password is incorrect\" "
                            "(id-integ.example.com/oauth2/v1/authorize)", "password:click:t1"),
    ("widget_stuck", "sign-in for a: step 'identifier' - no known field, button or option on the page (heading: Something new) "
                     "(id-integ.example.com/oauth2/v1/authorize)", "identifier:click:t1"),
    ("widget_iframe", "sign-in for a: step 'first screen' - no known field, button or option on the page (heading: none); "
                      "the only visible form may be inside an iframe (id-integ.example.com/widget/frame), which is not "
                      "supported (id-integ.example.com/oauth2/v1/authorize)", None),
])
def test_widget_stops_name_the_step_and_the_page_never_a_value(scenario, reason, last_action):
    out = _widget(scenario)
    assert out["code"] == 4
    assert [e["fatal"] for e in out["emitted"] if "fatal" in e] == [reason]
    acts = out["widget"]["actions"]
    assert (acts[-1] if acts else None) == last_action
    assert out["widget"]["emailChosen"] is False
    assert not [e for e in out["emitted"] if e.get("status")]          # no check ran
    assert "PW-A-secret" not in reason and "a@x.test" not in reason


@needs_node
def test_widget_an_authenticator_the_executor_did_not_choose_is_blocked():
    out = _widget("widget_self_challenge")
    blocked = [e["blocked"] for e in out["emitted"] if "blocked" in e]
    assert blocked == ["POST id-integ.example.com/idp/idx/challenge (an authenticator the executor did not choose)"] * 2
    assert out["code"] == 0 and out["widget"]["actions"] == WIDGET_HAPPY * 2


@needs_node
def test_classify_screen_rules():
    code = r"""
const ex = require(process.argv[1]);
const S = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8')).screens;
const st = (o) => Object.assign({ hasLogin: true, hasPassword: true, hasTotp: true, identifierSent: 0, passwordSent: false,
  totpTries: 0, picked: [], last: null }, o);
const c = (scr, o) => { const d = ex.classifyScreen(scr, st(o)); return [d.step, d.do, d.reason || d.name || null]; };
process.stdout.write(JSON.stringify({
  passkeyIgnored: c(S.identifier),
  noLoginSession: c(S.identifier, { hasLogin: false }),
  firstPick: c(S.choose_first),
  secondPick: c(S.choose_second, { passwordSent: true }),
  noTotpSecret: c(S.choose_second, { passwordSent: true, hasTotp: false }),
  totpNoSecret: c(S.totp, { hasTotp: false }),
  passwordAgain: c(S.password, { passwordSent: true }),
  emailCodePage: c(Object.assign({}, S.totp, { headings: ['Verify with your email'] })),
  pushPage: c(Object.assign({}, S.totp, { inputs: [], submits: [], headings: ['Get a push notification'] })),
  totpNoError: c(S.totp, { totpTries: 1 }),
  routeSendCode: ex.routeDecision({ allowed_hosts: [], idp_hosts: ['id-integ.example.com'] },
    { method: 'POST', url: 'https://id-integ.example.com/idp/idx/challenge/resend', hasAuth: false }),
  idx: [ex.idxChallenge({ idp_hosts: ['id-integ.example.com'] }, 'POST', 'https://id-integ.example.com/idp/idx/challenge'),
        ex.idxChallenge({ idp_hosts: ['id-integ.example.com'] }, 'POST', 'https://id-integ.example.com/idp/idx/challenge/answer'),
        ex.idxChallenge({ idp_hosts: [] }, 'POST', 'https://acme.okta.com/idp/idx/challenge'),
        ex.idxChallenge({ idp_hosts: ['id-integ.example.com'] }, 'GET', 'https://id-integ.example.com/idp/idx/challenge')],
}));
"""
    r = subprocess.run(["node", "-e", code, str(EXECUTOR), str(ROOT / "tests/fixtures/okta_oie_widget_screens.json")],
                       capture_output=True, text=True, timeout=30)
    out = json.loads(r.stdout)
    assert out["passkeyIgnored"] == ["identifier", "fill", None]
    assert out["noLoginSession"][1] == "stop" and "session was expected" in out["noLoginSession"][2]
    assert out["firstPick"] == ["choose-authenticator", "pick", "Password"]
    assert out["secondPick"] == ["choose-authenticator", "pick", "Google Authenticator"]
    assert out["noTotpSecret"][1] == "stop" and "offered: Google Authenticator, Email" in out["noTotpSecret"][2]
    assert out["totpNoSecret"][:2] == ["totp", "stop"]
    assert out["passwordAgain"][:2] == ["password", "stop"]
    assert out["emailCodePage"][:2] == ["totp", "stop"] and "not an authenticator app" in out["emailCodePage"][2]
    assert out["pushPage"][:2] == ["challenge", "stop"]
    assert out["totpNoError"][:2] == ["totp", "stop"]     # a second code only after the page said the first was wrong
    assert out["routeSendCode"] == "abort"
    assert out["idx"] == [True, False, True, False]


def test_run_executor_scrubs_logins_and_totp_secrets_from_a_stop():
    def run(argv, **kw):
        out = [{"fatal": "sign-in for a: step 'identifier' - a.person@x.test / JBSWY3DPEHPK3PXP"}]
        return SimpleNamespace(returncode=4, stdout="\n".join(json.dumps(o) for o in out), stderr="")

    with pytest.raises(api.ExecutorStopped) as e:
        api.run_executor({"requests": []}, {"a": {"login": "a.person@x.test", "password": "pw-secret-123",
                                                  "totp": "JBSWY3DPEHPK3PXP"}}, run=run)
    assert "a.person" not in str(e.value) and "JBSWY3DPEHPK3PXP" not in str(e.value)


# --- the widget's submit button (mint-mcp-token "step 'identifier' - no submit button matched") ---------
# tests/fixtures/okta_widget_submit_buttons.json: sanitized form snapshots, the
# live identifier page of 2026-12-30 among them, with what screenOf() read from each.

SUBMIT_FIXTURE = ROOT / "tests/fixtures/okta_widget_submit_buttons.json"
SUBMIT_CASES = json.loads(SUBMIT_FIXTURE.read_text())["cases"]


@needs_node
def test_submit_button_is_the_widgets_own_and_never_a_way_out_or_another_idp():
    code = r"""
const ex = require(process.argv[1]);
const cases = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8')).cases;
const st = { hasLogin: true, hasPassword: true, hasTotp: true, identifierSent: 0, passwordSent: false, totpTries: 0, picked: [], last: null };
const out = {};
for (const [k, c] of Object.entries(cases)) {
  const p = ex.submitOf(c.screen.submits);
  const d = ex.classifyScreen(c.screen, st);
  out[k] = { submit: p.submit ? p.submit.text : null, act: p.submit ? p.submit.act : null, pending: p.pending,
    do: d.do, dSubmit: d.submit || null, force: d.force === undefined ? null : d.force, reason: d.reason || null };
}
process.stdout.write(JSON.stringify(out));
"""
    r = subprocess.run(["node", "-e", code, str(EXECUTOR), str(SUBMIT_FIXTURE)], capture_output=True, text=True, timeout=30)
    out = json.loads(r.stdout)
    for name, case in SUBMIT_CASES.items():
        got, want = out[name], case["expect"]
        assert got["submit"] == want["submit"], name
        assert got["pending"] == want["pending"], name
        assert got["do"] == want["do"], name
        if want["do"] == "fill":
            assert got["dSubmit"] == got["act"] and got["force"] == want["force"], name
    # The live page: Next (input[type=submit][data-type=save]), aria-disabled, so pressed with the force fallback.
    assert out["identifier_live"]["force"] is True
    # Disabled for a moment: wait, never stop; nothing pressable at all: stop with the old message.
    assert out["identifier_loading"]["reason"] == "no submit button matched (it stayed disabled)"
    assert out["only_wrong_buttons"]["reason"] == "no submit button matched"


@needs_node
def test_submit_rows_rank_save_over_name_over_bare_submit_and_skip_links_and_toggles():
    code = r"""
const ex = require(process.argv[1]);
const b = (o) => Object.assign({ text: '', tag: 'button', type: 'submit', dataType: '', dataSe: '', cls: '', role: '', inForm: true,
  disabled: false, ariaDisabled: false }, o);
const pick = (rows) => { const p = ex.submitOf(rows); return p.submit ? p.submit.act : (p.pending ? 'pending' : null); };
process.stdout.write(JSON.stringify({
  saveWins: pick([b({ text: 'Sign in', act: 'a' }), b({ text: 'Next', dataType: 'save', tag: 'input', act: 'b' })]),
  nameWins: pick([b({ act: 'a' }), b({ text: 'Verify', act: 'b' })]),
  legacyRow: pick([{ text: 'Next', act: 'a' }]),
  linkNever: pick([b({ text: 'Next', tag: 'a', act: 'a' })]),
  checkboxNever: pick([b({ text: 'Next', role: 'checkbox', act: 'a' })]),
  socialSave: pick([b({ text: 'Sign in with Google', dataType: 'save', act: 'a' })]),
  socialClass: pick([b({ text: 'Next', cls: 'button social-auth-button', act: 'a' })]),
  otherNamedSubmit: pick([b({ text: 'Select', act: 'a' }), b({ text: 'Unlock account', act: 'b' })]),
  sendNever: pick([b({ text: 'Send me an email', dataType: 'save', act: 'a' })]),
  disabledThenEnabled: pick([b({ text: 'Next', disabled: true, act: 'a' }), b({ text: 'Verify', act: 'b' })]),
  onlyDisabled: pick([b({ text: 'Next', disabled: true, act: 'a' })]),
  disabledWrongOne: pick([b({ text: 'Back to sign in', disabled: true, act: 'a' })]),
}));
"""
    r = subprocess.run(["node", "-e", code, str(EXECUTOR)], capture_output=True, text=True, timeout=30)
    assert json.loads(r.stdout) == {
        "saveWins": "b", "nameWins": "b", "legacyRow": "a", "linkNever": None, "checkboxNever": None,
        "socialSave": None, "socialClass": None, "otherNamedSubmit": None, "sendNever": None,
        "disabledThenEnabled": "b", "onlyDisabled": "pending", "disabledWrongOne": None,
    }


def test_submit_retry_first_click_does_not_wait_for_navigation():
    # A navigation started by the short first click must not make it wait 10 s and throw into the forced retry.
    src = EXECUTOR.read_text()
    assert "loc(d.submit).click({ timeout: 3000, noWaitAfter: true })" in src
    assert "loc(d.submit).click({ timeout: 10000, force: true })" in src


@needs_node
def test_widget_waits_out_a_submit_that_renders_disabled_first():
    out = _widget("widget_slow_submit")
    assert out["code"] == 0
    assert out["widget"]["actions"] == WIDGET_HAPPY * 2


@needs_node
def test_widget_stops_when_the_submit_never_enables_and_presses_nothing():
    out = _widget("widget_disabled_submit")
    assert out["code"] == 4
    assert [e["fatal"] for e in out["emitted"] if "fatal" in e] == [
        "sign-in for a: step 'identifier' - no submit button matched (it stayed disabled) "
        "(id-integ.example.com/oauth2/v1/authorize)"]
    assert out["widget"]["actions"] == []


def _playwright_for_tests():
    import os
    pw = os.environ.get("UAT_PLAYWRIGHT")
    return pw if pw and Path(pw).exists() and shutil.which("node") else None


@pytest.mark.skipif(_playwright_for_tests() is None, reason="needs node and a Playwright install in UAT_PLAYWRIGHT")
def test_screen_of_reads_each_snapshot_the_way_the_fixture_records_it():
    code = r"""
const ex = require(process.argv[1]);
const { chromium } = require(process.argv[3]);
const cases = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8')).cases;
(async () => {
  const b = await chromium.launch({ headless: true });
  const p = await b.newPage();
  const out = {};
  for (const [k, c] of Object.entries(cases)) {
    await p.setContent(`<!doctype html><body>${c.html}</body>`);
    const s = await p.evaluate(ex.screenOf, { tpbScreen: true });
    out[k] = { inputs: s.inputs, submits: s.submits, options: s.options, headings: s.headings, errors: s.errors };
  }
  await b.close();
  process.stdout.write(JSON.stringify(out));
})();
"""
    r = subprocess.run(["node", "-e", code, str(EXECUTOR), str(SUBMIT_FIXTURE), _playwright_for_tests()],
                       capture_output=True, text=True, timeout=120)
    out = json.loads(r.stdout)
    for name, case in SUBMIT_CASES.items():
        assert out[name] == case["screen"], name


# --- the consent page (mint-mcp-token "step 'password' - no known field ... wants to access") -----------
# tests/fixtures/okta_consent_pages.json: the live granular consent page of
# 2026-12-30 (sanitized) and variants built from it, with what screenOf() read.

CONSENT_FIXTURE = ROOT / "tests/fixtures/okta_consent_pages.json"
CONSENT_CASES = json.loads(CONSENT_FIXTURE.read_text())["cases"]
MCP_ALLOWED = ["openid", "digisign.envelopes.read", "digisign.envelopes", "digisign.envelopes.send"]


@needs_node
def test_consent_allows_only_listed_scopes_and_only_presses_allow():
    code = r"""
const ex = require(process.argv[1]);
const cases = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8')).cases;
const allowed = JSON.parse(process.argv[3]);
const st = (o) => Object.assign({ hasLogin: true, hasPassword: true, hasTotp: true, identifierSent: 1, passwordSent: true,
  totpTries: 1, picked: ['password', 'authenticator app'], last: 'totp', allowedScopes: allowed, consentSent: false }, o);
const out = {};
for (const [k, c] of Object.entries(cases)) {
  const d = ex.classifyScreen(c.screen, st());
  const pressed = d.submit ? c.screen.submits.find((b) => b.act === d.submit) : null;
  out[k] = { step: d.step, do: d.do, submit: pressed ? pressed.text : null, reason: d.reason || null, scopes: d.scopes || null,
    fields: d.fields || null };
}
const live = cases.consent_live.screen;
out.noAllowList = ex.classifyScreen(live, st({ allowedScopes: null }));
out.cameBack = ex.classifyScreen(live, st({ consentSent: true }));
out.narrowList = ex.classifyScreen(live, st({ allowedScopes: ['openid', 'digisign.envelopes.read'] }));
out.allowOf = [
  ex.allowOf([{ text: "Don't Allow", tag: 'input', type: 'submit', dataType: 'save', act: 'a' }]).submit,
  ex.allowOf([{ text: 'Allow', tag: 'a', act: 'a' }]).submit,
  ex.allowOf([{ text: 'Allow', tag: 'button', type: 'button', dataType: 'cancel', act: 'a' }]).submit,
  ex.allowOf([{ text: 'Allow', tag: 'button', role: 'checkbox', act: 'a' }]).submit,
  ex.allowOf([{ text: 'Allow', tag: 'button', cls: 'social-auth-button', act: 'a' }]).submit,
  (ex.allowOf([{ text: 'Allow', tag: 'button', act: 'a' }]).submit || {}).act,
];
process.stdout.write(JSON.stringify(out));
"""
    r = subprocess.run(["node", "-e", code, str(EXECUTOR), str(CONSENT_FIXTURE), json.dumps(MCP_ALLOWED)],
                       capture_output=True, text=True, timeout=30)
    out = json.loads(r.stdout)
    for name, case in CONSENT_CASES.items():
        got, want = out[name], case["expect"]
        assert got["step"] == "consent", name
        assert got["do"] == want["do"], name
        assert got["submit"] == want["submit"], name
        if "reason_has" in want:
            assert want["reason_has"] in got["reason"], name
        if want["do"] == "fill":
            assert got["fields"] == [] and got["scopes"] == want["scopes"], name
    # The live page: every scope is listed, so Allow Access (never Cancel) is pressed with nothing typed.
    assert out["consent_live"]["submit"] == "Allow Access"
    assert out["noAllowList"]["do"] == "stop" and "no allowed scope list" in out["noAllowList"]["reason"]
    assert out["cameBack"]["do"] == "stop" and "came back after Allow Access" in out["cameBack"]["reason"]
    assert out["narrowList"]["do"] == "stop"
    assert "digisign.envelopes, digisign.envelopes.send" in out["narrowList"]["reason"]
    assert out["allowOf"] == [None, None, None, None, None, "a"]


@needs_node
def test_drive_widget_presses_allow_once_on_the_consent_page_and_then_leaves():
    code = r"""
const ex = require(process.argv[1]);
const cases = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8')).cases;
const allowed = JSON.parse(process.argv[3]);
const run = async (screen, opts) => {
  let url = 'https://id-integ.example.com/oauth2/v1/authorize';
  const actions = [];
  let t = 0;
  const page = {
    url: () => url,
    evaluate: async () => JSON.parse(JSON.stringify(screen)),
    waitForTimeout: async (ms) => { t += ms; },
    locator: (sel) => ({ first: () => ({
      click: async () => { actions.push(`click ${sel}`); url = 'https://app.example.com/callback?code=x'; },
      fill: async () => { actions.push(`fill ${sel}`); },
    }) }),
  };
  const stop = await ex.driveWidget(page, (u) => u.startsWith('https://id-integ.example.com/'), { login: 'l', password: 'p', totp: '' },
    {}, Object.assign({ now: () => t, stepTimeoutMs: 2000, signinTimeoutMs: 10000 }, opts));
  return { stop, actions };
};
(async () => {
  process.stdout.write(JSON.stringify({
    allowed: await run(cases.consent_live.screen, { allowedScopes: allowed }),
    extra: await run(cases.consent_extra_scope.screen, { allowedScopes: allowed }),
    none: await run(cases.consent_live.screen, {}),
  }));
})();
"""
    r = subprocess.run(["node", "-e", code, str(EXECUTOR), str(CONSENT_FIXTURE), json.dumps(MCP_ALLOWED)],
                       capture_output=True, text=True, timeout=30)
    out = json.loads(r.stdout)
    assert out["allowed"] == {"stop": None, "actions": ['click [data-tpb-act="t1"]']}
    assert out["extra"]["actions"] == [] and out["extra"]["stop"].startswith("step 'consent' - the consent page asks for scopes outside")
    assert out["none"]["actions"] == [] and "no allowed scope list" in out["none"]["stop"]


@pytest.mark.skipif(_playwright_for_tests() is None, reason="needs node and a Playwright install in UAT_PLAYWRIGHT")
def test_screen_of_reads_each_consent_snapshot_the_way_the_fixture_records_it():
    code = r"""
const ex = require(process.argv[1]);
const { chromium } = require(process.argv[3]);
const cases = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8')).cases;
(async () => {
  const b = await chromium.launch({ headless: true });
  const p = await b.newPage();
  const out = {};
  for (const [k, c] of Object.entries(cases)) {
    await p.setContent(`<!doctype html><body>${c.html}</body>`);
    const s = await p.evaluate(ex.screenOf, { tpbScreen: true });
    out[k] = { inputs: s.inputs, submits: s.submits, options: s.options, headings: s.headings, errors: s.errors, consent: s.consent || null };
  }
  await b.close();
  process.stdout.write(JSON.stringify(out));
})();
"""
    r = subprocess.run(["node", "-e", code, str(EXECUTOR), str(CONSENT_FIXTURE), _playwright_for_tests()],
                       capture_output=True, text=True, timeout=120)
    out = json.loads(r.stdout)
    for name, case in CONSENT_CASES.items():
        assert out[name] == case["screen"], name


def test_consent_fixture_carries_no_login_token_or_server_id():
    text = CONSENT_FIXTURE.read_text()
    assert "@" not in text and "eyJ" not in text and "aus2" not in text and "***" not in text
