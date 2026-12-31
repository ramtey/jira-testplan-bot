"""Vault token check before a leg whose login reads Vault (android).

An expired or missing Vault login used to surface late and vague: the emulator
booted, the build was pulled, then the sign-in ended exit 6 and the hourly
Okta guard held the re-run. Now the token is checked first, an expired login
closes the leg vault_expired with what to do, and Vault being unreachable stays
blocked_environment, worded as Vault, never as a sign-in "unreachable".

Vault is stubbed throughout: a fake vault-safe.sh, or a fake `vault` on PATH.
"""

from __future__ import annotations

import json
import os

import pytest

from src.app.db.models.uat_run import NOT_RUN_CODES
from src.cli.commands import uat_run_cmd as m

VAULT = {"env": "npe", "mount": "mnt", "path": "qa/agent2", "user_key": "U", "password_key": "P"}
TOKEN = "hvs.SECRET-TOKEN-ID"


def _android(tmp_path, vault=VAULT):
    s = tmp_path / "settings.json"
    s.write_text(json.dumps({"permissions": {"allow": [], "deny": list(m.KEYCHAIN_DENY + m.VAULT_DENY)}}))
    return {"agent": "qa-runner", "cwd": str(tmp_path), "settings": str(s),
            "logins": [{"label": "forms-integ", "surface": "android", "vault": vault}],
            "context": {"scripts_dir": "/scripts", "android_avd": "tpb_runner_android", "android_port": 5584,
                        "android_package": "com.example.app"}}


def _vault_safe(tmp_path, monkeypatch, rc: int, line: str):
    calls = tmp_path / "vault-safe-calls"
    stub = tmp_path / "vault-safe.sh"
    stub.write_text(f'#!/bin/sh\necho "$*" >> "{calls}"\necho "{line}"\nexit {rc}\n')
    stub.chmod(0o755)
    monkeypatch.setenv("QA_RUNNER_VAULT_SAFE", str(stub))
    return calls


@pytest.fixture(autouse=True)
def sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("UAT_SESSIONS_DIR", str(tmp_path / "sessions"))


def test_vault_expired_is_a_not_run_code():
    assert "vault_expired" in NOT_RUN_CODES


@pytest.mark.parametrize("rc,line", [
    (3, "vault npe: no valid token (expired or not logged in); run vault-safe.sh npe login"),
    (5, "vault npe: token TTL 0h03m (180s) is not above 5m; run vault-safe.sh npe login"),
])
def test_an_expired_login_is_vault_expired_and_says_what_to_do(tmp_path, monkeypatch, rc, line):
    calls = _vault_safe(tmp_path, monkeypatch, rc, line)
    p = m.vault_problem(_android(tmp_path))
    assert p["code"] == "vault_expired"
    assert p["detail"].startswith("Vault npe login expired: run the Vault login (vault-safe.sh npe login), then re-run")
    assert "unreachable" not in p["detail"]
    assert calls.read_text().splitlines() == ["npe check"]  # check only: never login, never exec


def test_vault_unreachable_stays_blocked_environment_and_names_vault(tmp_path, monkeypatch):
    _vault_safe(tmp_path, monkeypatch, 4, "vault npe: Vault unreachable (VPN down?)")
    p = m.vault_problem(_android(tmp_path))
    assert p["code"] == "blocked_environment"
    assert p["detail"].startswith("Vault npe unreachable (VPN down?), not a sign-in problem")


def test_a_good_token_or_no_vault_login_is_no_problem(tmp_path, monkeypatch):
    calls = _vault_safe(tmp_path, monkeypatch, 0, "vault npe: ok, ttl 7h59m (28740s)")
    assert m.vault_problem(_android(tmp_path)) is None
    web = {"logins": [{"label": "forms-integ", "surface": "web"}]}
    assert m.vault_problem(web) is None and m.vault_problem({}) is None
    assert calls.read_text().splitlines() == ["npe check"]


def _fake_vault(tmp_path, monkeypatch, *, rc=0, ttl=None, err=""):
    """No vault-safe.sh installed: the fallback runs `vault token lookup`."""
    monkeypatch.setenv("QA_RUNNER_VAULT_SAFE", str(tmp_path / "not-installed.sh"))
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    body = json.dumps({"data": {"id": TOKEN, "ttl": ttl}}) if ttl is not None else ""
    (bindir / "vault").write_text(f"#!/bin/sh\necho '{body}'\necho '{err}' >&2\nexit {rc}\n")
    (bindir / "vault").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.parametrize("kw,code", [
    ({"ttl": 28000}, None),
    ({"ttl": 0}, None),
    ({"ttl": 120}, "vault_expired"),
    ({"rc": 2, "err": "Error looking up token: Code: 403. Errors: * permission denied"}, "vault_expired"),
    ({"rc": 2, "err": "dial tcp: lookup vault: no such host"}, "blocked_environment"),
])
def test_fallback_reads_only_the_ttl_and_never_prints_the_token(tmp_path, monkeypatch, kw, code):
    _fake_vault(tmp_path, monkeypatch, **kw)
    p = m.vault_problem(_android(tmp_path))
    assert (p and p["code"]) == code
    assert TOKEN not in json.dumps(p) and TOKEN not in m._vault_lookup_check()[1]


def test_a_credentials_failure_does_not_hold_the_rerun_for_an_hour(tmp_path, monkeypatch):
    # Exit 6 read no password, so nothing reached Okta: a re-run right after
    # the Vault login signs in instead of "next try after ...".
    prof = _android(tmp_path)
    ran = []
    monkeypatch.setattr(m, "_signin_cmd", lambda *a, **k: ["android-signin.sh"])
    monkeypatch.setattr(m, "_run_signin", lambda cmd, timeout: ran.append(cmd) or (0, "signed in"))
    m._record_attempt("android:forms-integ", 6, "vault: not logged in to npe; no sign-in attempted")
    assert m._sign_in_once(prof, prof["logins"][0]) is None and len(ran) == 1
    # A password rejection (exit 3) is still held for the hour.
    m._record_attempt("android:forms-integ", 3, "rejected")
    assert "next try after" in m._sign_in_once(prof, prof["logins"][0]) and len(ran) == 1


def test_the_leg_closes_vault_expired_before_the_emulator_or_build(tmp_path, monkeypatch):
    _vault_safe(tmp_path, monkeypatch, 3, "vault npe: no valid token (expired or not logged in)")
    prof = _android(tmp_path)
    posted = []
    monkeypatch.setattr(m, "profile_for_env", lambda raw, env: raw)
    monkeypatch.setattr(m, "profile_env_problem", lambda *a: None)
    monkeypatch.setattr(m, "_check_profile", lambda *a: None)
    monkeypatch.setattr(m, "guard_accounts", lambda: ([], None))
    monkeypatch.setattr(m, "_preflight_device", lambda p: None)
    monkeypatch.setattr(m, "_preflight_login", lambda p: None)
    monkeypatch.setattr(m, "_preflight_android", lambda *a: pytest.fail("booted the emulator / pulled the build"))
    monkeypatch.setattr(m, "run_leg", lambda *a, **k: pytest.fail("started a runner"))
    monkeypatch.setattr(m, "_post", lambda path, body: posted.append((path, body)) or {"legs": {}})
    run = {"run_id": 9, "evidence_dir": str(tmp_path / "ev"), "legs": {"droid": {"status": "pending"}}}
    m.run_pending_legs(run, {"droid": prof})
    (path, body), = posted
    assert path == "/uat-runs/9/legs/droid/finalize"
    assert body["missing_code"] == "vault_expired"
    assert body["detail"].startswith("preflight: Vault npe login expired: run the Vault login")


# ---- a Vault-backed sign-in that ends "unreachable" asks Vault again first

UNREACHABLE = "unreachable: still on the sign-in page 60 s after submitting the password"


def _signin_unreachable(tmp_path, monkeypatch):
    prof = _android(tmp_path)
    monkeypatch.setattr(m, "_signin_cmd", lambda *a, **k: ["android-signin.sh"])
    monkeypatch.setattr(m, "_run_signin", lambda cmd, timeout: (4, UNREACHABLE))
    return prof


def test_signin_unreachable_with_a_good_vault_token_keeps_the_signin_message(tmp_path, monkeypatch):
    calls = _vault_safe(tmp_path, monkeypatch, 0, "vault npe: ok, ttl 7h59m (28740s)")
    prof = _signin_unreachable(tmp_path, monkeypatch)
    msg = m._sign_in_once(prof, prof["logins"][0])
    assert msg == f"needs sign-in as forms-integ (android): automatic sign-in unreachable: {UNREACHABLE}"
    assert calls.read_text().splitlines() == ["npe check"]


@pytest.mark.parametrize("rc,line", [
    (3, "vault npe: no valid token (expired or not logged in); run vault-safe.sh npe login"),
    (5, "vault npe: token TTL 0h03m (180s) is not above 5m; run vault-safe.sh npe login"),
])
def test_signin_unreachable_with_an_expired_vault_token_says_vault_expired(tmp_path, monkeypatch, rc, line):
    calls = _vault_safe(tmp_path, monkeypatch, rc, line)
    monkeypatch.delenv("UAT_VAULT_OWNER", raising=False)
    prof = _signin_unreachable(tmp_path, monkeypatch)
    msg = m._sign_in_once(prof, prof["logins"][0])
    assert msg.startswith("needs sign-in as forms-integ (android): Vault npe expired, Ram must log in")
    assert "unreachable" not in msg.split("(vault-safe")[0] and line in msg
    assert calls.read_text().splitlines() == ["npe check"]  # check only: never login, never exec


@pytest.mark.parametrize("setup,unknown", [
    ("missing", "not installed at"),
    ("exit4", "exit 4: vault npe: Vault unreachable"),
    ("hang", "timed out after 0.5s"),
])
def test_signin_unreachable_with_no_vault_answer_keeps_the_message_and_says_unknown(
        tmp_path, monkeypatch, setup, unknown):
    if setup == "missing":
        monkeypatch.setenv("QA_RUNNER_VAULT_SAFE", str(tmp_path / "not-installed.sh"))
    elif setup == "exit4":
        _vault_safe(tmp_path, monkeypatch, 4, "vault npe: Vault unreachable (VPN down?)")
    else:
        stub = tmp_path / "vault-safe.sh"
        stub.write_text("#!/bin/sh\nexec sleep 5\n")
        stub.chmod(0o755)
        monkeypatch.setenv("QA_RUNNER_VAULT_SAFE", str(stub))
        monkeypatch.setenv("UAT_VAULT_RECHECK_TIMEOUT_S", "0.5")
    prof = _signin_unreachable(tmp_path, monkeypatch)
    msg = m._sign_in_once(prof, prof["logins"][0])
    assert msg.startswith(f"needs sign-in as forms-integ (android): automatic sign-in unreachable: {UNREACHABLE}")
    assert "(Vault npe state unknown: " in msg and unknown in msg
    assert "expired" not in msg


def test_other_signin_failures_and_non_vault_logins_never_ask_vault(tmp_path, monkeypatch):
    calls = _vault_safe(tmp_path, monkeypatch, 3, "vault npe: no valid token")
    prof = _android(tmp_path)
    monkeypatch.setattr(m, "_signin_cmd", lambda *a, **k: ["x"])
    monkeypatch.setattr(m, "_run_signin", lambda cmd, timeout: (3, "rejected"))
    assert "rejected" in m._sign_in_once(prof, prof["logins"][0])
    web = {"label": "forms-integ", "surface": "web"}
    assert m._vault_signin_failure(web, "msg") == "msg"
    assert not calls.exists()
