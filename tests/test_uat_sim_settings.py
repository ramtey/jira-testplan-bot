"""sim_settings (n32): accessibility cases change the leg's own simulator.

The p3 re-measure (2026-12-14) found 17 permission_denied Not Run cases, most
of them Pilot accessibility cases (SK-3268 run 235: `xcrun simctl ui <udid>
content_size …` denied six times; SK-3285, SK-3277). The testplan-uat server
now does it: values validated, the UDID from the leg's env only, read back,
and the defaults restored around every mobile leg.
"""

from __future__ import annotations

import asyncio
import json
import subprocess

import pytest

from src.cli.commands import uat_run_cmd as m
from src.uat_mcp import server
from src.uat_mcp import sim_settings as s

UDID = "11111111-2222-3333-4444-555555555555"


class FakeSim:
    """Answers `xcrun simctl ui <udid> <option> [value]` like a simulator."""

    def __init__(self, fail: set[str] = frozenset(), sticky: set[str] = frozenset()):
        self.state = dict(s.DEFAULTS)
        self.calls: list[list[str]] = []
        self.fail, self.sticky = fail, sticky

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        assert cmd[:3] == ["xcrun", "simctl", "ui"] and kw.get("timeout")
        option, rest = cmd[4], cmd[5:]
        if not rest:
            return subprocess.CompletedProcess(cmd, 0, self.state[option] + "\n", "")
        if option in self.fail:
            return subprocess.CompletedProcess(cmd, 2, "", "Invalid device state")
        value = rest[0]
        if option == "content_size" and value in ("increment", "decrement"):
            i = s.CONTENT_SIZES.index(self.state[option]) + (1 if value == "increment" else -1)
            value = s.CONTENT_SIZES[i]
        if option not in self.sticky:
            self.state[option] = value
        return subprocess.CompletedProcess(cmd, 0, "", "")


@pytest.fixture
def leg_sim(monkeypatch):
    monkeypatch.setenv(s.ENV_UDID, UDID)
    return FakeSim()


# --- validation ---------------------------------------------------------------

@pytest.mark.parametrize("args", [
    {"content_size": "huge"},
    {"content_size": "accessibility-xxxl"},
    {"increase_contrast": "on"},
    {"appearance": "auto"},
    {"appearance": "dark; rm -rf ~"},
    {},
    {"reset": True, "appearance": "dark"},
    {"udid": "CCD216E6-F5CE-4DFF-89FF-A8988F4CAF8A", "appearance": "dark"},
])
def test_bad_values_are_refused_and_nothing_runs(leg_sim, args):
    out = s.tool_call(args, run=leg_sim)
    assert out["error"] == "bad_arguments" and "Nothing was changed" in out["message"]
    assert leg_sim.calls == []


def test_every_simctl_value_is_accepted():
    for size in s.CONTENT_SIZES + ("increment", "decrement"):
        assert s.validate({"content_size": size}) == ({"content_size": size}, None)
    assert s.validate({"increase_contrast": "enabled", "appearance": "dark"})[1] is None
    assert s.validate({"reset": True}) == (s.DEFAULTS, None)


# --- the UDID is the leg's -----------------------------------------------------

def test_udid_comes_from_env_never_from_arguments(leg_sim):
    s.tool_call({"appearance": "dark"}, run=leg_sim)
    assert {c[3] for c in leg_sim.calls} == {UDID}
    leg_sim.calls.clear()
    assert s.tool_call({"appearance": "dark", "udid": "OTHER"}, run=leg_sim)["error"] == "bad_arguments"
    assert leg_sim.calls == []


def test_no_leg_simulator_means_no_change(monkeypatch):
    monkeypatch.delenv(s.ENV_UDID, raising=False)
    sim = FakeSim()
    out = s.tool_call({"appearance": "dark"}, run=sim)
    assert out["error"] == "no_simulator" and sim.calls == []


# --- command shape and read-back ---------------------------------------------

def test_sets_then_reads_every_setting_back(leg_sim):
    out = s.tool_call({"content_size": "accessibility-large", "increase_contrast": "enabled",
                       "appearance": "dark"}, run=leg_sim)
    assert leg_sim.calls[:3] == [
        ["xcrun", "simctl", "ui", UDID, "content_size", "accessibility-large"],
        ["xcrun", "simctl", "ui", UDID, "increase_contrast", "enabled"],
        ["xcrun", "simctl", "ui", UDID, "appearance", "dark"],
    ]
    assert leg_sim.calls[3:] == [["xcrun", "simctl", "ui", UDID, o] for o in s.VALUES]
    assert out["current"] == {"content_size": "accessibility-large", "increase_contrast": "enabled",
                              "appearance": "dark"}
    assert "error" not in out


def test_increment_answers_with_the_size_it_reached(leg_sim):
    out = s.tool_call({"content_size": "increment"}, run=leg_sim)
    assert out["current"]["content_size"] == "extra-large" and "error" not in out


def test_a_setting_that_does_not_read_back_is_an_error(monkeypatch):
    monkeypatch.setenv(s.ENV_UDID, UDID)
    sim = FakeSim(sticky={"appearance"})
    out = s.tool_call({"appearance": "dark"}, run=sim)
    assert out["error"] == "not_applied" and out["failed"] == {"appearance": "reads back 'light'"}


def test_a_simctl_failure_is_reported(monkeypatch):
    monkeypatch.setenv(s.ENV_UDID, UDID)
    out = s.tool_call({"increase_contrast": "enabled"}, run=FakeSim(fail={"increase_contrast"}))
    assert out["error"] == "not_applied" and "Invalid device state" in out["failed"]["increase_contrast"]


def test_reset_restores_the_defaults(leg_sim):
    s.tool_call({"content_size": "accessibility-extra-extra-extra-large", "appearance": "dark"}, run=leg_sim)
    out = s.tool_call({"reset": True}, run=leg_sim)
    assert out["current"] == {"content_size": "large", "increase_contrast": "disabled", "appearance": "light"}


# --- the MCP server ------------------------------------------------------------

def _tools():
    return {t.name for t in asyncio.run(server.list_tools())}


def test_server_lists_sim_settings_on_a_mobile_leg_only(monkeypatch):
    monkeypatch.delenv(s.ENV_UDID, raising=False)
    assert "sim_settings" not in _tools()
    monkeypatch.setenv(s.ENV_UDID, UDID)
    assert "sim_settings" in _tools()


def test_server_routes_the_call(monkeypatch, tmp_path, leg_sim):
    monkeypatch.setenv("UAT_RUN_ID", "1")
    monkeypatch.setenv("UAT_LEG", "mobile")
    monkeypatch.setenv("UAT_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setattr(s, "RUN", leg_sim)
    out = json.loads(asyncio.run(server.call_tool("sim_settings", {"appearance": "dark"}))[0].text)
    assert out["current"]["appearance"] == "dark" and leg_sim.calls[0][3] == UDID


# --- the dispatcher ------------------------------------------------------------

def _profile(tmp_path, udid=None, logins=()):
    ctx = {"scripts_dir": "/scripts"} | ({"simulator_udid": udid} if udid else {})
    return {"agent": "qa-runner", "cwd": str(tmp_path), "settings": str(tmp_path / "settings.json"),
            "context": ctx, "logins": list(logins)}


def test_allowlist_has_sim_settings_on_mobile_legs_only(tmp_path):
    mobile = m.tool_flags(_profile(tmp_path, UDID))
    assert mobile == ["--allowedTools", f"mcp__{m.MCP_NAME}"]
    web = m.tool_flags(_profile(tmp_path))
    assert web[web.index("--disallowedTools") + 1:] == [f"mcp__{m.MCP_NAME}__sim_settings"]


def test_prompt_points_mobile_legs_at_the_tool(tmp_path):
    run = {"ticket_key": "SK-1", "run_id": 1, "evidence_dir": "/ev"}
    assert "sim_settings" in m.build_prompt(run, "mobile", _profile(tmp_path, UDID))
    assert "sim_settings" not in m.build_prompt(run, "web", _profile(tmp_path))


def _run_leg(tmp_path, monkeypatch, profile):
    monkeypatch.setattr(m, "_mcp_command", lambda: "/bin/true")
    monkeypatch.setattr(m, "_post", lambda *a, **k: {})
    monkeypatch.setattr(m.shutil, "which", lambda name: f"/usr/bin/{name}")
    seen = {}
    sim = FakeSim()
    monkeypatch.setattr(s, "RUN", sim)

    class Proc:
        pid, returncode = 1, 0

        def __init__(self, cmd, **kw):
            seen["cmd"] = cmd
            seen["calls_at_start"] = len(sim.calls)
            # The runner leaves the simulator at the largest size, dark.
            sim.state.update(content_size="accessibility-extra-extra-extra-large", appearance="dark")

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(m.subprocess, "Popen", Proc)

    async def no_replay(env):
        return {"sent": 0, "refused": [], "still_spooled": 0}

    monkeypatch.setattr(m.uat_mcp, "replay", no_replay)
    run = {"run_id": 1, "ticket_key": "SK-1", "evidence_dir": str(tmp_path / "ev")}
    m.run_leg(run, "mobile", profile, wall_clock_min=1, budget_usd=None)
    return seen, sim


def test_a_mobile_leg_is_reset_before_and_after(tmp_path, monkeypatch):
    seen, sim = _run_leg(tmp_path, monkeypatch, _profile(tmp_path, UDID))
    assert sim.state == s.DEFAULTS
    sets = [c for c in sim.calls if len(c) == 6]
    assert len(sets) == 6 and seen["calls_at_start"] == 6  # 3 sets + 3 reads before, again after
    cfg = json.loads((tmp_path / "ev" / "mcp-mobile.json").read_text())
    assert cfg["mcpServers"][m.MCP_NAME]["env"][s.ENV_UDID] == UDID


def test_a_web_leg_never_touches_a_simulator(tmp_path, monkeypatch):
    seen, sim = _run_leg(tmp_path, monkeypatch, _profile(tmp_path))
    cfg = json.loads((tmp_path / "ev" / "mcp-mobile.json").read_text())
    assert s.ENV_UDID not in cfg["mcpServers"][m.MCP_NAME]["env"]
    assert sim.calls == []
    assert f"mcp__{m.MCP_NAME}__sim_settings" in seen["cmd"]
