"""Runner legs that end without recording (n28).

156 cases between 2026-11-30 and 2026-12-10 were filled "runner finished
without recording a result". Every one came from a session whose init event
showed the run's own testplan-uat server "failed": the runner started with all
~55 of the machine's MCP servers and ours missed the 30 s connect timeout. The
runner then had no case list and ended cleanly (exit 0) with nothing recorded.

Covered here: the runner loads only the leg's servers (--strict-mcp-config)
with a longer connect timeout; the dispatcher reads the transcript and hands
finalize a specific reason; and an earlier round's transcript is kept.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.cli.commands import uat_run_cmd as m


def _init(**status) -> dict:
    servers = [{"name": "Neon", "status": "connected", "source": "user"}]
    servers += [{"name": n.replace("_", "-"), "status": s, "source": "dynamic"} for n, s in status.items()]
    return {"type": "system", "subtype": "init", "mcp_servers": servers}


def _result(text: str, *, is_error=False, subtype="success") -> dict:
    return {"type": "result", "subtype": subtype, "is_error": is_error, "result": text,
            "session_id": "s-1", "total_cost_usd": 0.57}


def _stream(tmp_path: Path, *events, raw: list[str] = ()) -> Path:
    p = tmp_path / "stream-leg.jsonl"
    p.write_text("\n".join([json.dumps(e) for e in events] + list(raw)) + "\n")
    return p


# ------------------------------------------------------------ explain_leg

def test_the_run_207_shape_names_the_server_that_failed(tmp_path):
    """Run 207 (SK-3420): init shows testplan-uat failed, the runner explains
    and exits 0. Every case it owed now carries both."""
    said = ("Run 207 for SK-3420 (agent-calculator leg) never started. The `testplan-uat` tool "
            "server timed out after 30 seconds while connecting, so I couldn't load the run.")
    out = m.explain_leg(_stream(tmp_path, _init(testplan_uat="failed", ios_simulator="failed"),
                                _result(said)), 0)
    assert out["detail"] == ("its testplan-uat tool server did not connect at session start "
                             "(status failed), so it could not load or record cases")
    assert out["missing_detail"].startswith("the runner ended without recording this case; its last message: Run 207")


def test_a_clean_run_has_no_problem(tmp_path):
    out = m.explain_leg(_stream(tmp_path, _init(testplan_uat="connected"), _result("all 6 recorded")), 0)
    assert out["detail"] is None
    assert "all 6 recorded" in out["missing_detail"]  # used only for cases still owed


@pytest.mark.parametrize("subtype,words", [
    ("error_max_turns", "it hit its turn limit"),
    ("error_max_budget_usd", "it hit its budget limit"),
    ("error_during_execution", "it errored during execution"),
    ("error_something_new", "it reported an error"),
])
def test_an_error_result_names_its_limit(tmp_path, subtype, words):
    out = m.explain_leg(_stream(tmp_path, _init(testplan_uat="connected"),
                                _result("stopped", is_error=True, subtype=subtype)), 1)
    assert out["detail"] == f"the runner ended with {subtype} ({words}): stopped"
    assert out["missing_detail"] is None


def test_a_crash_with_no_result_quotes_the_last_output(tmp_path):
    stream = _stream(tmp_path, _init(testplan_uat="connected"),
                     raw=["Error: ENOMEM: not enough memory", "    at spawn (node:internal)"])
    out = m.explain_leg(stream, 1)
    assert out["detail"] == "the runner produced no result event"
    assert out["missing_detail"] == ("no result for this case (exit 1); last output: "
                                     "Error: ENOMEM: not enough memory | at spawn (node:internal)")


def test_a_signal_is_named(tmp_path):
    out = m.explain_leg(_stream(tmp_path, _init(testplan_uat="connected")), -9)
    assert "the runner was stopped by SIGKILL" in out["detail"]


def test_an_empty_transcript_says_the_cause_is_unconfirmed(tmp_path):
    out = m.explain_leg(tmp_path / "missing.jsonl", 0)
    assert out["detail"] == "the runner produced no result event"
    assert out["missing_detail"] == ("no result for this case (exit 0); the transcript has no output "
                                     "to say why, so the cause is unconfirmed")


# ------------------------------------------------------------ the runner's servers

def _claude_json(tmp_path, monkeypatch, cfg: dict) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    (tmp_path / "cfg").mkdir(exist_ok=True)
    (tmp_path / "cfg" / ".claude.json").write_text(json.dumps(cfg))


def test_inherited_servers_follow_claude_codes_order(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".mcp.json").write_text(json.dumps({"mcpServers": {
        "playwright": {"command": "pnpm", "args": ["dlx", "@playwright/mcp"]},
        "ios-simulator": {"command": "project-sim"}}}))
    _claude_json(tmp_path, monkeypatch, {
        "mcpServers": {"playwright": {"command": "user-pw"}, "Neon": {"command": "neon"}},
        "projects": {str(repo): {"mcpServers": {"ios-simulator": {"command": "npx", "args": ["ios-simulator-mcp"]}}}}})
    monkeypatch.setattr(m, "_mcp_command", lambda: "/bin/true")
    prof = {"cwd": str(repo), "surfaces": ["mobile", "web_ui", "backend_http"]}
    servers = m._mcp_servers(prof, {})["mcpServers"]
    assert list(servers) == [m.MCP_NAME, "ios-simulator", "playwright"], "no Neon, no connectors"
    assert servers["ios-simulator"]["command"] == "npx", "local scope wins"
    assert servers["playwright"]["command"] == "pnpm", "the repo's .mcp.json beats user"


def test_a_repo_without_its_own_simulator_server_falls_back_to_the_bots(tmp_path, monkeypatch):
    coach = tmp_path / "coach"
    coach.mkdir()
    _claude_json(tmp_path, monkeypatch, {
        "mcpServers": {"Neon": {"command": "neon"}},
        "projects": {str(m.BOT_ROOT): {"mcpServers": {"ios-simulator": {"command": "npx", "args": ["ios-simulator-mcp"]}}}}})
    monkeypatch.setattr(m, "_mcp_command", lambda: "/bin/true")
    prof = {"cwd": str(coach), "surfaces": ["mobile"]}
    servers = m._mcp_servers(prof, {})["mcpServers"]
    assert list(servers) == [m.MCP_NAME, "ios-simulator"]
    assert servers["ios-simulator"]["args"] == ["ios-simulator-mcp"]


def test_a_backend_only_leg_gets_only_its_own_server(tmp_path, monkeypatch):
    _claude_json(tmp_path, monkeypatch, {"mcpServers": {"playwright": {"command": "user-pw"}}})
    monkeypatch.setattr(m, "_mcp_command", lambda: "/bin/true")
    prof = {"cwd": str(tmp_path), "surfaces": ["backend_http"]}
    assert list(m._mcp_servers(prof, {})["mcpServers"]) == [m.MCP_NAME]


def test_a_web_login_never_inherits_the_shared_browser(tmp_path, monkeypatch):
    monkeypatch.setenv("UAT_SESSIONS_DIR", str(tmp_path / "sessions"))
    _claude_json(tmp_path, monkeypatch, {"mcpServers": {"playwright": {"command": "user-pw"}}})
    monkeypatch.setattr(m, "_mcp_command", lambda: "/bin/true")
    prof = {"cwd": str(tmp_path), "surfaces": ["web_ui"], "logins": [{"label": "x", "surface": "web"}]}
    assert list(m._mcp_servers(prof, {})["mcpServers"]) == [m.MCP_NAME, m.UAT_BROWSER]


def _fake_runner(monkeypatch, seen: dict, events: list[dict], returncode=0):
    monkeypatch.setattr(m, "_mcp_command", lambda: "/bin/true")
    monkeypatch.setattr(m, "_post", lambda *a, **k: {})

    class Proc:
        pid = 1

        def __init__(self, cmd, stdout=None, **kw):
            seen["cmd"], seen["env"] = cmd, kw.get("env")
            stdout.write("\n".join(json.dumps(e) for e in events) + "\n")
            self.returncode = returncode

        def wait(self, timeout=None):
            return self.returncode

    monkeypatch.setattr(m.subprocess, "Popen", Proc)

    async def no_replay(env):
        return {"sent": 0, "refused": [], "still_spooled": 0}

    monkeypatch.setattr(m.uat_mcp, "replay", no_replay)


def test_run_leg_loads_only_its_servers_and_reports_why(tmp_path, monkeypatch):
    seen: dict = {}
    _claude_json(tmp_path, monkeypatch, {})
    monkeypatch.delenv("MCP_TIMEOUT", raising=False)
    _fake_runner(monkeypatch, seen, [_init(testplan_uat="failed"), _result("I couldn't load the run.")])
    settings = tmp_path / "s.json"
    settings.write_text("{}")
    prof = {"agent": "qa-runner", "cwd": str(tmp_path), "settings": str(settings), "surfaces": ["mobile"]}
    run = {"run_id": 207, "ticket_key": "SK-3420", "evidence_dir": str(tmp_path / "ev")}
    info = m.run_leg(run, "agent-calculator", prof, wall_clock_min=1, budget_usd=None)
    assert "--strict-mcp-config" in seen["cmd"]
    assert seen["env"]["MCP_TIMEOUT"] == m.MCP_TIMEOUT_MS
    assert info["exit_code"] == 0 and info["cost_usd"] == 0.57
    assert "testplan-uat tool server did not connect" in info["detail"]
    assert "I couldn't load the run." in info["missing_detail"]


def test_a_retry_round_keeps_the_first_rounds_transcript(tmp_path, monkeypatch):
    seen: dict = {}
    _claude_json(tmp_path, monkeypatch, {})
    settings = tmp_path / "s.json"
    settings.write_text("{}")
    prof = {"agent": "qa-runner", "cwd": str(tmp_path), "settings": str(settings)}
    run = {"run_id": 130, "ticket_key": "SK-3207", "evidence_dir": str(tmp_path / "ev")}
    _fake_runner(monkeypatch, seen, [_init(testplan_uat="failed"), _result("round 1")])
    m.run_leg(run, "ios-client", prof, wall_clock_min=1, budget_usd=None)
    _fake_runner(monkeypatch, seen, [_init(testplan_uat="connected"), _result("round 2")])
    m.run_leg(run, "ios-client", prof, wall_clock_min=1, budget_usd=None)
    ev = tmp_path / "ev"
    assert "round 1" in (ev / "stream-ios-client.1.jsonl").read_text()
    assert "round 2" in (ev / "stream-ios-client.jsonl").read_text()


def test_resume_reads_the_dead_runners_transcript(tmp_path, monkeypatch):
    ev = tmp_path / "ev"
    ev.mkdir()
    (ev / "stream-ios-client.jsonl").write_text(json.dumps(_init(testplan_uat="connected")) + "\nKilled: 9\n")
    posts = []
    monkeypatch.setattr(m, "_post", lambda path, payload, timeout=30: posts.append((path, payload)) or {})

    async def no_replay(env):
        return {"sent": 0, "refused": [], "still_spooled": 0}

    monkeypatch.setattr(m.uat_mcp, "replay", no_replay)
    m.run_pending_legs({"run_id": 9, "evidence_dir": str(ev), "legs": {"ios-client": {"status": "running"}}}, {})
    _, payload = posts[0]
    assert payload["detail"] == ("closed on resume after the runner exited; "
                                 "the runner produced no result event")
    assert payload["missing_detail"] == "no result for this case (exit code unknown); last output: Killed: 9"
