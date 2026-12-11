"""Runner logins (n17): the dispatcher keeps each leg's sessions signed in, and
the runner itself can never read a stored password.

The preflight probes each login's session, runs the fixed sign-in script once
when it is gone, rate-limits failed attempts (Okta lockout), and closes the leg
with a named reason otherwise. A profile with logins is refused unless its
settings deny `security` and the Keychain files and allow no broad Bash.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from src.cli.commands import uat_run_cmd as m

TEMPLATE = Path(__file__).resolve().parents[1] / "ops" / "uat" / "runner-settings.template.json"
UDID = "CCD216E6-F5CE-4DFF-89FF-A8988F4CAF8A"


def _settings(tmp_path: Path, allow=(), deny=m.KEYCHAIN_DENY) -> str:
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"permissions": {"allow": list(allow), "deny": list(deny)}}))
    return str(p)


def _profile(tmp_path: Path, logins, **settings_kw) -> dict:
    return {"agent": "qa-runner", "cwd": str(tmp_path), "settings": _settings(tmp_path, **settings_kw),
            "logins": logins,
            "context": {"simulator_udid": UDID, "scripts_dir": "/scripts", "app_bundle_id": "com.x.integ",
                        "web_base_url": "https://integ-forms.skyslope.com"}}


@pytest.fixture(autouse=True)
def sessions(tmp_path, monkeypatch):
    d = tmp_path / "sessions"
    monkeypatch.setenv("UAT_SESSIONS_DIR", str(d))
    return d


class Scripts:
    """Answers sign-in script calls from a queue per (surface, probe|signin)."""

    def __init__(self, answers):
        self.answers = {k: list(v) for k, v in answers.items()}
        self.calls: list[list[str]] = []

    def run(self, cmd, **kw):
        self.calls.append(cmd)
        surface = "ios" if cmd[1].endswith("sim-signin.sh") else "web"
        kind = "probe" if "--probe" in cmd else "signin"
        code, line = self.answers[(surface, kind)].pop(0)
        return subprocess.CompletedProcess(cmd, code, line + "\n", "")


@pytest.fixture
def scripts(monkeypatch):
    def make(answers):
        fake = Scripts(answers)
        monkeypatch.setattr(m.subprocess, "run", fake.run)
        return fake
    return make


# ----------------------------------------------------------------- deny rule

def test_the_shipped_template_denies_the_keychain():
    deny = json.loads(TEMPLATE.read_text())["permissions"]["deny"]
    for rule in m.KEYCHAIN_DENY:
        assert rule in deny
    assert "Read(~/.config/jira-testplan-bot/sessions/**)" in deny


def test_the_shipped_template_allows_no_way_to_read_a_password():
    allow = json.loads(TEMPLATE.read_text())["permissions"]["allow"]
    assert not [r for r in allow if m._BROAD_BASH.match(r)]
    assert not [r for r in allow if "signin" in r or "keychain" in r]


def test_a_profile_with_logins_and_a_complete_deny_list_passes(tmp_path):
    prof = _profile(tmp_path, [{"label": "forms-integ", "surface": "ios"}],
                    allow=["Bash(bash /scripts/sim-record.sh:*)", "mcp__playwright"])
    assert m._check_logins("p", prof) is None


@pytest.mark.parametrize("missing", m.KEYCHAIN_DENY)
def test_each_missing_deny_rule_refuses_the_profile(tmp_path, missing):
    prof = _profile(tmp_path, [{"label": "forms-integ", "surface": "ios"}],
                    deny=[r for r in m.KEYCHAIN_DENY if r != missing])
    problem = m._check_logins("p", prof)
    assert problem and missing in problem and "must deny" in problem


@pytest.mark.parametrize("rule", ["Bash", "Bash(*)", "Bash(:*)", "Bash(security find-generic-password:*)",
                                  "Bash(/usr/bin/security:*)"])
def test_a_broad_or_security_bash_allow_refuses_the_profile(tmp_path, rule):
    prof = _profile(tmp_path, [{"label": "forms-integ", "surface": "web"}], allow=[rule])
    assert "would let the runner read a stored password" in m._check_logins("p", prof)


@pytest.mark.parametrize("script", ["sim-signin.sh", "web-signin.sh", "keychain-load.sh"])
def test_the_runner_may_not_run_the_signin_scripts_itself(tmp_path, script):
    prof = _profile(tmp_path, [{"label": "forms-integ", "surface": "web"}],
                    allow=[f"Bash(bash /scripts/{script}:*)"])
    assert script in m._check_logins("p", prof)


def test_fixed_script_prefixes_are_not_broad(tmp_path):
    for rule in ["Bash(bash /scripts/web-record.sh:*)", "Bash(python3 -I /scripts/narrate.py:*)"]:
        assert not m._BROAD_BASH.match(rule)


def test_profiles_without_logins_skip_the_check(tmp_path):
    prof = _profile(tmp_path, None, deny=[])
    assert m._check_logins("p", prof) is None


@pytest.mark.parametrize("logins,needle", [
    ([{"label": "Forms Integ", "surface": "ios"}], "lowercase"),
    ([{"label": "forms-integ", "surface": "android"}], "surface must be"),
    ("forms-integ", "must be a list"),
])
def test_malformed_logins_are_named(tmp_path, logins, needle):
    assert needle in m._check_logins("p", _profile(tmp_path, logins))


def test_a_web_login_needs_a_base_url(tmp_path):
    prof = _profile(tmp_path, [{"label": "forms-integ", "surface": "web"}])
    del prof["context"]["web_base_url"]
    assert "needs context.web_base_url" in m._check_logins("p", prof)


# ----------------------------------------------------------------- preflight

def test_a_live_session_needs_no_signin(tmp_path, scripts):
    fake = scripts({("ios", "probe"): [(0, "ok: already signed in")]})
    prof = _profile(tmp_path, [{"label": "forms-integ", "surface": "ios"}])
    assert m._preflight_login(prof) is None
    assert fake.calls == [["bash", "/scripts/sim-signin.sh", UDID, "forms-integ",
                           "--bundle-id", "com.x.integ", "--probe"]]


def test_a_lost_session_signs_in_once_and_passes(tmp_path, scripts, sessions):
    fake = scripts({("web", "probe"): [(5, "needs sign-in: redirected to id-integ.skyslope.com")],
                    ("web", "signin"): [(0, "ok: signed in, session saved")]})
    prof = _profile(tmp_path, [{"label": "forms-integ", "surface": "web"}])
    assert m._preflight_login(prof) is None
    assert fake.calls[1] == ["bash", "/scripts/web-signin.sh", "forms-integ", "--base-url",
                             "https://integ-forms.skyslope.com", "--state", str(sessions / "forms-integ.json")]
    assert json.loads((sessions / "signin-attempts.json").read_text())["web:forms-integ"]["code"] == 0


@pytest.mark.parametrize("code,words", [(2, "challenge"), (3, "rejected"), (4, "unreachable"), (6, "Keychain")])
def test_a_failed_signin_closes_the_leg_with_the_reason(tmp_path, scripts, code, words):
    scripts({("ios", "probe"): [(5, "needs sign-in: the app shows Login")],
             ("ios", "signin"): [(code, f"{words}: detail")]})
    prof = _profile(tmp_path, [{"label": "forms-integ", "surface": "ios"}])
    problem = m._preflight_login(prof)
    assert problem.startswith("needs sign-in as forms-integ (ios): automatic sign-in")
    assert words in problem


def test_a_failed_attempt_is_not_retried_within_the_hour(tmp_path, scripts):
    fake = scripts({("web", "probe"): [(5, "needs sign-in"), (5, "needs sign-in")],
                    ("web", "signin"): [(3, "rejected: password is incorrect")]})
    prof = _profile(tmp_path, [{"label": "forms-integ", "surface": "web"}])
    assert "rejected" in m._preflight_login(prof)
    problem = m._preflight_login(prof)
    assert "next try after" in problem and "Okta lockout" in problem
    assert sum("--probe" not in c for c in fake.calls) == 1  # one sign-in, not two


def test_a_failed_attempt_is_retried_after_the_hour(tmp_path, scripts, sessions):
    sessions.mkdir(parents=True)
    (sessions / "signin-attempts.json").write_text(json.dumps(
        {"web:forms-integ": {"at": time.time() - m.SIGNIN_RETRY_S - 5, "code": 3, "line": "rejected"}}))
    scripts({("web", "probe"): [(5, "needs sign-in")], ("web", "signin"): [(0, "ok: signed in")]})
    assert m._preflight_login(_profile(tmp_path, [{"label": "forms-integ", "surface": "web"}])) is None


def test_a_broken_probe_is_a_named_problem_not_a_signin(tmp_path, scripts):
    fake = scripts({("ios", "probe"): [(4, "unreachable: simulator is not booted")]})
    problem = m._preflight_login(_profile(tmp_path, [{"label": "forms-integ", "surface": "ios"}]))
    assert problem.startswith("needs sign-in as forms-integ (ios): the session check failed")
    assert len(fake.calls) == 1


def test_a_script_that_hangs_is_a_problem(tmp_path, monkeypatch):
    def hang(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw.get("timeout"))
    monkeypatch.setattr(m.subprocess, "run", hang)
    problem = m._preflight_login(_profile(tmp_path, [{"label": "forms-integ", "surface": "ios"}]))
    assert "timed out" in problem


def test_failed_signin_closes_the_leg_blocked_with_the_reason(tmp_path, scripts, monkeypatch):
    """End to end through run_pending_legs: the leg is finalized, not run."""
    scripts({("ios", "probe"): [(5, "needs sign-in")], ("ios", "signin"): [(2, "challenge: okta verify")]})
    prof = _profile(tmp_path, [{"label": "forms-integ", "surface": "ios"}])
    monkeypatch.setattr(m, "_preflight_device", lambda p: None)
    posts = []
    monkeypatch.setattr(m, "_post", lambda path, payload, timeout=30: posts.append((path, payload)) or {})
    monkeypatch.setattr(m, "run_leg", lambda *a, **k: pytest.fail("the runner must not start"))
    m.run_pending_legs({"run_id": 7, "legs": {"ios-client": {"status": "pending"}}}, {"ios-client": prof})
    path, payload = posts[0]
    assert path == "/uat-runs/7/legs/ios-client/finalize"
    assert payload["missing_code"] == "blocked_environment"
    assert payload["detail"].startswith("preflight: needs sign-in as forms-integ (ios)")
    assert "okta verify" in payload["detail"]


# ----------------------------------------------------------------- runner wiring

def test_a_web_login_gets_an_isolated_browser_on_its_session(tmp_path, monkeypatch, sessions):
    monkeypatch.setattr(m, "_mcp_command", lambda: "/bin/true")
    prof = _profile(tmp_path, [{"label": "forms-integ", "surface": "web"}])
    servers = m._mcp_servers(prof, {})["mcpServers"]
    args = servers[m.UAT_BROWSER]["args"]
    assert "--isolated" in args
    assert args[args.index("--storage-state") + 1] == str(sessions / "forms-integ.json")
    assert "--user-data-dir" not in args  # never the shared persistent profile


def test_no_web_login_no_extra_browser(tmp_path, monkeypatch):
    monkeypatch.setattr(m, "_mcp_command", lambda: "/bin/true")
    prof = _profile(tmp_path, [{"label": "forms-integ", "surface": "ios"}])
    assert list(m._mcp_servers(prof, {})["mcpServers"]) == [m.MCP_NAME]


def test_run_leg_turns_off_the_shared_browser_and_passes_the_session(tmp_path, monkeypatch, sessions):
    monkeypatch.setattr(m, "_mcp_command", lambda: "/bin/true")
    monkeypatch.setattr(m, "login_account", lambda label: "agent2@example.com")
    monkeypatch.setattr(m, "_post", lambda *a, **k: {})
    seen = {}

    class Proc:
        pid, returncode = 1, 0

        def __init__(self, cmd, **kw):
            seen["cmd"], seen["env"] = cmd, kw.get("env")

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(m.subprocess, "Popen", Proc)

    async def no_replay(env):
        return {"sent": 0, "refused": [], "still_spooled": 0}

    monkeypatch.setattr(m.uat_mcp, "replay", no_replay)
    prof = _profile(tmp_path, [{"label": "forms-integ", "surface": "web"}])
    run = {"run_id": 1, "ticket_key": "SK-1", "evidence_dir": str(tmp_path / "ev")}
    m.run_leg(run, "files", prof, wall_clock_min=1, budget_usd=None)
    cmd = seen["cmd"]
    i = cmd.index("--allowedTools")
    assert cmd[i + 1:i + 3] == [f"mcp__{m.MCP_NAME}", f"mcp__{m.UAT_BROWSER}"]
    assert cmd[cmd.index("--disallowedTools") + 1] == "mcp__playwright"
    assert seen["env"]["UAT_WEB_STORAGE_STATE"] == str(sessions / "forms-integ.json")
    prompt = cmd[cmd.index("-p") + 1]
    assert "web_login: forms-integ (agent2@example.com)" in prompt
    assert "never type credentials" in prompt


def test_login_account_reads_metadata_only(monkeypatch):
    seen = {}

    def run(cmd, **kw):
        seen["cmd"] = cmd
        return subprocess.CompletedProcess(cmd, 0, '    "acct"<blob>="agent2@example.com"\n', "")

    monkeypatch.setattr(m.subprocess, "run", run)
    assert m.login_account("forms-integ") == "agent2@example.com"
    assert "-w" not in seen["cmd"] and "-g" not in seen["cmd"]
