"""The dispatcher's device preflight proves the runner can drive the simulator.

A booted simulator whose idb companion died with the previous dispatcher tick
fails every ui call the runner makes. The preflight makes the same call first,
recovers the stale companion once, and otherwise closes the leg with the reason
before a runner is paid to find out.
"""

from __future__ import annotations

import subprocess

import pytest

from src.cli.commands import uat_run_cmd

UDID = "SIM-1"
PROFILE = {"context": {"simulator_udid": UDID}}
STALE = ("Failed to connect to companion at address DomainSocketAddress("
         "path='/tmp/idb/SIM-1_companion.sock'): [Errno 2] No such file or directory")


class FakeShell:
    """Answers xcrun and idb; `probe` is the queue of ui describe-all outcomes."""

    def __init__(self, probe, *, which=("xcrun", "idb")):
        self.probe = list(probe)
        self.calls: list[list[str]] = []
        self.which = set(which)

    def run(self, cmd, **kwargs):
        self.calls.append(cmd)
        if cmd[0] == "idb" and cmd[1:3] == ["ui", "describe-all"]:
            outcome = self.probe.pop(0)
            if outcome == "timeout":
                raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))
            ok = outcome == "ok"
            return subprocess.CompletedProcess(cmd, 0 if ok else 1, "[]" if ok else "", "" if ok else outcome)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def idb_calls(self):
        return [c[1:] for c in self.calls if c[0] == "idb"]


@pytest.fixture
def shell(monkeypatch):
    def make(probe, **kw):
        fake = FakeShell(probe, **kw)
        monkeypatch.setattr(uat_run_cmd.subprocess, "run", fake.run)
        monkeypatch.setattr(uat_run_cmd.shutil, "which", lambda name: name if name in fake.which else None)
        return fake
    return make


def test_a_drivable_simulator_passes_with_one_probe(shell):
    fake = shell(["ok"])
    assert uat_run_cmd._preflight_device(PROFILE) is None
    assert fake.idb_calls() == [["ui", "describe-all", "--udid", UDID]]


def test_a_stale_companion_is_pruned_and_the_probe_retried(shell):
    fake = shell([STALE, "ok"])
    assert uat_run_cmd._preflight_device(PROFILE) is None
    assert fake.idb_calls() == [
        ["ui", "describe-all", "--udid", UDID],
        ["list-targets"],
        ["ui", "describe-all", "--udid", UDID],
    ]


def test_an_undrivable_simulator_blocks_the_leg_with_idbs_words(shell):
    shell([STALE, STALE])
    problem = uat_run_cmd._preflight_device(PROFILE)
    assert problem.startswith(f"simulator {UDID} is booted but idb cannot drive it")
    assert "No such file or directory" in problem


def test_a_hung_idb_is_a_problem_not_a_hang(shell):
    shell(["timeout"])
    assert "did not answer" in uat_run_cmd._preflight_device(PROFILE)


def test_missing_idb_is_named(shell):
    shell([], which=("xcrun",))
    assert "idb is not on PATH" in uat_run_cmd._preflight_device(PROFILE)


def test_a_profile_without_a_simulator_needs_no_device(shell):
    fake = shell([])
    assert uat_run_cmd._preflight_device({"context": {}}) is None
    assert fake.calls == []
