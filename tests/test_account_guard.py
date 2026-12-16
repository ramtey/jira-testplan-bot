"""Shared test-account guard (n35) and the leg health checks around it.

Runners share integ logins with people and Swarm. Every runner prompt lists
the protected fields; where a read path exists the dispatcher reads them
before and after the leg and flags a change on the leg, with fingerprints
only (the values stay in a 0600 file in the evidence folder). The config is
local and names real accounts, so the repo carries only an example.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from src.app import account_guard as g
from src.app.config import settings
from src.cli.commands import uat_run_cmd as m
from src.uat_mcp import android

READ = {"login": "forms-integ", "base_url": "https://forms.example.com",
        "match": "/users/api/user-profiles/[^/]+$", "root": "result"}
AGENT = {"alias": "shared-agent", "who": "integ agent", "fields": ["licenseNumber", "mlsCode"], "read": READ}
BROKER = {"alias": "shared-broker", "fields": ["licenseNumber", "delegate access"],
          "never_touch": ["its unsent e-sign draft"]}


def write(tmp_path, accounts) -> Path:
    p = tmp_path / "protected.json"
    p.write_text(json.dumps({"accounts": accounts}))
    return p


# ----------------------------------------------------------------- config


def test_no_file_no_guard(tmp_path):
    assert g.load_accounts(tmp_path / "missing.json") == []
    assert g.prompt_lines([]) == []


@pytest.mark.parametrize("accounts, words", [
    ([{"fields": ["x"]}], "alias"),
    ([{"alias": "a", "fields": "licenseNumber"}], "fields"),
    ([{"alias": "a", "fields": ["x"], "read": {"login": "forms-integ"}}], "read needs"),
    ([{"alias": "a", "fields": ["x"], "read": {**READ, "base_url": "http://x"}}], "https"),
    ([{"alias": "a", "fields": ["x"], "read": {**READ, "match": "("}}], "regex"),
    ([{"alias": "a", "fields": ["delegate access"], "read": READ}], "response keys"),
])
def test_a_malformed_file_is_an_error_not_an_empty_guard(tmp_path, accounts, words):
    with pytest.raises(g.GuardConfigError, match=words):
        g.load_accounts(write(tmp_path, accounts))


def test_the_repo_example_loads():
    example = Path(__file__).resolve().parents[1] / "agents" / "qa-runner" / "protected-accounts.example.json"
    assert [a["alias"] for a in g.load_accounts(example)] == ["shared-agent", "shared-broker"]


def test_prompt_lists_every_account_field_and_item():
    text = "\n".join(g.prompt_lines([AGENT, BROKER]))
    assert "not_run permission_denied" in text and "restore" in text
    assert "shared-agent (integ agent): fields licenseNumber, mlsCode" in text
    assert "shared-broker: fields licenseNumber, delegate access; never touch its unsent e-sign draft" in text


def test_every_runner_prompt_carries_the_rule(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "uat_protected_accounts_file", str(write(tmp_path, [AGENT, BROKER])))
    run = {"ticket_key": "SK-1", "run_id": 1, "evidence_dir": str(tmp_path)}
    text = m.build_prompt(run, "web", {"context": {}})
    assert "protected_accounts:" in text and "shared-broker" in text


# ----------------------------------------------------------------- snapshot / verify


def reader(values: dict):
    def read(account):
        v = values.get(account["alias"])
        return v if isinstance(v, dict) and "ok" in v else {"ok": True, "fields": {
            g._path(account["read"], k): x for k, x in (v or {}).items()}}
    return read


def test_read_command_prefixes_the_response_root(tmp_path):
    cmd = g.read_command(AGENT, "/scripts", lambda label: tmp_path / f"{label}.json")
    assert cmd[:2] == ["bash", "/scripts/account-read.sh"]
    assert cmd[-1] == "result.licenseNumber,result.mlsCode"
    assert cmd[3] == str(tmp_path / "forms-integ.json")


def test_an_unchanged_account_passes_and_a_changed_field_is_named():
    before = g.snapshot([AGENT, BROKER], reader=reader({"shared-agent": {"licenseNumber": "01234567", "mlsCode": None}}))
    assert before["shared-broker"]["prompt_only"]
    same = g.verify(before, g.snapshot([AGENT], reader=reader({"shared-agent": {"licenseNumber": "01234567"}})))
    assert same == {"changed": [], "unverified": [], "checked": ["shared-agent"]}
    after = g.snapshot([AGENT], reader=reader({"shared-agent": {"licenseNumber": "99999999"}}))
    res = g.verify(before, after)
    assert [(c["alias"], c["field"]) for c in res["changed"]] == [("shared-agent", "licenseNumber")]
    line = g.summary_line(res, Path("/ev/account-guard-web-before.json"))
    assert line.startswith("ACCOUNT CHANGED during the leg: shared-agent.licenseNumber")
    assert "/ev/account-guard-web-before.json" in line


def test_an_unreadable_side_is_unverified_never_unchanged():
    before = g.snapshot([AGENT], reader=reader({"shared-agent": {"ok": False, "error": "needs sign-in"}}))
    after = g.snapshot([AGENT], reader=reader({"shared-agent": {"licenseNumber": "1"}}))
    res = g.verify(before, after)
    assert res["checked"] == [] and res["unverified"] == [{"alias": "shared-agent", "why": "before: needs sign-in"}]


def test_values_never_leave_except_in_a_private_file(tmp_path):
    snap = g.snapshot([AGENT], reader=reader({"shared-agent": {"licenseNumber": "01234567"}}))
    public = json.dumps(g.public(snap))
    assert "01234567" not in public and "fingerprints" in public
    assert g.fingerprint(None) == g.fingerprint("") == "unset"
    p = g.save_values(tmp_path, "web-before", snap)
    assert stat.S_IMODE(os.stat(p).st_mode) == 0o600
    assert json.loads(p.read_text())["values"]["shared-agent"]["licenseNumber"] == "01234567"


# ----------------------------------------------------------------- dispatcher wiring


def _settings(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"permissions": {"allow": [], "deny": list(m.KEYCHAIN_DENY)}}))
    return str(p)


def _web_profile(tmp_path):
    return {"agent": "qa-runner", "cwd": str(tmp_path), "settings": _settings(tmp_path),
            "logins": [{"label": "forms-integ", "surface": "web"}],
            "context": {"scripts_dir": "/scripts", "web_base_url": "https://forms.example.com"}}


def test_only_accounts_the_leg_is_signed_in_as_are_read(tmp_path):
    other = {**AGENT, "alias": "other", "read": {**READ, "login": "broker-integ"}}
    assert [a["alias"] for a in m.guarded_accounts(_web_profile(tmp_path), [AGENT, BROKER, other])] == ["shared-agent"]
    assert m.guarded_accounts({"context": {}}, [AGENT]) == []


@pytest.fixture
def leg_env(tmp_path, monkeypatch):
    monkeypatch.setenv("UAT_SESSIONS_DIR", str(tmp_path / "sessions"))
    monkeypatch.setattr(settings, "uat_protected_accounts_file", str(write(tmp_path, [AGENT, BROKER])))
    monkeypatch.setattr(m, "_preflight_device", lambda p: None)
    monkeypatch.setattr(m, "_preflight_login", lambda p: None)
    posts = []
    monkeypatch.setattr(m, "_post", lambda path, payload, timeout=30: posts.append((path, payload)) or {})
    return posts


def test_a_change_during_the_leg_is_put_on_the_leg(tmp_path, monkeypatch, leg_env):
    reads = iter([{"licenseNumber": "01234567", "mlsCode": "X1"}, {"licenseNumber": "", "mlsCode": "X1"}])
    monkeypatch.setattr(m, "guard_snapshot", lambda accts: g.snapshot(accts, reader=reader(
        {"shared-agent": next(reads)})) if accts else {})
    monkeypatch.setattr(m, "run_leg", lambda *a, **k: {"exit_code": 0, "detail": None, "replayed": {
        "sent": 0, "refused": [], "still_spooled": 0}})
    m.run_pending_legs({"run_id": 7, "evidence_dir": str(tmp_path / "ev"), "legs": {"web": {"status": "pending"}}},
                       {"web": _web_profile(tmp_path)})
    path, info = leg_env[-1]
    assert path == "/uat-runs/7/legs/web/finalize"
    assert info["account_guard"]["changed"] == [
        {"alias": "shared-agent", "field": "licenseNumber", "before": g.fingerprint("01234567"), "after": "unset"}]
    assert "ACCOUNT CHANGED during the leg: shared-agent.licenseNumber" in info["detail"]
    assert "01234567" not in json.dumps(info)
    saved = json.loads((tmp_path / "ev" / "account-guard-web-before.json").read_text())
    assert saved["values"]["shared-agent"]["licenseNumber"] == "01234567"


def test_a_broken_guard_file_closes_the_leg_as_environment(tmp_path, monkeypatch, leg_env):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    monkeypatch.setattr(settings, "uat_protected_accounts_file", str(bad))
    monkeypatch.setattr(m, "run_leg", lambda *a, **k: pytest.fail("the runner must not start"))
    m.run_pending_legs({"run_id": 7, "evidence_dir": str(tmp_path), "legs": {"web": {"status": "pending"}}},
                       {"web": _web_profile(tmp_path)})
    _, payload = leg_env[0]
    assert payload["missing_code"] == "blocked_environment"
    assert payload["detail"].startswith("preflight: protected accounts:")


# ----------------------------------------------------------------- android health


class FakeAdb:
    def __init__(self, launch_rc=0, launch_out="Events injected: 1", ui=None, ui_error=None):
        self.launch_rc, self.launch_out, self.ui, self.ui_error = launch_rc, launch_out, ui, ui_error

    def adb(self, serial, *args, timeout=60, **kw):
        import subprocess
        assert serial == "emulator-5584"
        return subprocess.CompletedProcess(["adb", *args], self.launch_rc, self.launch_out, "")

    def describe(self, serial):
        if self.ui_error:
            raise android.AndroidError(self.ui_error)
        return self.ui or []


@pytest.fixture
def adb(monkeypatch):
    def make(**kw):
        fake = FakeAdb(**kw)
        monkeypatch.setattr(m.android, "adb", fake.adb)
        monkeypatch.setattr(m.android, "describe", fake.describe)
        monkeypatch.setattr(m.time, "sleep", lambda s: None)
        return fake
    return make


PROFILE = {"context": {"android_signed_out_markers": ["Log In", "Sign in with SkySlope"]}}


def test_a_healthy_signed_in_app_passes(adb):
    adb(ui=[{"text": "My Files", "desc": ""}])
    assert m.android_health("emulator-5584", "com.x", PROFILE) is None


def test_a_signed_out_app_closes_the_leg_as_needs_sign_in(adb):
    adb(ui=[{"text": "", "desc": "Sign in with SkySlope"}])
    assert m.android_health("emulator-5584", "com.x", PROFILE).startswith("needs sign-in on Android")


def test_an_app_that_will_not_launch_or_be_read_is_named(adb):
    adb(launch_rc=0, launch_out="** No activities found to run, monkey aborted.")
    assert "did not launch" in m.android_health("emulator-5584", "com.x", PROFILE)
    adb(ui_error="uiautomator dump failed: ERROR: null root node")
    assert "cannot be read" in m.android_health("emulator-5584", "com.x", PROFILE)
    adb(ui=[])
    assert "shows no elements" in m.android_health("emulator-5584", "com.x", PROFILE)


def test_markers_stay_out_of_the_runner_prompt(tmp_path):
    run = {"ticket_key": "SK-1", "run_id": 1, "evidence_dir": str(tmp_path)}
    assert "android_signed_out_markers" not in m.build_prompt(run, "w", PROFILE)


# ----------------------------------------------------------------- uat-preflight (dry run)


def _cli(tmp_path, monkeypatch, probe_code, *args):
    from typer.testing import CliRunner

    from src.cli.main import app
    profiles = tmp_path / "profiles.json"
    profiles.write_text(json.dumps({"files": _web_profile(tmp_path)}))
    monkeypatch.setattr(settings, "uat_runner_profiles_file", str(profiles))
    monkeypatch.setattr(settings, "uat_protected_accounts_file", str(write(tmp_path, [AGENT, BROKER])))
    calls = []
    monkeypatch.setattr(m, "_run_signin", lambda cmd, timeout: calls.append(cmd) or (probe_code, "probe line"))
    monkeypatch.setattr(m, "guard_snapshot", lambda accts: g.snapshot(accts, reader=reader(
        {"shared-agent": {"licenseNumber": "01234567"}})))
    result = CliRunner().invoke(app, ["uat-preflight", "files", *args])
    return result, calls


def test_preflight_dry_run_ready_shows_fingerprints_not_values(tmp_path, monkeypatch):
    result, calls = _cli(tmp_path, monkeypatch, 0)
    assert result.exit_code == 0, result.output
    assert "Ready." in result.output and "account shared-agent snapshot" in result.output
    assert "01234567" not in result.output
    assert "prompt-only accounts: shared-broker" in result.output
    assert all("--probe" in c for c in calls)  # never signs in without --sign-in


def test_preflight_dry_run_names_a_lapsed_session(tmp_path, monkeypatch):
    result, calls = _cli(tmp_path, monkeypatch, 5)
    assert result.exit_code == 2
    assert "needs sign-in as forms-integ (web)" in result.output and "--sign-in" in result.output
    assert len(calls) == 1 and "--probe" in calls[0]
