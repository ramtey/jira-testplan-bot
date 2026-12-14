"""ops/launchd/runner-tools-check.sh: the UAT runner's tools on the dispatcher's
launchd PATH, alerted once per change through the health agent's notifier.

Runs the real script against stub tools. The tool names are made up, so
nothing on this machine's PATH can satisfy them by accident.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / "ops/launchd/runner-tools-check.sh"
PLISTBUDDY = Path("/usr/libexec/PlistBuddy")

PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>x</string>
  {env}
</dict></plist>
"""


def _stub(directory: Path, name: str) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    tool = directory / name
    tool.write_text("#!/bin/sh\nexit 0\n")
    tool.chmod(0o755)


class Box:
    def __init__(self, tmp: Path, tools: str):
        self.tmp, self.tools = tmp, tools
        self.home = tmp / "home"
        self.state = tmp / "state"
        self.repo = tmp / "repo"
        self.alerts = tmp / "alerts.log"
        self.plist = tmp / "dispatch.plist"
        self.plist.write_text(PLIST.format(env=""))
        self.home.mkdir()

    def run(self, *args: str) -> subprocess.CompletedProcess:
        env = {
            # The test's own PATH must not leak in: the script resets it.
            "PATH": os.environ["PATH"],
            "HOME": str(self.home),
            "TPB_STATE_DIR": str(self.state),
            "TPB_DISPATCH_PLIST": str(self.plist),
            "TPB_RUNNER_TOOLS": self.tools,
            "TPB_REPO": str(self.repo),
            "TPB_NOTIFY_LOG": str(self.alerts),
        }
        return subprocess.run(["sh", str(CHECK), *args], env=env, capture_output=True, text=True, timeout=30)

    def alerts_sent(self) -> list[str]:
        return self.alerts.read_text().splitlines() if self.alerts.exists() else []


def test_a_missing_tool_alerts_once_names_it_and_recovery_alerts_once(tmp_path):
    box = Box(tmp_path, "tpbfake-claude tpbfake-pnpm")
    # runner-path.sh puts ~/.local/bin on the PATH, as for the real legs.
    _stub(box.home / ".local/bin", "tpbfake-claude")

    first = box.run()
    assert first.returncode == 1
    assert "RUNNER TOOLS MISSING on the launchd PATH: tpbfake-pnpm" in first.stdout
    assert box.alerts_sent() == [
        "UAT runner tools missing | Not on the launchd PATH: tpbfake-pnpm. Every leg needing them fails."]

    # Still missing on the next ticks: no repeat alert, no repeat log line.
    for _ in range(2):
        again = box.run()
        assert again.returncode == 1 and again.stdout == ""
    assert len(box.alerts_sent()) == 1

    _stub(box.home / ".local/bin", "tpbfake-pnpm")
    back = box.run()
    assert back.returncode == 0
    assert "RUNNER TOOLS OK again (was missing: tpbfake-pnpm)" in back.stdout
    assert box.alerts_sent()[-1] == "UAT runner tools are back | Was missing: tpbfake-pnpm"
    assert box.run().stdout == "" and len(box.alerts_sent()) == 2


def test_a_change_in_what_is_missing_alerts_again(tmp_path):
    box = Box(tmp_path, "tpbfake-a tpbfake-b")
    _stub(box.home / ".local/bin", "tpbfake-a")
    box.run()
    (box.home / ".local/bin/tpbfake-a").unlink()
    box.run()
    assert [a.split("PATH: ")[1] for a in box.alerts_sent()] == [
        "tpbfake-b. Every leg needing them fails.", "tpbfake-a tpbfake-b. Every leg needing them fails."]


def test_this_shells_path_does_not_count(tmp_path, monkeypatch):
    """A tool only the caller's PATH has is still missing for a launchd leg."""
    box = Box(tmp_path, "tpbfake-only-mine")
    mine = tmp_path / "mine"
    _stub(mine, "tpbfake-only-mine")
    monkeypatch.setenv("PATH", f"{mine}:{os.environ['PATH']}")
    out = box.run()
    assert out.returncode == 1 and "tpbfake-only-mine" in out.stdout


def test_testplan_uat_mcp_falls_back_to_the_repo_venv_like_the_runner(tmp_path):
    box = Box(tmp_path, "testplan-uat-mcp")
    if shutil.which("testplan-uat-mcp", path="/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin"):
        pytest.skip("testplan-uat-mcp is installed system-wide here")
    assert box.run().returncode == 1
    _stub(box.repo / ".venv/bin", "testplan-uat-mcp")
    out = box.run("--print")
    assert out.returncode == 0
    assert f"testplan-uat-mcp  {box.repo}/.venv/bin/testplan-uat-mcp" in out.stdout


@pytest.mark.skipif(not PLISTBUDDY.exists(), reason="reads the plist with macOS PlistBuddy")
def test_a_path_set_in_the_dispatch_plist_is_the_base(tmp_path):
    box = Box(tmp_path, "tpbfake-in-plist")
    base = tmp_path / "plist-bin"
    _stub(base, "tpbfake-in-plist")
    box.plist.write_text(PLIST.format(
        env=f"<key>EnvironmentVariables</key><dict><key>PATH</key><string>{base}</string></dict>"))
    out = box.run("--print")
    assert out.returncode == 0, out.stdout
    assert f"tpbfake-in-plist  {base}/tpbfake-in-plist" in out.stdout
    assert out.stdout.strip().splitlines()[-1] == f"PATH {box.home}/.local/bin:/opt/homebrew/bin:/usr/local/bin:{base}"


def test_the_dispatch_template_keeps_brew_from_cleaning_up():
    text = (ROOT / "ops/launchd/com.jira-testplan-bot.uat-dispatch.plist.template").read_text()
    for key in ("HOMEBREW_NO_INSTALL_CLEANUP", "HOMEBREW_NO_AUTOREMOVE"):
        assert f"<key>{key}</key>\n    <string>1</string>" in text


def test_the_dispatcher_and_the_check_share_one_path():
    assert '. "$(dirname "$0")/runner-path.sh"' in (ROOT / "ops/launchd/uat-dispatch.sh").read_text()
    assert '. "$HERE/runner-path.sh"' in CHECK.read_text()
    assert "runner-tools-check.sh" in (ROOT / "ops/launchd/healthcheck.sh").read_text()
