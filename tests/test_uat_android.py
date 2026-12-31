"""Android UAT legs (n33): the leg's own emulator, the build it installs, and
the tools the runner drives it with.

40 forms-android cases were Not Run no_runner_profile in the p3 re-measure
(2026-12-14) because the dispatcher had only iOS and web legs. Every device
call here is faked: no test reaches adb, an emulator or Bitrise.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import httpx
import pytest

from src.app import android_apk
from src.cli.commands import uat_run_cmd
from src.uat_mcp import android
from src.uat_mcp import server as uat_server

OWN, OTHER = "tpb_runner_android", "qa_sk3462_api36"
PKG = "com.example.app.integ"


class FakeAdb:
    """Answers adb by (serial, args). `avds` maps a serial to the AVD running there."""

    def __init__(self, avds=None, *, boot_after=0, install=("Success",)):
        self.avds = dict(avds or {})
        self.calls: list[list[str]] = []
        self.boot_after = boot_after
        self.install = list(install)

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        if cmd[0].endswith("emulator") and cmd[1:] == ["-list-avds"]:
            return subprocess.CompletedProcess(cmd, 0, f"{OWN}\n{OTHER}\n", "")
        assert cmd[1] == "-s", f"adb call without -s: {cmd}"
        serial, args = cmd[2], cmd[3:]
        ok = lambda out="": subprocess.CompletedProcess(cmd, 0, out, "")  # noqa: E731
        if args[:3] == ["emu", "avd", "name"]:
            name = self.avds.get(serial)
            return ok(f"{name}\nOK\n") if name else subprocess.CompletedProcess(cmd, 1, "", "error: device not found")
        if args[:2] == ["emu", "kill"]:
            self.avds.pop(serial, None)
            return ok("OK")
        if args[:3] == ["shell", "getprop", "sys.boot_completed"]:
            if self.boot_after > 0:
                self.boot_after -= 1
                return subprocess.CompletedProcess(cmd, 1, "", "device offline")
            return ok("1\n")
        if args[0] == "install":
            out = self.install.pop(0)
            return subprocess.CompletedProcess(cmd, 0 if out == "Success" else 1, out, "")
        if args[:3] == ["shell", "dumpsys", "package"]:
            return ok("    versionCode=101 minSdk=26\n    versionName=2.2.2-integ\n")
        if args[:4] == ["shell", "dumpsys", "activity", "activities"]:
            return ok(f"  topResumedActivity=ActivityRecord{{1a2b u0 {PKG}/.MainActivity t9}}\n")
        return ok("")

    def args_on(self, serial):
        return [c[3:] for c in self.calls if len(c) > 2 and c[2] == serial]

    def serials(self):
        return {c[2] for c in self.calls if len(c) > 2 and c[1] == "-s"}


@pytest.fixture(autouse=True)
def fake_tools(monkeypatch, tmp_path):
    monkeypatch.setattr(android, "tool_path", lambda name: f"/sdk/{name}")
    monkeypatch.delenv(android.ENV_SERIAL, raising=False)
    monkeypatch.delenv(android.ENV_PACKAGE, raising=False)


# ---------------------------------------------------------------- isolation


def test_every_adb_call_names_the_serial():
    fake = FakeAdb({"emulator-5584": OWN})
    android.adb("emulator-5584", "shell", "true", run=fake)
    assert fake.calls == [["/sdk/adb", "-s", "emulator-5584", "shell", "true"]]
    with pytest.raises(android.AndroidError):
        android.adb("", "devices", run=fake)


def test_boot_refuses_a_port_another_avd_holds_and_leaves_it_alone(tmp_path):
    """Lead · QA's emulator on the port: never killed, reused or touched again."""
    fake = FakeAdb({"emulator-5554": OTHER})
    started = []
    with pytest.raises(android.AndroidError, match=f"held by AVD {OTHER}"):
        android.boot(OWN, 5554, log=tmp_path / "e.log", run=fake, popen=lambda *a, **k: started.append(a))
    assert started == []
    assert fake.args_on("emulator-5554") == [["emu", "avd", "name"]]


def test_boot_starts_the_own_avd_on_its_port_and_waits(tmp_path):
    fake = FakeAdb({"emulator-5554": OTHER}, boot_after=2)
    started = []

    def popen(cmd, **kw):
        started.append((cmd, kw.get("start_new_session")))
        fake.avds["emulator-5584"] = OWN

    out = android.boot(OWN, 5584, log=tmp_path / "e.log", run=fake, popen=popen, sleep=lambda s: None)
    assert out == {"serial": "emulator-5584", "booted_here": True}
    cmd, own_session = started[0]
    assert cmd[:5] == ["/sdk/emulator", "-avd", OWN, "-port", "5584"] and "-no-window" in cmd
    assert own_session is True
    assert fake.serials() == {"emulator-5584"}


def test_boot_reuses_the_own_avd_already_running(tmp_path):
    fake = FakeAdb({"emulator-5584": OWN})
    out = android.boot(OWN, 5584, log=tmp_path / "e.log", run=fake,
                       popen=lambda *a, **k: pytest.fail("started a second emulator"))
    assert out["booted_here"] is False


def test_stop_kills_only_the_own_avd():
    fake = FakeAdb({"emulator-5584": OTHER})
    assert "left running" in android.stop(OWN, 5584, run=fake)
    assert ["emu", "kill"] not in fake.args_on("emulator-5584")
    fake = FakeAdb({"emulator-5584": OWN})
    assert android.stop(OWN, 5584, run=fake) is None
    assert ["emu", "kill"] in fake.args_on("emulator-5584")


def test_install_replaces_a_build_signed_with_another_key(tmp_path):
    """SK-3462 moved integ from the debug key to the upload key."""
    fake = FakeAdb(install=["Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE: signatures do not match]", "Success"])
    out = android.install("emulator-5584", tmp_path / "a.apk", PKG, run=fake)
    assert ["uninstall", PKG] in fake.args_on("emulator-5584")
    assert out == {"version_name": "2.2.2-integ", "version_code": "101"}


def test_install_failure_is_an_error_with_adb_words(tmp_path):
    fake = FakeAdb(install=["Failure [INSTALL_FAILED_INSUFFICIENT_STORAGE]"])
    with pytest.raises(android.AndroidError, match="INSUFFICIENT_STORAGE"):
        android.install("emulator-5584", tmp_path / "a.apk", PKG, run=fake)


# ---------------------------------------------------------------- runner tools

UI = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?><hierarchy rotation="0">
<node index="0" text="" resource-id="" class="android.widget.FrameLayout" bounds="[0,0][1080,2400]" clickable="false">
<node index="0" text="Login" resource-id="com.example:id/login" class="android.widget.Button" content-desc="" clickable="true" enabled="true" bounds="[487,1234][593,1286]" />
<node index="1" text="Login help" resource-id="" class="android.widget.TextView" content-desc="" clickable="true" bounds="[400,1400][700,1450]" />
<node index="2" text="hunter2" resource-id="com.example:id/pw" class="android.widget.EditText" password="true" clickable="true" bounds="[0,1500][1080,1600]" />
<node index="3" text="" resource-id="" class="android.view.View" clickable="false" bounds="[0,0][0,0]" />
</node></hierarchy>UI hierchary dumped to: /dev/tty"""


def test_parse_ui_lists_actionable_elements_and_hides_passwords():
    els = android.parse_ui(UI)
    # The bare root layout and the zero-size view are left out.
    assert [e.get("text") for e in els] == ["Login", "Login help", None]
    login = els[0]
    assert login["id"] == "login" and (login["x"], login["y"]) == (540, 1260) and login["clickable"]
    assert els[2]["password"] is True and "hunter2" not in json.dumps(els)


def test_find_prefers_exact_matches():
    els = android.parse_ui(UI)
    assert [e["text"] for e in android.find(els, text="Login")] == ["Login"]
    assert [e["text"] for e in android.find(els, text="login")] == ["Login", "Login help"]
    assert android.find(els, resource_id="pw")[0]["id"] == "pw"


def test_escape_text_survives_the_device_shell():
    assert android.escape_text("a b&c's") == "a%sb\\&c\\'s"


def test_tools_need_the_legs_emulator(tmp_path):
    out = android.tool_call("android_describe", {}, str(tmp_path))
    assert out["error"] == "no_emulator"


def test_tools_refuse_a_serial_argument(tmp_path, monkeypatch):
    monkeypatch.setenv(android.ENV_SERIAL, "emulator-5584")
    out = android.tool_call("android_tap", {"serial": "emulator-5554", "x": 1, "y": 1}, str(tmp_path))
    assert out["error"] == "bad_arguments" and "this leg's own" in out["message"]


def test_tap_by_text_asks_for_an_index_when_ambiguous(tmp_path, monkeypatch):
    monkeypatch.setenv(android.ENV_SERIAL, "emulator-5584")
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if "uiautomator" in cmd:
            return subprocess.CompletedProcess(cmd, 0, UI, "")
        if cmd[-2:] == ["activity", "activities"]:
            return subprocess.CompletedProcess(cmd, 0, f"topResumedActivity=ActivityRecord{{1 u0 {PKG}/.Main t1}}", "")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(android, "RUN", run)
    monkeypatch.setattr(android.time, "sleep", lambda s: None)
    out = android.tool_call("android_tap", {"text": "login"}, str(tmp_path))
    assert out["error"] == "ambiguous" and len(out["matches"]) == 2
    out = android.tool_call("android_tap", {"text": "Login"}, str(tmp_path))
    assert out["tapped"]["id"] == "login"
    assert calls[-1][-4:] == ["input", "tap", "540", "1260"]
    assert all(c[1:3] == ["-s", "emulator-5584"] for c in calls)


def test_server_lists_android_tools_only_on_an_android_leg(monkeypatch):
    names = lambda: {t.name for t in asyncio.run(uat_server.list_tools())}  # noqa: E731
    assert not any(n.startswith("android_") for n in names())
    monkeypatch.setenv(android.ENV_SERIAL, "emulator-5584")
    assert {"android_describe", "android_tap", "android_screenshot", "android_record"} <= names()


def test_screenshot_answer_carries_the_image(tmp_path):
    preview = tmp_path / "s.preview.jpg"
    preview.write_bytes(b"\xff\xd8jpeg")
    out = uat_server._android_answer("android_screenshot", {"path": str(tmp_path / "s.png"), "preview": str(preview)})
    assert [c.type for c in out] == ["text", "image"]


# ---------------------------------------------------------------- APK pull

APP = "app-slug"
SOURCE = {"kind": "bitrise", "app_slug": APP, "workflow": "integ", "branch": "develop"}
MERGE, BUILT = "a" * 40, "b" * 40


class FakeGitHub:
    def __init__(self, status):
        self.status = status

    async def compare_commits(self, repo, base, head):
        return None if self.status is None else {"status": self.status}


def bitrise(seen, *, builds=None, status_code=200):
    builds = builds if builds is not None else [
        {"slug": "b101", "build_number": 101, "commit_hash": BUILT, "status": 1, "triggered_workflow": "integ"},
        {"slug": "b100", "build_number": 100, "commit_hash": "c" * 40, "status": 1, "triggered_workflow": "integ"}]

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if status_code != 200:
            return httpx.Response(status_code)
        path = req.url.path
        if path.endswith(f"/apps/{APP}/builds"):
            return httpx.Response(200, json={"data": builds})
        if path.endswith("/builds/b101/artifacts"):
            return httpx.Response(200, json={"data": [
                {"slug": "t", "title": "app-integ-androidTest.apk", "artifact_type": "android-apk"},
                {"slug": "m", "title": "mapping.txt", "artifact_type": "file"},
                {"slug": "x", "title": "app-integ-release.apk", "artifact_type": "android-apk",
                 "artifact_meta": {"app_info": {"package_name": PKG, "version_name": "2.2.2-integ"}}}]})
        if path.endswith("/artifacts/x"):
            return httpx.Response(200, json={"data": {"expiring_download_url": "https://storage.example/apk?sig=1"}})
        if req.url.host == "storage.example":
            return httpx.Response(200, content=b"PK\x03\x04" + b"\0" * 1_100_000)
        return httpx.Response(404)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def pull(seen, *, github=None, token="tok", merge=MERGE, cache, **kw):
    async def go():
        async with bitrise(seen, **kw) as client:
            return await android_apk.pull(SOURCE, repo="acme/app", merge_commit=merge, package=PKG,
                                          client=client, github=github, token=token, cache_dir=cache)
    return asyncio.run(go())


def test_no_token_is_needs_login_with_the_way_to_add_one(monkeypatch):
    monkeypatch.setattr(android_apk, "bitrise_token", lambda: None)
    with pytest.raises(android_apk.ApkUnavailable) as e:
        asyncio.run(android_apk.pull(SOURCE, repo="acme/app", merge_commit=MERGE, package=PKG))
    assert e.value.code == "blocked_environment"
    assert e.value.detail.startswith("needs login:") and android_apk.KEYCHAIN_ITEM in e.value.detail


def test_a_refused_token_is_needs_login(tmp_path):
    with pytest.raises(android_apk.ApkUnavailable, match="needs login: Bitrise refused the API token"):
        pull([], status_code=401, cache=tmp_path)


def test_the_newest_build_with_the_change_is_downloaded_without_the_token(tmp_path):
    seen: list[httpx.Request] = []
    apk = pull(seen, github=FakeGitHub("ahead"), cache=tmp_path)
    assert apk.contains == "yes" and apk.build.startswith("#101") and apk.commit == BUILT
    assert apk.path.read_bytes()[:4] == b"PK\x03\x04" and apk.path.name.endswith("app-integ-release.apk")
    api = [r for r in seen if r.url.host == "api.bitrise.io"]
    assert api and all(r.headers["Authorization"] == "tok" for r in api)
    download = [r for r in seen if r.url.host == "storage.example"]
    assert download and "authorization" not in download[0].headers
    # Cached: a second pull downloads nothing.
    again: list[httpx.Request] = []
    pull(again, github=FakeGitHub("ahead"), cache=tmp_path)
    assert not [r for r in again if r.url.host == "storage.example"]


def test_a_build_without_the_change_waits(tmp_path):
    with pytest.raises(android_apk.ApkUnavailable) as e:
        pull([], github=FakeGitHub("behind"), cache=tmp_path)
    assert e.value.code == "waiting_for_build" and e.value.detail.startswith("acme/app: ")


def test_an_unanswered_compare_is_said_never_read_as_not_built(tmp_path):
    with pytest.raises(android_apk.ApkUnavailable) as e:
        pull([], github=FakeGitHub(None), cache=tmp_path)
    assert e.value.code == "blocked_environment" and "could not confirm" in e.value.detail


def test_no_successful_build(tmp_path):
    with pytest.raises(android_apk.ApkUnavailable, match="no successful integ build on develop"):
        pull([], builds=[], cache=tmp_path)


def test_a_file_source_is_an_unverified_build(tmp_path):
    f = tmp_path / "app.apk"
    f.write_bytes(b"PK\x03\x04" + b"\0" * 1_100_000)
    apk = asyncio.run(android_apk.pull({"kind": "file", "path": str(f)}, repo=None, merge_commit=None, package=PKG))
    assert apk.contains == "unverified" and "unverified" in apk.describe()
    f.write_bytes(b"not an apk")
    with pytest.raises(android_apk.ApkUnavailable, match="not an APK"):
        asyncio.run(android_apk.pull({"kind": "file", "path": str(f)}, repo=None, merge_commit=None, package=PKG))


# ---------------------------------------------------------------- dispatcher


def profile(tmp_path, **ctx):
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"permissions": {"allow": [], "deny": []}}))
    return {"repos": ["acme/app"], "surfaces": ["mobile"], "agent": "qa-runner", "cwd": str(tmp_path),
            "settings": str(settings),
            "context": {"android_avd": OWN, "android_port": 5584, "android_package": PKG,
                        "apk_source": SOURCE, **ctx}}


def test_check_profile_validates_android_keys(tmp_path):
    assert uat_run_cmd._check_profile("a", profile(tmp_path)) is None
    assert "android_package" in uat_run_cmd._check_profile("a", profile(tmp_path, android_package=""))
    assert "even port" in uat_run_cmd._check_profile("a", profile(tmp_path, android_port=5585))
    assert "one device" in uat_run_cmd._check_profile("a", profile(tmp_path, simulator_udid="SIM"))


def test_prompt_names_the_android_tools_and_the_installed_build(tmp_path):
    run = {"ticket_key": "SK-1", "run_id": 1, "evidence_dir": str(tmp_path)}
    text = uat_run_cmd.build_prompt(run, "forms-android", profile(tmp_path, android_build="2.2.2-integ (101)"))
    assert "android_describe" in text and "never Bash adb" in text
    assert "android_build: 2.2.2-integ (101)" in text
    assert "apk_source" not in text and "sim_settings" not in text


def test_an_android_leg_gets_no_ios_simulator_server(tmp_path, monkeypatch):
    monkeypatch.setattr(uat_run_cmd, "_inherited_server", lambda name, cwd: {"command": "npx", "args": [name]})
    monkeypatch.setattr(uat_run_cmd, "_mcp_command", lambda: "/bin/testplan-uat-mcp")
    servers = uat_run_cmd._mcp_servers(profile(tmp_path), {})["mcpServers"]
    assert "ios-simulator" not in servers and uat_run_cmd.MCP_NAME in servers


def test_preflight_maps_a_missing_build_to_a_wait(tmp_path, monkeypatch):
    async def no_build(*a, **k):
        raise android_apk.ApkUnavailable("waiting_for_build", "acme/app: newest build lacks it")

    monkeypatch.setattr(android_apk, "pull", no_build)
    monkeypatch.setattr(android, "boot", lambda *a, **k: pytest.fail("booted without a build"))
    run = {"evidence_dir": str(tmp_path), "builds": [{"repo": "acme/app", "merge_commit": MERGE}]}
    problem, ready = uat_run_cmd._preflight_android(run, profile(tmp_path))
    assert problem == {"code": "waiting_for_build", "detail": "acme/app: newest build lacks it"} and ready is None


def test_preflight_installs_and_hands_the_build_to_the_leg(tmp_path, monkeypatch):
    apk = tmp_path / "a.apk"

    async def got(source, **kw):
        assert kw["merge_commit"] == MERGE and kw["package"] == PKG
        return android_apk.Apk(path=apk, source="Bitrise", build="#101 (integ on develop)", commit=BUILT, contains="yes")

    monkeypatch.setattr(android_apk, "pull", got)
    monkeypatch.setattr(android, "boot", lambda avd, port, **k: {"serial": android.serial_for(port), "booted_here": True})
    monkeypatch.setattr(android, "reset_settings", lambda *a, **k: {})
    monkeypatch.setattr(android, "install", lambda serial, path, pkg: {"version_name": "2.2.2-integ", "version_code": "101"})
    monkeypatch.setattr(uat_run_cmd, "android_health", lambda serial, pkg, prof: None)
    run = {"evidence_dir": str(tmp_path), "builds": [{"repo": "acme/app", "merge_commit": MERGE}]}
    problem, ready = uat_run_cmd._preflight_android(run, profile(tmp_path))
    assert problem is None
    assert ready["context"]["android_build"] == (
        f"{PKG} 2.2.2-integ (101) from Bitrise #101 (integ on develop) at {BUILT[:10]}")


def test_a_failed_install_stops_the_own_emulator(tmp_path, monkeypatch):
    async def got(source, **kw):
        return android_apk.Apk(path=tmp_path / "a.apk", source="file", build="a.apk")

    stopped = []
    monkeypatch.setattr(android_apk, "pull", got)
    monkeypatch.setattr(android, "boot", lambda avd, port, **k: {"serial": "emulator-5584", "booted_here": True})
    monkeypatch.setattr(android, "reset_settings", lambda *a, **k: {})

    def bad_install(*a):
        raise android.AndroidError("adb install of a.apk failed: Failure [X]")

    monkeypatch.setattr(android, "install", bad_install)
    monkeypatch.setattr(android, "stop", lambda avd, port: stopped.append((avd, port)))
    monkeypatch.setattr(android, "avd_name", lambda serial, run=None: None)
    problem, _ = uat_run_cmd._preflight_android({"evidence_dir": str(tmp_path), "builds": []}, profile(tmp_path))
    assert problem["code"] == "blocked_environment" and "Failure [X]" in problem["detail"]
    assert stopped == [(OWN, 5584)]


def test_run_leg_binds_the_tool_server_to_the_own_emulator(tmp_path, monkeypatch):
    seen = {}

    def servers(prof, env_vars):
        seen.update(env_vars)
        raise RuntimeError("stop here")

    monkeypatch.setattr(uat_run_cmd, "_mcp_servers", servers)
    run = {"run_id": 1, "evidence_dir": str(tmp_path), "ticket_key": "SK-1"}
    with pytest.raises(RuntimeError):
        uat_run_cmd.run_leg(run, "forms-android", profile(tmp_path), wall_clock_min=1, budget_usd=None)
    assert seen[android.ENV_SERIAL] == "emulator-5584" and seen[android.ENV_PACKAGE] == PKG
    assert android.ENV_ADB in seen and "UAT_SIMULATOR_UDID" not in seen


# ---------------------------------------------------------------- health check

CHECK = Path(__file__).resolve().parents[1] / "ops/launchd/runner-tools-check.sh"


def _sdk(tmp_path: Path, avds: str) -> Path:
    sdk = tmp_path / "sdk"
    for sub, name, body in (("platform-tools", "adb", "exit 0"),
                            ("emulator", "emulator", f"printf '{avds}'")):
        (sdk / sub).mkdir(parents=True)
        f = sdk / sub / name
        f.write_text(f"#!/bin/sh\n{body}\n")
        f.chmod(0o755)
    return sdk


def _check(tmp_path: Path, sdk: Path, profiles: dict, *, dry: bool = True) -> subprocess.CompletedProcess:
    (tmp_path / "home").mkdir(exist_ok=True)
    pf = tmp_path / "profiles.json"
    pf.write_text(json.dumps(profiles, indent=2))
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path / "home"), "TPB_STATE_DIR": str(tmp_path / "state"),
           "TPB_DISPATCH_PLIST": str(tmp_path / "none.plist"), "TPB_RUNNER_TOOLS": "sh",
           "TPB_REPO": str(tmp_path), "TPB_PROFILES": str(pf), "TPB_ANDROID_SDKS": str(sdk),
           "TPB_NOTIFY_LOG": str(tmp_path / "alerts.log")}
    return subprocess.run(["sh", str(CHECK), *(["--print"] if dry else [])], env=env, capture_output=True, text=True, timeout=30)


def test_health_checks_android_tools_only_when_a_profile_names_an_avd(tmp_path):
    sdk = _sdk(tmp_path, f"{OWN}\\n")
    out = _check(tmp_path, sdk, {"ios": {"context": {"simulator_udid": "X"}}})
    assert out.returncode == 0 and "adb" not in out.stdout
    out = _check(tmp_path, sdk, {"android": {"context": {"android_avd": OWN}}})
    assert out.returncode == 0, out.stdout
    assert f"adb               {sdk}/platform-tools/adb" in out.stdout
    assert f"avd:{OWN} present" in out.stdout


def test_health_alerts_on_a_missing_avd(tmp_path):
    sdk = _sdk(tmp_path, "someone_elses\\n")
    profiles = {"android": {"context": {"android_avd": OWN}}}
    printed = _check(tmp_path, sdk, profiles)  # --print: a dry run, no alert
    assert printed.returncode == 1 and f"avd:{OWN}" in printed.stdout and "MISSING" in printed.stdout
    assert not (tmp_path / "alerts.log").exists()
    out = _check(tmp_path, sdk, profiles, dry=False)
    assert out.returncode == 1 and f"MISSING on the launchd PATH: avd:{OWN}" in out.stdout
    assert f"avd:{OWN}" in (tmp_path / "alerts.log").read_text()
