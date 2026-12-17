"""android_settings network offline/online (n46): airplane mode on the leg's
own emulator only, and always turned back.

SK-3466 edge_cases:2 ("Address lookup fails while offline") was Not Run
not_automatable in run 245 because android_settings had only font_scale and
dark_mode. Every device call here is faked: no test reaches adb.
"""

from __future__ import annotations

import signal
import subprocess
import types

import pytest

from src.cli.commands import uat_run_cmd
from src.uat_mcp import android
from src.uat_mcp import server as uat_server

OWN, SERIAL = "tpb_runner_android", "emulator-5584"
PKG = "com.example.app.integ"


class FakeNet:
    """adb that keeps airplane mode per serial and answers what Android would."""

    def __init__(self, *, airplane=False, avd=OWN, stuck=False, refuse=False):
        self.airplane = {SERIAL: airplane}
        self.avd = avd
        self.stuck = stuck      # airplane mode flips but the default network never goes away
        self.refuse = refuse    # the airplane-mode command itself fails
        self.calls: list[list[str]] = []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        assert cmd[1] == "-s", f"adb call without -s: {cmd}"
        serial, args = cmd[2], cmd[3:]
        ok = lambda out="": subprocess.CompletedProcess(cmd, 0, out, "")  # noqa: E731
        if args[:3] == ["emu", "avd", "name"]:
            return ok(f"{self.avd}\nOK\n") if self.avd else subprocess.CompletedProcess(cmd, 1, "", "not found")
        if args[:4] == ["shell", "cmd", "connectivity", "airplane-mode"]:
            if len(args) == 5:
                if self.refuse:
                    return subprocess.CompletedProcess(cmd, 255, "", "Security exception")
                self.airplane[serial] = args[4] == "enable"
                return ok()
            return ok("enabled\n" if self.airplane.get(serial) else "disabled\n")
        if args[:3] == ["shell", "dumpsys", "connectivity"]:
            gone = self.airplane.get(serial) and not self.stuck
            return ok(f"NetworkProviders...\nActive default network: {'none' if gone else '101'}\n")
        if args[:5] == ["shell", "settings", "get", "system", "font_scale"]:
            return ok("1.0\n")
        if args[:4] == ["shell", "cmd", "uimode", "night"]:
            return ok("Night mode: no\n")
        return ok("")

    def serials(self):
        return {c[2] for c in self.calls}

    def toggles(self):
        return [c[-1] for c in self.calls if c[3:7] == ["shell", "cmd", "connectivity", "airplane-mode"]
                and len(c) == 8]


@pytest.fixture(autouse=True)
def leg(monkeypatch, tmp_path):
    monkeypatch.setattr(android, "tool_path", lambda name: f"/sdk/{name}")
    monkeypatch.setenv(android.ENV_SERIAL, SERIAL)
    monkeypatch.setenv(android.ENV_PACKAGE, PKG)
    monkeypatch.setattr(android.time, "sleep", lambda s: None)
    monkeypatch.setattr(android, "NETWORK_SETTLE_S", 0)
    android._OFFLINE.clear()
    yield
    android._OFFLINE.clear()


def settings(fake, tmp_path, **args):
    return android.tool_call("android_settings", args, str(tmp_path), run=fake)


# ---------------------------------------------------------------- arguments


@pytest.mark.parametrize("args, words", [
    ({"network": "airplane"}, "network must be online or offline"),
    ({"network": "OFF"}, "network must be online or offline"),
    ({"reset": True, "network": "offline"}, "reset cannot be combined"),
    ({"airplane_mode": "on"}, "unknown argument(s): airplane_mode"),
    ({"network": "offline", "serial": "emulator-5554"}, "unknown argument(s): serial"),
])
def test_bad_network_arguments_touch_no_device(tmp_path, args, words):
    fake = FakeNet()
    out = settings(fake, tmp_path, **args)
    assert out["error"] == "bad_arguments" and words in out["message"]
    assert fake.calls == []


def test_the_tool_spec_offers_network_and_says_to_turn_it_back():
    desc, props = android.TOOL_SPECS["android_settings"]
    assert props["network"]["enum"] == ["online", "offline"]
    assert "network" in android.TOOL_ARGS["android_settings"]
    assert "back online right after the offline step" in desc


def test_the_runner_prompt_names_the_offline_setting(tmp_path):
    import json
    s = tmp_path / "settings.json"
    s.write_text(json.dumps({"permissions": {"allow": [], "deny": []}}))
    prof = {"repos": ["acme/app"], "surfaces": ["mobile"], "agent": "qa-runner", "cwd": str(tmp_path),
            "settings": str(s), "context": {"android_avd": OWN, "android_port": 5584, "android_package": PKG}}
    text = uat_run_cmd.build_prompt({"ticket_key": "SK-1", "run_id": 1, "evidence_dir": str(tmp_path)},
                                    "forms-android", prof)
    assert "network: offline" in text and "network: online right after that step" in text


# ---------------------------------------------------------------- targeting


def test_offline_then_online_on_the_legs_own_serial_only(tmp_path):
    fake = FakeNet()
    off = settings(fake, tmp_path, network="offline")
    assert "error" not in off
    assert off["current"]["network"] == "offline" and off["current"]["airplane_mode"] == "enabled"
    assert android._OFFLINE == {SERIAL}
    on = settings(fake, tmp_path, network="online")
    assert on["current"]["network"] == "online" and android._OFFLINE == set()
    assert fake.toggles() == ["enable", "disable"]
    assert fake.serials() == {SERIAL}
    assert all(c[:3] == ["/sdk/adb", "-s", SERIAL] for c in fake.calls)
    log = (tmp_path / android.NETWORK_LOG).read_text().splitlines()
    assert len(log) == 2 and "network=offline" in log[0] and "now offline" in log[0]
    assert "now online" in log[1]


def test_no_leg_serial_means_no_toggle(tmp_path, monkeypatch):
    monkeypatch.delenv(android.ENV_SERIAL)
    fake = FakeNet()
    assert settings(fake, tmp_path, network="offline")["error"] == "no_emulator"
    assert fake.calls == []


def test_a_network_that_never_drops_is_not_applied(tmp_path):
    fake = FakeNet(stuck=True)
    out = android.apply_settings(SERIAL, {"network": "offline"}, run=fake)
    assert out["error"] == "not_applied" and "network" in out["failed"]
    assert android._OFFLINE == {SERIAL}  # still restored at exit: airplane mode is on


def test_a_refused_toggle_is_an_error_and_still_restores(tmp_path):
    fake = FakeNet(refuse=True)
    out = android.apply_settings(SERIAL, {"network": "offline"}, run=fake)
    assert out["error"] == "not_applied" and "Security exception" in out["failed"]["network"]
    assert SERIAL in android._OFFLINE


# ---------------------------------------------------------------- restore


def test_reset_restores_online_and_says_so(tmp_path):
    fake = FakeNet(airplane=True)
    out = android.reset_settings(SERIAL, run=fake, log_dir=tmp_path, source="leg start")
    assert out["network_restored"] == {"was": "offline", "now": "online"}
    assert fake.airplane[SERIAL] is False
    assert "leg start: restored online (was offline, now online)" in (tmp_path / android.NETWORK_LOG).read_text()


def test_reset_when_already_online_logs_nothing(tmp_path):
    out = android.reset_settings(SERIAL, run=FakeNet(), log_dir=tmp_path)
    assert "network_restored" not in out and not (tmp_path / android.NETWORK_LOG).exists()


def test_restore_on_exit_turns_back_only_what_this_process_turned_off(tmp_path):
    fake = FakeNet()
    assert android.restore_on_exit(tmp_path, run=fake) == [] and fake.calls == []
    settings(fake, tmp_path, network="offline")
    assert android.restore_on_exit(tmp_path, run=fake) == [SERIAL]
    assert fake.airplane[SERIAL] is False and android._OFFLINE == set()
    assert "server exit: restored online" in (tmp_path / android.NETWORK_LOG).read_text()
    assert android.restore_on_exit(tmp_path, run=fake) == []  # idempotent


def test_restore_on_exit_never_raises(tmp_path):
    android._OFFLINE.add(SERIAL)

    def dead(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 15)

    assert android.restore_on_exit(tmp_path, run=dead) == []
    assert "restore online FAILED" in (tmp_path / android.NETWORK_LOG).read_text()


@pytest.fixture
def server_hooks(monkeypatch, tmp_path):
    """main()'s exit hooks, without installing real handlers in the test process."""
    fake = FakeNet()
    hooks = {"atexit": [], "signals": {}}
    monkeypatch.setattr(uat_server.atexit, "register", lambda fn: hooks["atexit"].append(fn))
    # A stand-in module: asyncio.run sets its own SIGINT handler on the real one.
    monkeypatch.setattr(uat_server, "signal", types.SimpleNamespace(
        SIGTERM=signal.SIGTERM, SIGHUP=signal.SIGHUP,
        signal=lambda sig, fn: hooks["signals"].__setitem__(sig, fn)))
    monkeypatch.setenv("UAT_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setattr(android, "RUN", fake)
    return fake, hooks


def test_server_exception_restores_online(server_hooks, monkeypatch, tmp_path):
    fake, hooks = server_hooks

    async def crashing():
        android.set_network(SERIAL, "offline")
        raise RuntimeError("runner went away")

    monkeypatch.setattr(uat_server, "_main", crashing)
    with pytest.raises(RuntimeError):
        uat_server.main()
    assert fake.airplane[SERIAL] is False and android._OFFLINE == set()
    assert hooks["atexit"] and set(hooks["signals"]) == {signal.SIGTERM, signal.SIGHUP}
    assert "server exit: restored online" in (tmp_path / android.NETWORK_LOG).read_text()


def test_server_normal_exit_restores_online(server_hooks, monkeypatch):
    fake, _ = server_hooks

    async def left_offline():
        android.set_network(SERIAL, "offline")

    monkeypatch.setattr(uat_server, "_main", left_offline)
    uat_server.main()
    assert fake.airplane[SERIAL] is False


def test_sigterm_restores_then_exits(server_hooks, monkeypatch):
    fake, _ = server_hooks
    android.set_network(SERIAL, "offline")
    exited = []
    monkeypatch.setattr(uat_server.os, "_exit", lambda code: exited.append((code, fake.airplane[SERIAL])))
    uat_server._on_signal(signal.SIGTERM, None)
    assert exited == [(128 + signal.SIGTERM, False)]  # restored before the exit


def test_a_server_without_an_emulator_installs_no_hooks(server_hooks, monkeypatch):
    _, hooks = server_hooks
    monkeypatch.delenv(android.ENV_SERIAL)

    async def nothing():
        return None

    monkeypatch.setattr(uat_server, "_main", nothing)
    uat_server.main()
    assert hooks == {"atexit": [], "signals": {}}


# ---------------------------------------------------------------- dispatcher


def _profile(**ctx):
    return {"context": {"android_avd": OWN, "android_port": 5584, "android_package": PKG, **ctx}}


def test_leg_end_restores_a_network_left_offline_and_reports_it(monkeypatch, tmp_path):
    fake = FakeNet(airplane=True)
    monkeypatch.setattr(android, "RUN", fake)
    stopped = []
    monkeypatch.setattr(android, "stop", lambda avd, port, run=None: stopped.append(avd))
    note = uat_run_cmd._stop_android(_profile(), str(tmp_path))
    assert note == "android network was offline at leg end; restored online"
    assert fake.airplane[SERIAL] is False and stopped == [OWN]
    assert "leg end: restored online" in (tmp_path / android.NETWORK_LOG).read_text()


def test_leg_end_restores_even_when_the_emulator_is_kept_running(monkeypatch, tmp_path):
    fake = FakeNet(airplane=True)
    monkeypatch.setattr(android, "RUN", fake)
    monkeypatch.setattr(android, "stop", lambda *a, **k: pytest.fail("stopped a kept emulator"))
    note = uat_run_cmd._stop_android(_profile(android_keep_running=True), str(tmp_path))
    assert "restored online" in note and fake.airplane[SERIAL] is False


def test_leg_end_leaves_another_avd_on_the_port_alone(monkeypatch, tmp_path):
    fake = FakeNet(airplane=True, avd="qa_sk3462_api36")
    monkeypatch.setattr(android, "RUN", fake)
    assert uat_run_cmd._stop_android(_profile(), str(tmp_path)) is None
    assert fake.toggles() == [] and fake.airplane[SERIAL] is True


def test_leg_start_restores_what_a_crashed_leg_left_offline(monkeypatch, tmp_path):
    from src.app import android_apk

    fake = FakeNet(airplane=True)
    monkeypatch.setattr(android, "RUN", fake)

    async def got(source, **kw):
        return android_apk.Apk(path=tmp_path / "a.apk", source="file", build="a.apk")

    monkeypatch.setattr(android_apk, "pull", got)
    monkeypatch.setattr(android, "boot", lambda avd, port, **k: {"serial": SERIAL, "booted_here": False})
    monkeypatch.setattr(android, "install", lambda *a, **k: {"version_name": "2.2.2", "version_code": "1"})
    monkeypatch.setattr(uat_run_cmd, "android_health", lambda *a: None)
    prof = {**_profile(apk_source={"kind": "file", "path": "a.apk"}), "repos": ["acme/app"]}
    problem, ready = uat_run_cmd._preflight_android({"evidence_dir": str(tmp_path), "builds": []}, prof)
    assert problem is None and ready
    assert fake.airplane[SERIAL] is False
    assert "leg start: restored online (was offline" in (tmp_path / android.NETWORK_LOG).read_text()
