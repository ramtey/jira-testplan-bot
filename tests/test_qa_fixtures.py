"""n75 `testplan qa-fixtures-check`: read-only, and unknown is never missing.

Vault goes through a stub runner (the wrapper's check/caps/ls answers); HTTP
through httpx.MockTransport. Every call is recorded so the tests can pin that
the verifier never asks Vault for a value or a login, and never sends a
non-GET request.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from src.app import qa_fixtures as qf
from src.app.config import settings
from src.cli.main import app

TOKEN = "eyJ-secret-bearer-123"


@pytest.fixture(autouse=True)
def _settings(monkeypatch, tmp_path):
    script = tmp_path / "vault-safe.sh"
    script.write_text("#!/bin/sh\nexit 99\n")
    script.chmod(0o700)
    mint = tmp_path / "mint.sh"
    mint.write_text("#!/bin/sh\nexit 99\n")
    mint.chmod(0o700)
    for k, v in {
        "uat_preflight_vault_script": str(script), "qa_fixture_mint_script": str(mint),
        "qa_fixture_mcp_identities": "cred-a,cred-b", "qa_fixture_mcp_cred_keychain": "",
        "qa_fixture_sso_binding_path": "ci-mount/app/places", "qa_fixture_sso_binding_group": "SSO-Group",
        "qa_fixture_coach_vault_path": "mob/handoff/coach-qa", "qa_fixture_coach_health_url": "",
        "qa_fixture_digisign_api_base": "", "qa_fixture_digisign_token_file": "",
        "qa_fixture_digisign_token_keychain": "", "qa_fixture_digisign_template_id": "",
        "qa_fixture_digisign_envelope_id": "", "qa_fixture_digisign_owner": "owner2",
        "qa_fixture_digisign_mint_identity": "", "qa_fixture_digisign_mint_template_id": "",
        "qa_fixture_digisign_mint_envelope_id": "", "qa_fixture_digisign_mcp_url": "", "qa_cleanup_mcp_url": "",
        "qa_cleanup_state_file": str(tmp_path / "cleanup.json"),
    }.items():
        monkeypatch.setattr(settings, k, v)
    monkeypatch.setattr(qf, "MINT_STATE", str(tmp_path / "mint-last.json"))


class Stub:
    """Answers the Vault wrapper, the mint script and `security` by argv."""

    def __init__(self, check=(0, "vault npe: ok, ttl 1h00m (3600s)", ""), caps=None, ls=None, mint=None,
                 keychain=0):
        self.check, self.caps, self.ls, self.mint, self.keychain = check, caps or {}, ls or {}, mint or {}, keychain
        self.calls: list[list[str]] = []

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        if argv[0] == "security":
            return self.keychain, "", ""
        if argv[-1] == "--check":
            return self.mint.get(argv[1], (99, "", ""))
        cmd = argv[2]
        if cmd == "check":
            return self.check
        if cmd == "caps":
            return self.caps.get(f"{argv[3]}/{argv[4]}", (0, "deny\n", ""))
        if cmd == "ls":
            return self.ls.get(f"{argv[3]}/{argv[4]}", (0, "Keys\n----\n", ""))
        raise AssertionError(f"unexpected Vault command {argv}")

    def vault_cmds(self):
        return {c[2] for c in self.calls if c[0] != "security" and c[-1] != "--check"}


def _vault_only(stub, **kw):
    return qf.check_all(["mcp-auth-creds", "sso-vault-binding", "coach-qa-account"], runner=stub, **kw)


def _by_id(report):
    return {f["id"]: f for f in report["fixtures"]}


# --------------------------------------------------------------- Vault -----

def test_expired_vault_token_makes_every_vault_fixture_unknown_never_missing():
    stub = Stub(check=(3, "vault npe: no valid token (expired or not logged in)", ""),
                mint={"cred-a": (3, "mint-mcp-token: unknown: Vault token missing or expired", ""),
                      "cred-b": (3, "mint-mcp-token: unknown: Vault token missing or expired", "")})
    report = _vault_only(stub)
    fx = _by_id(report)
    assert {f["state"] for f in fx.values()} == {"unknown"}
    assert "expired" in fx["sso-vault-binding"]["reason"] or "signs in" in fx["sso-vault-binding"]["reason"]
    assert report["exit_code"] == qf.EXIT_UNKNOWN
    # Only check: no caps, no ls, and never login/keys/hash/exec/set.
    assert stub.vault_cmds() == {"check"}


def test_vault_unreachable_is_unknown():
    stub = Stub(check=(4, "vault npe: Vault unreachable (VPN down?)", ""))
    assert _by_id(_vault_only(stub))["coach-qa-account"]["state"] == "unknown"


def test_coach_account_listed_is_present_and_caps_are_shown():
    stub = Stub(ls={"mob/handoff": (0, "Keys\n----\nshared-login\ncoach-qa\n", "")},
                caps={"mob/handoff/coach-qa": (0, "read, list\n", "")})
    fx = _by_id(qf.check_all(["coach-qa-account"], runner=stub))["coach-qa-account"]
    assert fx["state"] == "present"
    assert any("read, list" in d for d in fx["details"])
    assert stub.vault_cmds() <= {"check", "ls", "caps"}


@pytest.mark.parametrize("answer,state", [
    ((0, "Keys\n----\nshared-login\nfish\n", ""), "missing"),
    ((2, "", "No value found at mob/metadata/handoff\n"), "missing"),
    ((2, "", "Error listing mob/metadata/handoff: Code: 403. Errors: * permission denied\n"), "unknown"),
    ((None, "", "timed out after 25s"), "unknown"),
    ((3, "", "vault token expired"), "unknown"),
])
def test_coach_account_listing_outcomes(answer, state):
    stub = Stub(ls={"mob/handoff": answer})
    assert _by_id(qf.check_all(["coach-qa-account"], runner=stub))["coach-qa-account"]["state"] == state


def test_unregistered_coach_path_is_missing_without_any_vault_call(monkeypatch):
    monkeypatch.setattr(settings, "qa_fixture_coach_vault_path", "")
    stub = Stub()
    fx = _by_id(qf.check_all(["coach-qa-account"], runner=stub))["coach-qa-account"]
    assert fx["state"] == "missing" and "not registered" in fx["reason"]
    assert stub.vault_cmds() <= {"check"}


@pytest.mark.parametrize("caps,state", [
    ((0, "read, list\n", ""), "present"),
    ((0, "deny\n", ""), "missing"),
    ((0, "garbage words\n", ""), "unknown"),
    ((1, "", "boom"), "unknown"),
])
def test_sso_binding_from_caps(caps, state):
    stub = Stub(caps={"ci-mount/app/places": caps})
    fx = _by_id(qf.check_all(["sso-vault-binding"], runner=stub))["sso-vault-binding"]
    assert fx["state"] == state
    if state == "missing":
        assert "SSO-Group" in fx["reason"] and "deny" in fx["reason"]


# ----------------------------------------------------------- MCP creds -----

def test_mcp_creds_follow_the_mint_scripts_check_exit_codes(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "qa_fixture_mcp_cred_keychain", "cred-a=svc-a,cred-b=svc-b")
    (tmp_path / "mint-last.json").write_text(json.dumps(
        [{"identity": "cred-a", "outcome": "signin_blocked", "at": "2026-12-29 08:10 PST",
          "reason": "step 'choose-authenticator' - no usable option (offered: Touch or FaceID)"}]))
    stub = Stub(mint={"cred-a": (0, "mint-mcp-token: creds listed at m/qa/cred-a\n", ""),
                      "cred-b": (4, "mint-mcp-token: missing creds: cred-b is not listed under m/qa\n", "")})
    fx = _by_id(qf.check_all(["mcp-auth-creds"], runner=stub))["mcp-auth-creds"]
    assert fx["state"] == "missing" and "cred-b" in fx["reason"]
    assert any(d.startswith("cred-a: present") and "in Keychain" in d for d in fx["details"])
    assert any("last mint: cred-a signin_blocked" in d and "Touch or FaceID" in d for d in fx["details"])
    # The keychain lookup is attribute-only: never -w.
    assert all("-w" not in c for c in stub.calls if c[0] == "security")


def test_mcp_creds_unconfigured_mint_is_unknown():
    stub = Stub(mint={"cred-a": (2, "mint-mcp-token: not configured: no Vault path for 'cred-a'", ""),
                      "cred-b": (0, "ok", "")})
    fx = _by_id(qf.check_all(["mcp-auth-creds"], runner=stub))["mcp-auth-creds"]
    assert fx["state"] == "unknown" and "not configured" in " ".join(fx["details"])


# ------------------------------------------------------------ DigiSign -----

def _transport(routes, seen):
    def handler(request: httpx.Request):
        seen.append((request.method, request.url.path, request.headers.get("authorization")))
        assert request.method == "GET"
        status, body = routes.get(request.url.path, (404, {"code": "NOT_FOUND"}))
        return httpx.Response(status, json=body)
    return httpx.MockTransport(handler)


@pytest.fixture
def digisign(monkeypatch, tmp_path):
    tok = tmp_path / "owner.token"
    tok.write_text(TOKEN + "\n")
    tok.chmod(0o600)
    monkeypatch.setattr(settings, "qa_fixture_digisign_api_base", "https://ds-integ.example.com/api/v1")
    monkeypatch.setattr(settings, "qa_fixture_digisign_token_file", str(tok))
    monkeypatch.setattr(settings, "qa_fixture_digisign_template_id", "tpl1")
    monkeypatch.setattr(settings, "qa_fixture_digisign_envelope_id", "env1")
    return tok


GOOD = {
    "/api/v1/templates": (200, {"items": [{"id": "tpl1"}]}),
    "/api/v1/templates/tpl1/recipients": (200, {"items": [{"roleName": "Seller", "signingOrder": 1},
                                                           {"roleName": "Buyer", "signingOrder": 2},
                                                           {"roleName": "Agent", "type": "cc", "signingOrder": 3}]}),
    "/api/v1/envelopes/env1": (200, {"id": "env1", "status": "Sent"}),
    "/api/v1/envelopes/env1/recipients": (200, [{"signingOrder": 1}, {"signingOrder": 2}]),
}


def test_digisign_present_with_gets_only_and_the_token_never_in_the_report(digisign):
    seen = []
    report = qf.check_all(["digisign-fixtures"], transport=_transport(GOOD, seen))
    fx = _by_id(report)["digisign-fixtures"]
    assert fx["state"] == "present", fx
    assert {m for m, _, _ in seen} == {"GET"}
    assert all(a == f"Bearer {TOKEN}" for _, _, a in seen)
    assert TOKEN not in json.dumps(report)
    assert report["exit_code"] == qf.EXIT_OK


def test_digisign_no_templates_and_nothing_registered_is_missing(digisign, monkeypatch):
    monkeypatch.setattr(settings, "qa_fixture_digisign_template_id", "")
    monkeypatch.setattr(settings, "qa_fixture_digisign_envelope_id", "")
    fx = _by_id(qf.check_all(["digisign-fixtures"], transport=_transport(
        {"/api/v1/templates": (200, {"items": []})}, [])))["digisign-fixtures"]
    assert fx["state"] == "missing"
    assert "0 template(s)" in " ".join(fx["details"])


@pytest.mark.parametrize("routes,state,needle", [
    ({**GOOD, "/api/v1/templates": (401, {})}, "unknown", "401"),
    ({**GOOD, "/api/v1/templates": (503, {})}, "unknown", "503"),
    ({**GOOD, "/api/v1/templates/tpl1/recipients": (404, {})}, "missing", "not found"),
    ({**GOOD, "/api/v1/templates/tpl1/recipients": (200, {"items": [{"signingOrder": 1}, {"signingOrder": 1}]})},
     "missing", "2 roles in 2 orders"),
    ({**GOOD, "/api/v1/templates/tpl1/recipients": (200, {"items": [{"name": "x"}, {"name": "y"}]})},
     "unknown", "no signing order"),
    ({**GOOD, "/api/v1/envelopes/env1": (200, {"status": "Completed"})}, "missing", "Completed"),
    ({**GOOD, "/api/v1/envelopes/env1": (200, {"status": "Weird"})}, "unknown", "not recognised"),
    ({**GOOD, "/api/v1/envelopes/env1/recipients": (403, {})}, "unknown", "403"),
])
def test_digisign_outcomes(digisign, routes, state, needle):
    fx = _by_id(qf.check_all(["digisign-fixtures"], transport=_transport(routes, [])))["digisign-fixtures"]
    assert fx["state"] == state, fx
    assert needle in fx["reason"] + " ".join(fx["details"])


def test_digisign_list_404_is_unknown_not_missing(digisign):
    # A 404 on the list call means the base path is wrong, not that nothing exists.
    fx = _by_id(qf.check_all(["digisign-fixtures"], transport=_transport({}, [])))["digisign-fixtures"]
    assert fx["state"] == "unknown"


def test_digisign_token_file_not_600_is_not_read(digisign):
    digisign.chmod(0o644)
    seen = []
    fx = _by_id(qf.check_all(["digisign-fixtures"], transport=_transport(GOOD, seen)))["digisign-fixtures"]
    assert fx["state"] == "unknown" and "not mode 600" in fx["reason"] and not seen


def test_digisign_production_host_is_refused(digisign, monkeypatch):
    monkeypatch.setattr(settings, "qa_fixture_digisign_api_base", "https://digisign-prod.example.com/api/v1")
    seen = []
    fx = _by_id(qf.check_all(["digisign-fixtures"], transport=_transport(GOOD, seen)))["digisign-fixtures"]
    assert fx["state"] == "unknown" and "production" in fx["reason"] and not seen


def test_digisign_unconfigured_is_missing_as_not_registered():
    fx = _by_id(qf.check_all(["digisign-fixtures"]))["digisign-fixtures"]
    assert fx["state"] == "missing" and "not registered" in fx["reason"]


# --- real integ shapes (sanitized skeletons read 2026-12-30; see the fixture's _note) ---

SHAPES = json.loads((Path(__file__).parent / "fixtures" / "digisign_integ_shapes.json").read_text())
REAL_TID, REAL_EID = "6b353ef926226fa443f4a4ce", "d163ca7f-0e93-4d33-861e-f711ce53e8ca"


def _real_routes(**over):
    routes = {
        "/api/templates": SHAPES["templates"],
        f"/api/templates/{REAL_TID}/recipients": SHAPES["template_recipients"],
        f"/api/envelopes/{REAL_EID}": SHAPES["envelope"],
        f"/api/envelopes/{REAL_EID}/recipients": SHAPES["envelope_recipients_v2"],
    }
    routes.update({f"/api/{k}": v for k, v in over.items()})
    return routes


def _real_transport(routes, seen):
    """Like integ: envelope recipients answer 400 UnsupportedApiVersion unless api-version=2.0."""
    def handler(request: httpx.Request):
        seen.append((request.method, request.url.path, dict(request.url.params)))
        assert request.method == "GET"
        path = request.url.path
        if path.endswith("/recipients") and "/envelopes/" in path \
                and request.url.params.get("api-version") != "2.0":
            return httpx.Response(400, json=SHAPES["envelope_recipients_v1_error"])
        if path not in routes:
            return httpx.Response(404, json={"code": "NOT_FOUND"})
        return httpx.Response(200, json=routes[path])
    return httpx.MockTransport(handler)


@pytest.fixture
def real_digisign(digisign, monkeypatch):
    monkeypatch.setattr(settings, "qa_fixture_digisign_api_base", "https://integ-ds.example.com/api")
    monkeypatch.setattr(settings, "qa_fixture_digisign_template_id", REAL_TID)
    monkeypatch.setattr(settings, "qa_fixture_digisign_envelope_id", REAL_EID)


def test_real_shapes_two_signer_template_and_sent_two_group_envelope_are_present(real_digisign):
    seen = []
    report = qf.check_all(["digisign-fixtures"], transport=_real_transport(_real_routes(), seen))
    fx = _by_id(report)["digisign-fixtures"]
    assert fx["state"] == "present", fx
    details = " ".join(fx["details"])
    assert "2 signer roles" in details and "no signing order" in details
    assert "InProgress, signing orders [0, 1]" in details
    assert {m for m, _, _ in seen} == {"GET"}
    assert (f"/api/envelopes/{REAL_EID}/recipients", {"api-version": "2.0"}) in [(p, q) for _, p, q in seen]
    assert TOKEN not in json.dumps(report)


def test_real_shapes_one_signer_role_template_is_missing(real_digisign):
    one = SHAPES["template_recipients"][:1]
    fx = _by_id(qf.check_all(["digisign-fixtures"], transport=_real_transport(
        _real_routes(**{f"templates/{REAL_TID}/recipients": one}), [])))["digisign-fixtures"]
    assert fx["state"] == "missing", fx
    assert "1 signer role(s); needs 2 signer roles" in fx["reason"]


def test_real_shapes_one_signing_group_envelope_is_missing(real_digisign):
    same = [dict(r, group=dict(r["group"], order=0)) for r in SHAPES["envelope_recipients_v2"]]
    fx = _by_id(qf.check_all(["digisign-fixtures"], transport=_real_transport(
        _real_routes(**{f"envelopes/{REAL_EID}/recipients": same}), [])))["digisign-fixtures"]
    assert fx["state"] == "missing" and "signing orders [0]; needs 2" in fx["reason"], fx


def test_real_shapes_completed_envelope_inside_result_is_missing(real_digisign):
    env = json.loads(json.dumps(SHAPES["envelope"]))
    env["result"]["status"] = "Completed"
    fx = _by_id(qf.check_all(["digisign-fixtures"], transport=_real_transport(
        _real_routes(**{f"envelopes/{REAL_EID}": env}), [])))["digisign-fixtures"]
    assert fx["state"] == "missing" and "is Completed" in fx["reason"], fx


@pytest.mark.parametrize("over,needle", [
    ({f"templates/{REAL_TID}/recipients": [{"id": "r1", "role": "Notary"}, {"id": "r2", "role": "Signer"}]},
     "no recognised role type"),
    ({f"templates/{REAL_TID}/recipients": [{"id": "r1"}, {"id": "r2"}]}, "no recognised role type"),
    ({f"envelopes/{REAL_EID}": {"result": {"envelopeId": REAL_EID}, "success": True}}, "status absent"),
    ({f"envelopes/{REAL_EID}/recipients": [{"id": "r1", "group": {"name": "x"}}]}, "no signing order"),
])
def test_real_shapes_unrecognised_answers_stay_unknown(real_digisign, over, needle):
    fx = _by_id(qf.check_all(["digisign-fixtures"], transport=_real_transport(_real_routes(**over), [])))[
        "digisign-fixtures"]
    assert fx["state"] == "unknown", fx
    assert needle in fx["reason"] + " ".join(fx["details"])


def test_real_shapes_fixture_holds_no_secrets_or_people():
    raw = json.dumps(SHAPES)
    assert "@" not in raw and "http" not in raw and "eyJ" not in raw


# ------------------------------------------------------------- cleanup -----

def _cleanup_state(tmp_path, **kw):
    import time
    base = {"at": "2026-12-29 10:00 PST", "at_epoch": time.time() - 3600,
            "sources": [{"name": "file d.json", "ok": True, "count": 3}], "matches": []}
    base.update(kw)
    (tmp_path / "cleanup.json").write_text(json.dumps(base))


def test_cleanup_without_a_recorded_dry_run_is_unknown():
    assert _by_id(qf.check_all(["throwaway-cleanup"]))["throwaway-cleanup"]["state"] == "unknown"


@pytest.mark.parametrize("kw,state", [
    ({}, "present"),
    ({"matches": [{"id": "1", "eligible": True}]}, "missing"),
    ({"matches": [{"id": "1", "eligible": False}]}, "present"),
    ({"sources": [{"name": "mcp x", "ok": False}]}, "unknown"),
    ({"sources": []}, "unknown"),
    ({"at_epoch": 1.0}, "unknown"),
])
def test_cleanup_state_outcomes(tmp_path, kw, state):
    _cleanup_state(tmp_path, **kw)
    assert _by_id(qf.check_all(["throwaway-cleanup"]))["throwaway-cleanup"]["state"] == state


# ----------------------------------------------------------- aggregate -----

def test_missing_wins_over_unknown_in_the_exit_code(tmp_path):
    stub = Stub(caps={"ci-mount/app/places": (0, "deny\n", "")},
                mint={"cred-a": (3, "x", ""), "cred-b": (3, "x", "")})
    report = _vault_only(stub)
    assert report["summary"]["missing"] >= 1 and report["summary"]["unknown"] >= 1
    assert report["exit_code"] == qf.EXIT_MISSING


def test_unknown_fixture_id_is_a_usage_error():
    with pytest.raises(ValueError):
        qf.check_all(["nope"])
    r = CliRunner().invoke(app, ["qa-fixtures-check", "--fixture", "nope"])
    assert r.exit_code == qf.EXIT_USAGE


def test_cli_json_mode_carries_the_exit_code(monkeypatch):
    monkeypatch.setattr(qf, "run", Stub(check=(3, "vault npe: no valid token", ""),
                                        mint={"cred-a": (3, "u", ""), "cred-b": (3, "u", "")}))
    monkeypatch.setattr(settings, "qa_fixture_coach_vault_path", "mob/handoff/coach-qa")
    r = CliRunner().invoke(app, ["qa-fixtures-check", "--json", "-f", "coach-qa-account", "-f", "mcp-auth-creds"])
    assert r.exit_code == qf.EXIT_UNKNOWN, r.output
    body = json.loads(r.output)
    assert [f["state"] for f in body["fixtures"]] == ["unknown", "unknown"]


def test_real_runner_never_gets_a_terminal(monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen.update(kw)

        class P:
            returncode, stdout, stderr = 0, "", ""
        return P()
    monkeypatch.setattr(qf.subprocess, "run", fake_run)
    qf.run(["true"], 5)
    assert seen["stdin"] == qf.subprocess.DEVNULL and seen["timeout"] == 5
    assert seen["env"]["VAULT_CHECK_TIMEOUT"] == "3"


# ------------------------------------------------ self-minted MCP token -----
# Sanitized from the 2026-12-30 integ probe of the MCP read tools (key skeletons kept, ids and names fake).

MINTED = "eyJ-minted-mcp-token-456"
MINT_TID = "aaaaaaaaaaaaaaaaaaaaaaaa"
MINT_EID = "11111111-2222-3333-4444-555555555555"
MCP_LIST = {"mode": "list", "truncated": False, "templates": [
    {"templateId": MINT_TID, "name": "QA Fixture 2-role", "documentCount": 1, "signerRoleCount": 2,
     "createdDate": "2026-12-30T00:00:00Z"}]}
MCP_DETAIL = {"mode": "detail", "templateId": MINT_TID, "name": "QA Fixture 2-role", "documents": [],
              "roles": [{"position": 1, "role": "Signer", "title": "Seller/Landlord", "fieldCount": 1},
                        {"position": 2, "role": "Signer", "title": "Buyer/Tenant", "fieldCount": 1}],
              "fieldsByType": [], "unassignedFieldCount": 0,
              "totals": {"documents": 1, "pages": 1, "roles": 2, "fields": 2}}
MCP_ENVELOPE = {"envelopeId": MINT_EID, "status": "InProgress",
                "recipients": [{"group": {"order": 0}}, {"group": {"order": 1}}]}


def _mcp_transport(tools: dict, seen: list, *, direct: dict | None = None):
    """MCP JSON-RPC by tool name (value: payload dict, ("error", text), or a callable of the arguments);
    other hosts by path."""
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host != "mcp.example.com":
            seen.append(("direct", req.method, req.url.path, req.headers.get("authorization")))
            status, body = (direct or {}).get(req.url.path, (404, {"error": "nf"}))
            return httpx.Response(status, json=body)
        msg = json.loads(req.content)
        seen.append(("mcp", msg["method"], (msg.get("params") or {}).get("name"), req.headers.get("authorization")))
        if msg["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {}},
                                  headers={"mcp-session-id": "s1"})
        if "id" not in msg:
            return httpx.Response(202)
        ans = tools.get(msg["params"]["name"], ("error", "no such tool"))
        if callable(ans):
            ans = ans(msg["params"].get("arguments") or {})
        if isinstance(ans, tuple):
            res = {"isError": True, "content": [{"type": "text", "text": ans[1]}]}
        else:
            res = {"structuredContent": ans, "content": [{"type": "text", "text": json.dumps(ans)}]}
        body = "event: message\ndata: " + json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": res}) + "\n\n"
        return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})
    return httpx.MockTransport(handler)


class MintStub:
    """The mint script: writes MINTED to --out (rc 0) or fails with ``rc``; records the files it wrote."""

    def __init__(self, rc=0, line="mint-mcp-token: minted for cred-a -> <file> (mode 600; never printed)"):
        self.rc, self.line, self.calls, self.files = rc, line, [], []

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        if "--out" in argv:
            out = Path(argv[argv.index("--out") + 1])
            self.files.append(out)
            if self.rc == 0:
                assert not out.exists() and (out.parent.stat().st_mode & 0o077) == 0
                out.write_text(MINTED + "\n")
                out.chmod(0o600)
            return self.rc, self.line, ""
        if argv[0] == "security":
            return 44, "", ""
        raise AssertionError(f"unexpected command {argv}")


@pytest.fixture
def minting(monkeypatch):
    monkeypatch.setattr(settings, "qa_fixture_digisign_api_base", "https://ds-integ.example.com/api/v1")
    monkeypatch.setattr(settings, "qa_fixture_digisign_mint_identity", "cred-a")
    monkeypatch.setattr(settings, "qa_fixture_digisign_mint_template_id", MINT_TID)
    monkeypatch.setattr(settings, "qa_fixture_digisign_mcp_url", "https://mcp.example.com/mcp")


def test_live_bearer_is_preferred_and_nothing_is_minted(digisign, minting):
    seen, mint = [], MintStub()
    fx = _by_id(qf.check_all(["digisign-fixtures"], runner=mint,
                             transport=_mcp_transport({}, seen, direct={k: v for k, v in GOOD.items()})))
    fx = fx["digisign-fixtures"]
    assert fx["state"] == "present", fx
    assert mint.calls == [] and {s[0] for s in seen} == {"direct"}


def test_expired_bearer_falls_back_to_a_minted_token_read_through_mcp(digisign, minting, monkeypatch):
    monkeypatch.setattr(settings, "qa_fixture_digisign_mint_envelope_id", MINT_EID)
    seen, mint = [], MintStub()
    report = qf.check_all(["digisign-fixtures"], runner=mint, transport=_mcp_transport(
        {"digisign_find_templates": MCP_LIST, "digisign_get_envelope": MCP_ENVELOPE}, seen,
        direct={"/api/v1/templates": (401, {"message": "expired"})}))
    fx = _by_id(report)["digisign-fixtures"]
    assert fx["state"] == "present", fx
    assert any("token file bearer answered HTTP 401; self-minting a token for cred-a" in d for d in fx["details"])
    assert f"{MINT_TID}: 2 signer roles" in " ".join(fx["details"])
    assert "signing orders [0, 1]" in " ".join(fx["details"])
    # The minted token went to the MCP server only, read tools only, and its file is gone.
    assert {s[3] for s in seen if s[0] == "mcp"} == {f"Bearer {MINTED}"}
    assert {s[2] for s in seen if s[1] == "tools/call"} <= {"digisign_find_templates", "digisign_get_envelope"}
    assert mint.files and not any(f.exists() or f.parent.exists() for f in mint.files)
    assert MINTED not in json.dumps(report) and TOKEN not in json.dumps(report)
    assert report["exit_code"] == qf.EXIT_OK


def test_no_bearer_mint_ok_template_present_envelope_unconfigured_is_unknown(minting):
    seen = []
    fx = _by_id(qf.check_all(["digisign-fixtures"], runner=MintStub(), transport=_mcp_transport(
        {"digisign_find_templates": MCP_LIST, "digisign_list_envelopes": {"envelopes": [], "nextCursor": None}},
        seen)))["digisign-fixtures"]
    assert fx["state"] == "unknown", fx
    assert "no cred-a envelope configured" in fx["reason"] and "has 0 sent/in-progress" in fx["reason"]
    assert "template" not in fx["reason"]
    assert any(d.startswith("template: ") and "2 signer roles" in d for d in fx["details"])


@pytest.mark.parametrize("rc,stage", [(5, "sign-in"), (3, "Vault"), (4, "creds missing from Vault"),
                                      (None, "timed out")])
def test_mint_failure_is_unknown_never_missing(minting, rc, stage):
    seen, mint = [], MintStub(rc=rc, line="mint-mcp-token: sign-in stopped at the password page")
    report = qf.check_all(["digisign-fixtures"], runner=mint, transport=_mcp_transport({}, seen))
    fx = _by_id(report)["digisign-fixtures"]
    assert fx["state"] == "unknown" and fx["reason"].startswith(f"mint failed: {stage}"), fx
    assert seen == [] and not any(f.parent.exists() for f in mint.files)
    assert report["exit_code"] == qf.EXIT_UNKNOWN


def _templates(listing):
    return lambda a: ("error", "This DigiSign template is unavailable.") if a.get("templateId") else listing


def test_minted_template_absent_from_the_full_list_is_missing(minting):
    other = {**MCP_LIST, "templates": [{**MCP_LIST["templates"][0], "templateId": "b" * 24}]}
    fx = _by_id(qf.check_all(["digisign-fixtures"], runner=MintStub(), transport=_mcp_transport(
        {"digisign_find_templates": _templates(other), "digisign_list_envelopes": {"envelopes": []}},
        [])))["digisign-fixtures"]
    assert fx["state"] == "missing" and "not on cred-a's account" in fx["reason"], fx


def test_minted_template_refused_on_a_truncated_list_is_unknown(minting):
    trunc = {**MCP_LIST, "truncated": True, "templates": []}
    fx = _by_id(qf.check_all(["digisign-fixtures"], runner=MintStub(), transport=_mcp_transport(
        {"digisign_find_templates": _templates(trunc), "digisign_list_envelopes": {"envelopes": []}},
        [])))["digisign-fixtures"]
    assert fx["state"] == "unknown" and "refused: This DigiSign template is unavailable" in fx["reason"], fx


def test_minted_template_found_by_detail_counts_its_roles(minting):
    trunc = {**MCP_LIST, "truncated": True, "templates": []}
    fx = _by_id(qf.check_all(["digisign-fixtures"], runner=MintStub(), transport=_mcp_transport(
        {"digisign_find_templates": lambda a: MCP_DETAIL if a.get("templateId") else trunc,
         "digisign_list_envelopes": {"envelopes": []}}, [])))["digisign-fixtures"]
    assert any(d.startswith("template: ") and f"{MINT_TID}: 2 signer roles" in d for d in fx["details"]), fx


def test_minted_template_detail_does_not_count_copy_roles(minting):
    trunc = {**MCP_LIST, "truncated": True, "templates": []}
    one_signer = {**MCP_DETAIL, "roles": [MCP_DETAIL["roles"][0],
                                          {"position": 2, "role": "Copy", "title": "Agent", "fieldCount": 0}]}
    fx = _by_id(qf.check_all(["digisign-fixtures"], runner=MintStub(), transport=_mcp_transport(
        {"digisign_find_templates": lambda a: one_signer if a.get("templateId") else trunc,
         "digisign_list_envelopes": {"envelopes": []}}, [])))["digisign-fixtures"]
    assert fx["state"] == "missing", fx
    assert f"{MINT_TID}: 1 signer role(s); needs 2 signer roles" in fx["reason"], fx


def test_mcp_401_after_mint_is_unknown(minting):
    def handler(req):
        return httpx.Response(401, json={"error": "invalid_token"})
    fx = _by_id(qf.check_all(["digisign-fixtures"], runner=MintStub(),
                             transport=httpx.MockTransport(handler)))["digisign-fixtures"]
    assert fx["state"] == "unknown" and "MCP initialize: HTTP 401" in fx["reason"], fx


def test_no_mint_identity_keeps_the_401_unknown(digisign):
    seen, mint = [], MintStub()
    fx = _by_id(qf.check_all(["digisign-fixtures"], runner=mint, transport=_mcp_transport(
        {}, seen, direct={"/api/v1/templates": (401, {})})))["digisign-fixtures"]
    assert fx["state"] == "unknown" and "HTTP 401" in fx["reason"] and mint.calls == []
