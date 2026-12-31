"""Android Okta sign-in for a UAT leg (n45).

Guardrails under test:
  - nothing reads the UI tree, screenshots or records while a browser or a
    sign-in page is in front (Android Chrome puts typed passwords, in plain
    text, into the accessibility tree); what is in front comes from the
    activity manager only
  - the password is never on a host argv, in the env, a file or any output
  - a fresh sign-in: app and browser data cleared first, browsers again after
  - one password submission per run, and the hourly guard after a failure
  - only the leg's own emulator, always with -s

Every device call is faked: no test reaches adb, an emulator or Vault.
"""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest

from src.cli.commands import uat_run_cmd as m
from src.uat_mcp import android
from src.uat_mcp import android_signin as signin

OWN, OTHER = "tpb_runner_android", "qa_sk3462_api36"
SERIAL, PKG = "emulator-5584", "com.example.app.integ"
MAIN = f"{PKG}/{PKG}.MainActivity"
CHROME = "com.android.chrome/org.chromium.chrome.browser.customtabs.CustomTabActivity"
USER, PASSWORD = "qa.agent@example.com", "S3cr et'pw!"

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "agents/qa-runner/scripts/android-signin.sh"


def _node(text="", desc="", bounds="[100,100][300,200]", clickable=True, password=False):
    return (f'<node text="{text}" content-desc="{desc}" resource-id="" class="android.widget.Button" '
            f'clickable="{str(clickable).lower()}" password="{str(password).lower()}" bounds="{bounds}" />')


def _ui(*nodes):
    return ('<?xml version="1.0" ?><hierarchy rotation="0"><node class="android.widget.FrameLayout" '
            'bounds="[0,0][1080,2400]">' + "".join(nodes) + "</node></hierarchy>")


LANDING = _ui(_node("Login", bounds="[100,2000][980,2100]"))
SHEET = _ui(_node("Login", clickable=False, bounds="[100,1500][980,1560]"),
            _node("Continue", bounds="[100,1800][500,1900]"), _node("Cancel", bounds="[580,1800][980,1900]"))
HOME = _ui(_node("Files", bounds="[0,2200][270,2400]"), _node("Forms", bounds="[270,2200][540,2400]"))
# What Android Chrome's tree looks like with a password typed: the value in plain text.
CHROME_TREE = _ui(_node(PASSWORD, password=False, clickable=False))


class Device:
    """A fake emulator running the app's Okta flow. `outcome` decides what the
    page does after the password: home, rejected (back on Login) or stay."""

    def __init__(self, *, avd=OWN, outcome="home", firstrun=False, installed=True):
        self.avd, self.outcome, self.firstrun, self.installed = avd, outcome, firstrun, installed
        self.front, self.screen = "com.android.launcher3/.Launcher", ""
        self.calls: list[tuple[list[str], str | None, str]] = []  # (argv, stdin, front at the time)
        self.typed: list[str] = []
        self.violations: list[str] = []

    def __call__(self, cmd, **kw):
        self.calls.append((list(cmd), kw.get("input"), self.front))
        assert cmd[1] == "-s" and cmd[2] == SERIAL, f"adb call without -s {SERIAL}: {cmd}"
        args = cmd[3:]
        ok = lambda out="": subprocess.CompletedProcess(cmd, 0, out, "")  # noqa: E731
        reading = "uiautomator" in args or "screencap" in args or args[:2] == ["emu", "screenrecord"] and \
            "start" in args
        if reading and android.sign_in_surface(self.front):
            self.violations.append(f"{args[:3]} while {self.front} was in front")
            return ok(CHROME_TREE)
        if args[:3] == ["emu", "avd", "name"]:
            return ok(f"{self.avd}\nOK\n")
        if args[:2] == ["emu", "screenrecord"]:
            return ok("OK")
        if args[:4] == ["shell", "dumpsys", "activity", "activities"]:
            pkg, act = self.front.split("/")
            return ok(f"  topResumedActivity=ActivityRecord{{5c u0 {pkg}/{act} t3}}\n")
        if args[:3] == ["shell", "pm", "path"]:
            return ok(f"package:/data/app/{PKG}/base.apk\n") if self.installed else subprocess.CompletedProcess(cmd, 1, "", "")
        if args[:4] == ["shell", "cmd", "package", "resolve-activity"]:
            return ok(f"priority=0 preferredOrder=0\n{MAIN}\n")
        if args[:3] == ["shell", "pm", "list"]:
            return ok(f"package:com.android.chrome\npackage:{PKG}\npackage:com.android.settings\n")
        if args[:2] == ["shell", "monkey"]:
            self.front = MAIN
            self.screen = self.screen or LANDING
            return ok("Events injected: 1")
        if args[:3] == ["shell", "pm", "clear"] and args[3] == PKG:
            self.screen = ""
            return ok("Success")
        if "uiautomator" in args:
            return ok(self.screen + "UI hierchary dumped to: /dev/tty")
        if "screencap" in args:
            return subprocess.CompletedProcess(cmd, 0, b"\x89PNG fake", b"")
        if args[:3] == ["shell", "input", "tap"]:
            x, y = int(args[3]), int(args[4])
            if self.screen == LANDING and y > 1900:
                self.screen = SHEET
            elif self.screen == SHEET and 1800 <= y <= 1900 and x < 540:
                self.front = ("com.android.chrome/org.chromium.chrome.browser.firstrun.FirstRunActivity"
                              if self.firstrun else CHROME)
            return ok()
        if args == ["shell"]:  # input text on stdin
            line = (kw.get("input") or "").splitlines()[0]
            assert line.startswith("input text '")
            self.typed.append(line[len("input text '"):-1].replace("'\\''", "'").replace("%s", " "))
            return ok()
        if args[:3] == ["shell", "input", "keyevent"] and self.front == CHROME and len(self.typed) == 2:
            if self.outcome == "home":
                self.front, self.screen = MAIN, HOME
            elif self.outcome == "rejected":
                self.front, self.screen = MAIN, LANDING
            return ok()
        return ok()

    def argvs(self) -> list[str]:
        return [" ".join(c) for c, _, _ in self.calls]


def driver(dev, tmp_path=None, **kw):
    return signin.Driver(SERIAL, OWN, PKG, run=dev, sleep=lambda s: None, clock=_Clock(),
                         evidence=tmp_path, **kw)


class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 1.0
        return self.t


@pytest.fixture(autouse=True)
def fake_tools(monkeypatch):
    monkeypatch.setattr(android, "tool_path", lambda name: f"/sdk/{name}")
    monkeypatch.setattr(android.time, "sleep", lambda s: None)
    monkeypatch.setattr(android.shutil, "which", lambda name: None)  # no sips preview


# ---------------------------------------------------------------- what is in front


DUMPSYS_14 = """ACTIVITY MANAGER ACTIVITIES (dumpsys activity activities)
Display #0 (activities from top to bottom):
    * Task{8f u0 #12 type=standard A=10190:com.android.chrome}
  topResumedActivity=ActivityRecord{2d1 u0 com.android.chrome/org.chromium.chrome.browser.customtabs.CustomTabActivity t12}
"""


def test_top_activity_reads_the_activity_manager_and_falls_back_to_window_focus():
    def run(cmd, **kw):
        if cmd[-2:] == ["activity", "activities"]:
            return subprocess.CompletedProcess(cmd, 0, DUMPSYS_14, "")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    assert android.top_activity(SERIAL, run) == CHROME

    def run2(cmd, **kw):
        if cmd[-2:] == ["window", "windows"]:
            return subprocess.CompletedProcess(cmd, 0, f"  mCurrentFocus=Window{{9 u0 {PKG}/.MainActivity}}", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")
    assert android.top_activity(SERIAL, run2) == MAIN


@pytest.mark.parametrize("component,unsafe", [
    (CHROME, True),
    ("com.android.chrome/org.chromium.chrome.browser.firstrun.FirstRunActivity", True),
    ("org.mozilla.firefox/org.mozilla.fenix.customtabs.ExternalAppBrowserActivity", True),
    (f"{PKG}/com.okta.webauthenticationui.ForegroundActivity", True),
    (f"{PKG}/net.openid.appauth.RedirectUriReceiverActivity", True),
    ("", True),
    (MAIN, False),
    ("com.google.android.permissioncontroller/com.android.permissioncontroller.permission.ui.GrantPermissionsActivity", False),
])
def test_sign_in_surface(component, unsafe):
    assert (android.sign_in_surface(component) is not None) is unsafe


def test_runner_tools_never_read_or_capture_a_sign_in_page(tmp_path, monkeypatch):
    """The runner's describe/screenshot/record/tap-by-text refuse while Chrome is in front."""
    dev = Device()
    dev.front = CHROME
    monkeypatch.setattr(android, "RUN", dev)
    monkeypatch.setenv(android.ENV_SERIAL, SERIAL)
    for name, args in (("android_describe", {}), ("android_screenshot", {"label": "x"}),
                       ("android_tap", {"text": "Next"}), ("android_record", {"action": "start"})):
        out = android.tool_call(name, args, str(tmp_path))
        assert out["error"] == "sign_in_screen", (name, out)
        assert PASSWORD not in json.dumps(out)
    assert dev.violations == []
    assert not list(tmp_path.glob("*.png")) and not list(tmp_path.glob("*.webm"))


def test_health_probe_names_a_sign_in_page_without_reading_it(monkeypatch):
    dev = Device()
    monkeypatch.setattr(android, "RUN", dev)
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    dev_monkey = dev.__call__

    def run(cmd, **kw):  # the app opens straight into its Okta page
        out = dev_monkey(cmd, **kw)
        if cmd[3:5] == ["shell", "monkey"]:
            dev.front = CHROME
        return out
    monkeypatch.setattr(android, "RUN", run)
    problem = m.android_health(SERIAL, PKG, {"context": {}})
    assert problem.startswith("needs sign-in on Android") and dev.violations == []


# ---------------------------------------------------------------- the driver


def test_fresh_sign_in_types_blind_once_and_screenshots_only_back_in_the_app(tmp_path):
    dev = Device()
    code, line = driver(dev, tmp_path).sign_in(signin.Secrets(USER, PASSWORD))
    assert code == 0 and line.startswith("ok: signed in"), line
    assert dev.violations == []
    # Blind on the page: the username, Enter, the password, Enter. Once each.
    assert dev.typed == [USER, PASSWORD]
    pw_calls = [c for c in dev.calls if c[1] and "input text" in c[1] and PASSWORD.split("'")[-1] in c[1]]
    assert len(pw_calls) == 1 and pw_calls[0][2] == CHROME
    # Never on an argv; only on the stdin of `adb shell`.
    assert not any(PASSWORD in a or USER in a for a in dev.argvs())
    # Fresh: the app's data and the browser's cleared before the first launch, the browser again after.
    argv = dev.argvs()
    launch = next(i for i, a in enumerate(argv) if " monkey " in a)
    assert any(f"pm clear {PKG}" in a for a in argv[:launch])
    assert any("pm clear com.android.chrome" in a for a in argv[:launch])
    assert "pm clear com.android.chrome" in argv[-1]
    # Recording stopped before anything else touched the device.
    first_action = next(i for i, a in enumerate(argv) if "emu screenrecord" in a or " monkey " in a)
    assert "emu screenrecord stop" in argv[first_action]
    # The evidence screenshot, taken with the app's own activity in front.
    shot = [c for c in dev.calls if "screencap" in c[0]]
    assert len(shot) == 1 and shot[0][2] == MAIN
    assert (tmp_path / "android-signed-in.png").exists()


@pytest.mark.parametrize("outcome,code,says", [("rejected", 3, "rejected"), ("stay", 4, "never read")])
def test_a_failed_sign_in_is_never_retried_and_never_read(tmp_path, outcome, code, says):
    dev = Device(outcome=outcome)
    got, line = driver(dev, tmp_path, return_s=5).sign_in(signin.Secrets(USER, PASSWORD))
    assert got == code and says in line, line
    assert dev.typed.count(PASSWORD) == 1
    assert dev.violations == []
    assert "pm clear com.android.chrome" in dev.argvs()[-1]
    assert not list(tmp_path.glob("*.png")) and not list(tmp_path.glob("*.webm"))


def test_chrome_first_run_screen_stops_before_any_credential(tmp_path):
    dev = Device(firstrun=True)
    code, line = driver(dev, tmp_path).sign_in(signin.Secrets(USER, PASSWORD))
    assert code == 4 and "first-run" in line and dev.typed == [] and dev.violations == []


def test_only_the_legs_own_emulator(tmp_path):
    dev = Device(avd=OTHER)
    code, line = driver(dev, tmp_path).sign_in(signin.Secrets(USER, PASSWORD))
    assert code == 4 and OTHER in line and "left it alone" in line
    assert [c[0][3:] for c in dev.calls] == [["emu", "avd", "name"]]


@pytest.mark.parametrize("pw,code", [("", 6), ("has%sinside", 1), ("naïve", 1)])
def test_untypeable_or_missing_credentials_touch_nothing(pw, code):
    dev = Device()
    got, _ = driver(dev).sign_in(signin.Secrets(USER, pw))
    assert got == code and dev.calls == []


def test_probe_reads_only_the_apps_own_screen():
    dev = Device()
    code, line = driver(dev).probe()
    assert (code, line) == (5, "needs sign-in: the app shows 'Login'")
    dev = Device()
    dev.screen = HOME
    assert driver(dev, home_markers=("Files",)).probe() == (0, "ok: signed in")
    assert dev.typed == [] and dev.violations == []


# ---------------------------------------------------------------- CLI output: redaction


def test_main_reads_stdin_and_never_prints_a_secret(monkeypatch, capsys):
    seen = {}

    def leaky(self, secrets):  # a failure message that happens to carry both values
        seen["secrets"] = (secrets.username, secrets.password)
        return 4, f"unreachable: page said '{PASSWORD}' for {USER} token=eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.c2lnbmF0dXJlX3"
    monkeypatch.setattr(signin.Driver, "sign_in", leaky)
    code = signin.main(["signin", "--serial", SERIAL, "--avd", OWN, "--package", PKG],
                       stdin=io.StringIO(f"{USER}\n{PASSWORD}\n"))
    out = capsys.readouterr().out
    assert code == 4 and seen["secrets"] == (USER, PASSWORD)
    assert PASSWORD not in out and USER not in out and "eyJ" not in out
    assert "***" in out and "<username>" in out


def test_main_prints_only_the_type_of_an_unexpected_error(monkeypatch, capsys):
    def boom(self, secrets):
        raise ValueError(f"bad value {secrets.password}")
    monkeypatch.setattr(signin.Driver, "sign_in", boom)
    code = signin.main(["signin", "--serial", SERIAL, "--avd", OWN, "--package", PKG],
                       stdin=io.StringIO(f"{USER}\n{PASSWORD}\n"))
    out = capsys.readouterr().out
    assert code == 4 and out.strip() == "unreachable: ValueError"


def test_main_with_no_credentials_never_touches_the_device(monkeypatch, capsys):
    monkeypatch.setattr(signin.Driver, "sign_in", lambda *a: pytest.fail("signed in without credentials"))
    assert signin.main(["signin", "--serial", SERIAL, "--avd", OWN, "--package", PKG], stdin=io.StringIO("")) == 6


# ---------------------------------------------------------------- the wrapper script


def _stub(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def wrapper_env(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    # A real `vault` must never be reached: the token check is vault-safe.sh's.
    _stub(bindir / "vault", f'touch "{tmp_path}/vault-called"; exit 0\n')
    # vault-safe.sh check: the exit code under test. exec: VAR=FIELD pairs ->
    # exported values -> exec the command.
    _stub(tmp_path / "vault-safe.sh", f'''echo "$*" >> "{tmp_path}/vault-safe-calls"
if [[ "$2" == check ]]; then [[ -t 0 ]] && exit 99; echo "vault $1: check line"; exit "${{FAKE_CHECK_EXIT:-0}}"; fi
shift 4
while [[ "$1" != "--" ]]; do
  var="${{1%%=*}}"; field="${{1#*=}}"
  case "$field" in USER_KEY) export "$var=$FAKE_USER" ;; PW_KEY) export "$var=$FAKE_PW" ;; *) exit 1 ;; esac
  shift
done
shift; exec "$@"
''')
    # The "python" that runs the driver: records its argv and a hash of its stdin, says ok.
    _stub(tmp_path / "py", f'''printf '%s\\n' "$*" > "{tmp_path}/driver-argv"
shasum -a 256 > "{tmp_path}/driver-stdin.sha"
echo "ok: signed in"
''')
    cfg = tmp_path / "qa-runner.env"
    cfg.write_text("QA_RUNNER_VAULT_ADDR=https://vault.example.com\n")
    env = {"PATH": f"{bindir}:{os.environ['PATH']}", "HOME": str(tmp_path), "QA_RUNNER_ENV_FILE": str(cfg),
           "QA_RUNNER_VAULT_SAFE": str(tmp_path / "vault-safe.sh"), "QA_RUNNER_ANDROID_PYTHON": str(tmp_path / "py"),
           "UAT_SESSIONS_DIR": str(tmp_path / "sessions"), "FAKE_USER": USER, "FAKE_PW": PASSWORD}
    return tmp_path, env


ARGS = ["forms-integ", "--vault", "npe:mnt:qa/agent2", "--user-key", "USER_KEY", "--password-key", "PW_KEY",
        "--", "--serial", SERIAL, "--avd", OWN, "--package", PKG]


def test_wrapper_pipes_the_credentials_and_prints_none(wrapper_env):
    import hashlib
    tmp, env = wrapper_env
    r = subprocess.run(["bash", str(WRAPPER), *ARGS], capture_output=True, text=True, timeout=30, env=env)
    assert r.returncode == 0 and r.stdout.strip() == "ok: signed in", r.stdout + r.stderr
    assert PASSWORD not in r.stdout + r.stderr
    assert (tmp / "driver-stdin.sha").read_text().split()[0] == hashlib.sha256(
        f"{USER}\n{PASSWORD}\n".encode()).hexdigest()
    argv = (tmp / "driver-argv").read_text()
    assert PASSWORD not in argv and USER not in argv and f"signin --serial {SERIAL}" in argv
    log = (tmp / "sessions" / "signin.log").read_text()
    assert PASSWORD not in log and USER not in log and "exit=0 ok" in log
    assert oct((tmp / "sessions").stat().st_mode)[-3:] == "700"


@pytest.mark.parametrize("check,says,logged", [
    ("3", "not logged in to npe", "vault-token"),
    ("4", "npe unreachable", "vault-unreachable"),
    ("5", "expires within minutes", "vault-ttl-low"),
    ("1", "token check failed (exit 1: vault npe: check line)", "vault-check-1"),
])
@pytest.mark.parametrize("dry", [False, True])
def test_wrapper_maps_the_vault_safe_check_and_never_opens_a_login(wrapper_env, check, says, logged, dry):
    tmp, env = wrapper_env
    args = ARGS[:7] + (["--dry-run"] if dry else []) + ARGS[7:]
    r = subprocess.run(["bash", str(WRAPPER), *args], capture_output=True, text=True, timeout=30,
                       env={**env, "FAKE_CHECK_EXIT": check})
    assert r.returncode == 6 and says in r.stdout and "no sign-in attempted" in r.stdout, r.stdout + r.stderr
    assert (tmp / "vault-safe-calls").read_text().splitlines() == ["npe check"]  # check only: no exec, no login
    assert not (tmp / "driver-argv").exists() and not (tmp / "vault-called").exists()
    assert f"forms-integ {logged}" in (tmp / "sessions" / "signin.log").read_text()


def test_wrapper_dry_run_checks_the_token_and_reads_nothing(wrapper_env):
    tmp, env = wrapper_env
    args = ARGS[:7] + ["--dry-run"] + ARGS[7:]
    r = subprocess.run(["bash", str(WRAPPER), *args], capture_output=True, text=True, timeout=30, env=env)
    assert r.returncode == 0 and r.stdout.startswith("dry-run: would sign forms-integ in"), r.stdout + r.stderr
    assert (tmp / "vault-safe-calls").read_text().splitlines() == ["npe check"]
    assert not (tmp / "driver-argv").exists() and not (tmp / "vault-called").exists()


def test_wrapper_refuses_a_bad_vault_spec(wrapper_env):
    _, env = wrapper_env
    bad = [a if a != "npe:mnt:qa/agent2" else "dev:mnt:qa/agent2" for a in ARGS]
    assert subprocess.run(["bash", str(WRAPPER), *bad], capture_output=True, env=env, timeout=30).returncode == 1


# ---------------------------------------------------------------- dispatcher


VAULT = {"env": "npe", "mount": "mnt", "path": "qa/agent2", "user_key": "USER_KEY", "password_key": "PW_KEY"}


def _profile(tmp_path, *, deny=m.KEYCHAIN_DENY + m.VAULT_DENY, allow=(), vault=VAULT):
    s = tmp_path / "settings.json"
    s.write_text(json.dumps({"permissions": {"allow": list(allow), "deny": list(deny)}}))
    return {"agent": "qa-runner", "cwd": str(tmp_path), "settings": str(s),
            "logins": [{"label": "forms-integ", "surface": "android", "vault": vault}],
            "context": {"scripts_dir": "/scripts", "android_avd": OWN, "android_port": 5584,
                        "android_package": PKG, "android_home_markers": ["Files"]}}


@pytest.fixture(autouse=True)
def sessions(tmp_path, monkeypatch):
    monkeypatch.setenv("UAT_SESSIONS_DIR", str(tmp_path / "sessions"))


def test_an_android_login_needs_vault_config_and_vault_denied_to_the_runner(tmp_path):
    assert m._check_logins("p", _profile(tmp_path)) is None
    assert "Bash(vault:*)" in m._check_logins("p", _profile(tmp_path, deny=m.KEYCHAIN_DENY))
    assert "password_key" in m._check_logins("p", _profile(tmp_path, vault={**VAULT, "password_key": ""}))
    assert "env" in m._check_logins("p", _profile(tmp_path, vault={**VAULT, "env": "dev"}))
    for rule in ("Bash(bash /scripts/android-signin.sh:*)", "Bash(vault kv get:*)"):
        assert "would let the runner read a stored password" in m._check_logins("p", _profile(tmp_path, allow=[rule]))


def test_the_signin_command_carries_no_secret_and_targets_the_own_emulator(tmp_path):
    prof = _profile(tmp_path)
    cmd = m._signin_cmd(prof, prof["logins"][0], probe=False, evidence=tmp_path)
    assert cmd[:3] == ["bash", "/scripts/android-signin.sh", "forms-integ"]
    assert cmd[cmd.index("--vault") + 1] == "npe:mnt:qa/agent2"
    driver_args = cmd[cmd.index("--") + 1:]
    assert driver_args[:6] == ["--serial", SERIAL, "--avd", OWN, "--package", PKG]
    assert driver_args[driver_args.index("--home-markers") + 1] == "Files"
    assert "--probe" in m._signin_cmd(prof, prof["logins"][0], probe=True)


def test_ios_web_preflight_leaves_android_logins_to_the_emulator_step(tmp_path, monkeypatch):
    monkeypatch.setattr(m.subprocess, "run", lambda *a, **k: pytest.fail("ran a sign-in script"))
    assert m._preflight_login(_profile(tmp_path)) is None


def test_android_preflight_signs_in_after_install_and_guards_the_hour(tmp_path, monkeypatch):
    prof = _profile(tmp_path)
    order: list[str] = []
    monkeypatch.setattr(m.android, "boot", lambda *a, **k: order.append("boot") or {"serial": SERIAL, "booted_here": True})
    monkeypatch.setattr(m.android, "reset_settings", lambda *a, **k: {})
    monkeypatch.setattr(m.android, "install", lambda *a, **k: order.append("install") or {"version_name": "2.2.2"})
    monkeypatch.setattr(m, "android_health", lambda *a, **k: order.append("health"))
    monkeypatch.setattr(m, "_stop_android", lambda *a: order.append("stop"))

    class Apk:
        path = tmp_path / "a.apk"

        def describe(self):
            return "file"

    async def pull(*a, **k):
        return Apk()
    from src.app import android_apk
    monkeypatch.setattr(android_apk, "pull", pull)
    runs = []

    def run_signin(cmd, timeout):
        runs.append(cmd)
        order.append("signin")
        return 4, "unreachable: still on the sign-in page 60 s after submitting the password"
    monkeypatch.setattr(m, "_run_signin", run_signin)
    run = {"evidence_dir": str(tmp_path / "ev"), "builds": []}
    problem, ready = m._preflight_android(run, prof)
    assert order == ["boot", "install", "signin", "stop"] and ready is None
    assert problem["code"] == "blocked_environment" and "automatic sign-in unreachable" in problem["detail"]
    assert "--probe" not in runs[0] and runs[0][runs[0].index("--evidence") + 1] == str(tmp_path / "ev")
    # Within the hour after a failure: no second attempt (Okta lockout).
    order.clear()
    problem, _ = m._preflight_android(run, prof)
    assert "signin" not in order and "next try after" in problem["detail"] and len(runs) == 1


def test_android_signin_unreachable_with_vault_expired_closes_blocked_environment_naming_vault(tmp_path, monkeypatch):
    """The token expired after the pre-check: the leg still closes
    blocked_environment (counts unchanged), but the detail names Vault."""
    stub = tmp_path / "vault-safe.sh"
    stub.write_text('#!/bin/sh\necho "vault $1: no valid token (expired or not logged in)"\nexit 3\n')
    stub.chmod(0o755)
    monkeypatch.setenv("QA_RUNNER_VAULT_SAFE", str(stub))
    monkeypatch.delenv("UAT_VAULT_OWNER", raising=False)
    prof = _profile(tmp_path)
    monkeypatch.setattr(m.android, "boot", lambda *a, **k: {"serial": SERIAL, "booted_here": True})
    monkeypatch.setattr(m.android, "reset_settings", lambda *a, **k: {})
    monkeypatch.setattr(m.android, "install", lambda *a, **k: {"version_name": "2.2.2"})
    monkeypatch.setattr(m, "android_health", lambda *a, **k: None)
    monkeypatch.setattr(m, "_stop_android", lambda *a: None)

    class Apk:
        path = tmp_path / "a.apk"

        def describe(self):
            return "file"

    async def pull(*a, **k):
        return Apk()
    from src.app import android_apk
    monkeypatch.setattr(android_apk, "pull", pull)
    monkeypatch.setattr(m, "_run_signin", lambda cmd, timeout: (4, "unreachable: still on the sign-in page"))
    problem, ready = m._preflight_android({"evidence_dir": str(tmp_path / "ev"), "builds": []}, prof)
    assert ready is None and problem["code"] == "blocked_environment"
    assert problem["detail"].startswith("preflight: needs sign-in as forms-integ (android): "
                                        "Vault npe expired, Ram must log in")
    assert "automatic sign-in unreachable" not in problem["detail"]
