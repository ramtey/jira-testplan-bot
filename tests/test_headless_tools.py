"""headless_tools: twin allowlists, the command guard, the tool-trace verifier,
and the command each headless runner builds (never a real ``claude -p``)."""

from __future__ import annotations

import json

import pytest

from src.app.services import headless_tools as ht
from src.app.services import swarm_autosend
from src.app.services.headless_tools import ATLASSIAN, SLACK

CA, PL = SLACK.servers


# ---------------------------------------------------------------------------
# headless_allowlist
# ---------------------------------------------------------------------------


def test_slack_read_allows_the_tool_on_both_twins_and_denies_every_write_on_both():
    allowed, denied = ht.headless_allowlist("slack", ["slack_read_channel"], intended=ht.read_only("slack"))
    assert allowed == (CA + "slack_read_channel", PL + "slack_read_channel")
    for server in SLACK.servers:
        for w in SLACK.writes:
            assert server + w in denied
    assert set(ht.GENERAL_DENIED) <= set(denied)
    assert not set(allowed) & set(denied)


def test_slack_send_allows_only_the_send_twins_and_denies_every_other_write():
    allowed, denied = ht.headless_allowlist("slack", ["slack_send_message"], intended={"slack_send_message"})
    assert allowed == (CA + "slack_send_message", PL + "slack_send_message")
    assert CA + "slack_send_message_draft" in denied and PL + "slack_add_reaction" in denied
    assert not any(t.endswith("__slack_send_message") for t in denied)


def test_full_names_on_either_twin_expand_to_both():
    assert ht.twin_tools(SLACK, PL + "slack_read_thread") == (CA + "slack_read_thread", PL + "slack_read_thread")


@pytest.mark.parametrize("tool", ["slack_send_message", "slack_add_reaction", "slack_search_public",
                                  CA + "slack_create_canvas"])
def test_a_read_allowlist_refuses_writes_and_non_reads(tool):
    with pytest.raises(ValueError):
        ht.headless_allowlist(SLACK, [tool], intended=ht.read_only(SLACK))


def test_a_tool_outside_the_intended_set_is_refused():
    with pytest.raises(ValueError, match="not an intended Slack tool"):
        ht.headless_allowlist(SLACK, ["slack_send_message", "slack_add_reaction"], intended={"slack_send_message"})


def test_a_tool_on_a_third_server_is_refused():
    with pytest.raises(ValueError, match="not a Slack tool"):
        ht.twin_tools(SLACK, "mcp__some_other_slack__slack_read_channel")


def test_refusal_message_override():
    with pytest.raises(ValueError, match="^x is no good$"):
        ht.twin_tools(SLACK, "x", intended=set(), refusal="{tool} is no good")


def test_atlassian_twins_only_share_some_names():
    allowed, denied = ht.headless_allowlist("atlassian", ["getJiraIssue"], intended=ATLASSIAN.is_read)
    assert allowed == ("mcp__claude_ai_Atlassian_MCP__getJiraIssue", "mcp__plugin_engineering_atlassian__getJiraIssue")
    # every write of either twin is denied on both
    for server in ATLASSIAN.servers:
        for w in ("addOrEditJiraIssueComment", "addCommentToJiraIssue", "transitionJiraIssue", "executeWrite"):
            assert server + w in denied
    with pytest.raises(ValueError, match="not on every Atlassian twin"):
        ht.twin_tools(ATLASSIAN, "fetch")  # plugin-only
    with pytest.raises(ValueError):
        ht.headless_allowlist(ATLASSIAN, ["editJiraIssue"], intended=ATLASSIAN.is_read)


def test_unknown_service_is_refused():
    with pytest.raises(ValueError, match="no twin service"):
        ht.service("linear")


# ---------------------------------------------------------------------------
# check_tool_flags (the guard on a command before it starts)
# ---------------------------------------------------------------------------


def _cmd(allowed, denied):
    cmd = ["claude", "-p", "x", "--allowedTools", ",".join(allowed), "--output-format", "stream-json"]
    return cmd + (["--disallowedTools", ",".join(denied)] if denied else [])


def test_guard_passes_the_exact_allowlist():
    allowed, denied = ht.headless_allowlist(SLACK, ["slack_send_message"], intended={"slack_send_message"})
    ht.check_tool_flags(_cmd(allowed, denied), allowed, denied)


def test_guard_refuses_an_extra_allowed_tool():
    allowed, denied = ht.headless_allowlist(SLACK, ["slack_send_message"], intended={"slack_send_message"})
    with pytest.raises(ValueError, match="may allow only"):
        ht.check_tool_flags(_cmd(allowed + ("Bash",), denied), allowed, denied)


def test_guard_refuses_a_missing_twin():
    allowed, denied = ht.headless_allowlist(SLACK, ["slack_send_message"], intended={"slack_send_message"})
    with pytest.raises(ValueError, match="may allow only"):
        ht.check_tool_flags(_cmd(allowed[:1], denied), allowed, denied)


def test_guard_refuses_a_missing_deny():
    allowed, denied = ht.headless_allowlist(SLACK, ["slack_send_message"], intended={"slack_send_message"})
    with pytest.raises(ValueError, match="must deny"):
        ht.check_tool_flags(_cmd(allowed, denied[1:]), allowed, denied)


def test_guard_refuses_denying_its_own_tool():
    allowed, denied = ht.headless_allowlist(SLACK, ["slack_send_message"], intended={"slack_send_message"})
    with pytest.raises(ValueError, match="denies its own"):
        ht.check_tool_flags(_cmd(allowed, denied + allowed[:1]), allowed, denied)


def test_flags_read_space_separated_values_too():
    cmd = ["claude", "--allowedTools", "a", "b,c", "--disallowedTools", "d", "--model", "m"]
    assert ht.tool_flags(cmd) == (["a", "b", "c"], ["d"])


def test_missing_twins():
    assert ht.missing_twins([CA + "slack_read_channel"]) == [PL + "slack_read_channel"]
    assert ht.missing_twins([CA + "slack_read_channel", PL + "slack_read_channel"]) == []
    assert ht.missing_twins([CA + "slack_read_channel", "mcp__plugin_engineering_slack"]) == []
    assert ht.missing_twins(["mcp__testplan-uat", "mcp__playwright", "Bash(bash /x.sh:*)"]) == []
    # a tool only one Atlassian twin has has no twin to miss
    assert ht.missing_twins(["mcp__plugin_engineering_atlassian__fetch"]) == []


# ---------------------------------------------------------------------------
# verify_trace
# ---------------------------------------------------------------------------

READ = (CA + "slack_read_channel", PL + "slack_read_channel")


def _stream(calls: list[tuple[str, str | None, str]], denials=()) -> dict:
    """A parsed answer for calls ``(name, "ok"|"error"|None, text)``; None = no result."""
    events: list[dict] = [{"type": "system", "subtype": "init"}]
    for i, (name, status, text) in enumerate(calls):
        events.append({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": f"t{i}", "name": name, "input": {}}]}})
        if status:
            events.append({"type": "user", "message": {"content": [
                {"type": "tool_result", "tool_use_id": f"t{i}", "is_error": status == "error",
                 "content": [{"type": "text", "text": text}]}]}})
    return {**ht.trace_fields(ht.tool_trace(events)),
            "_permission_denials": [{"tool_name": d, "tool_use_id": "t0"} for d in denials]}


def test_verify_ok_on_either_twin():
    for tool in READ:
        assert ht.verify_trace(_stream([(tool, "ok", "{}")]), READ) == {"status": "ok", "ran": True, "detail": ""}


def test_verify_denied():
    v = ht.verify_trace(_stream([(PL + "slack_read_channel", "error", "haven't granted it")],
                                denials=[PL + "slack_read_channel"]), (CA + "slack_read_channel",))
    assert v["status"] == "denied" and v["ran"] is False and v["detail"] == f"denied: {PL}slack_read_channel"


def test_verify_error_after_the_call_ran():
    v = ht.verify_trace(_stream([(CA + "slack_read_channel", "error", "channel_not_found")]), READ)
    assert v["status"] == "error" and v["ran"] is False and v["detail"].startswith("tools called: ")


def test_verify_missing_when_never_called_or_not_loaded():
    assert ht.verify_trace(_stream([("ToolSearch", "ok", "")]), READ)["status"] == "missing"
    v = ht.verify_trace(_stream([(CA + "slack_read_channel", "error", "No such tool available")]), READ)
    assert v["status"] == "missing"
    answered_without_tools = {**ht.trace_fields([]), "_permission_denials": []}
    assert ht.verify_trace(answered_without_tools, READ) == {"status": "missing", "ran": False,
                                                            "detail": "tools called: none"}
    assert ht.verify_trace(_stream([]), READ)["status"] == "no_trace"  # no assistant event at all


def test_verify_pending_call_is_not_ok():
    assert ht.verify_trace(_stream([(CA + "slack_read_channel", None, "")]), READ)["ran"] is False


def test_verify_without_a_trace():
    assert ht.verify_trace({"ok": True}, READ) == {"status": "no_trace", "ran": None, "detail": "no tool trace"}


def test_tool_trace_none_without_assistant_events():
    assert ht.tool_trace([{"type": "result"}]) is None
    assert ht.trace_fields(None) == {}


# ---------------------------------------------------------------------------
# Per-runner command construction
# ---------------------------------------------------------------------------


def _flags(cmd):
    return ht.tool_flags(cmd)


def test_swarm_dm_read_command(monkeypatch):
    seen = []

    def runner(cmd, *, cwd, timeout):
        seen.append(cmd)
        return {"ok": True, "messages": []}
    swarm_autosend.read_dm("D1", cwd="/tmp", runner=runner)
    allowed, denied = _flags(seen[0])
    exp_allowed, exp_denied = ht.headless_allowlist(SLACK, ["slack_read_channel"], intended=SLACK.is_read)
    assert allowed == list(exp_allowed) and denied == list(exp_denied)
    assert ht.missing_twins(allowed) == []
    assert seen[0][seen[0].index("--permission-mode") + 1] == "dontAsk"


def test_swarm_thread_reads_commands():
    from src.app.services import swarm_fix_followup, swarm_followup

    seen = []

    def runner(cmd, *, cwd, timeout):
        seen.append(cmd)
        return {"ok": True, "messages": []}
    swarm_followup.read_thread("C1", "1.000001", cwd="/tmp", runner=runner)
    swarm_fix_followup.read_thread("C1", "1.000001", cwd="/tmp", runner=runner)
    for cmd in seen:
        allowed, denied = _flags(cmd)
        assert ht.missing_twins(allowed) == []
        assert all(SLACK.is_read(t.rpartition("__")[2]) for t in allowed)
        assert set(ht.denied_tools(SLACK)) <= set(denied)


def test_swarm_send_command_passes_the_shared_guard():
    cmd = swarm_autosend.send_cmd("post it")
    allowed, denied = ht.headless_allowlist(SLACK, ["slack_send_message"], intended={"slack_send_message"})
    ht.check_tool_flags(cmd, allowed, denied, what="send")
    assert _flags(cmd)[0] == list(allowed)


def test_swarm_names_come_from_the_shared_helper():
    assert swarm_autosend.SLACK_SERVERS == SLACK.servers
    assert swarm_autosend.WRITE_TOOLS == ht.denied_tools(SLACK)
    assert swarm_autosend.SEND_DENIED == ht.denied_tools(SLACK, swarm_autosend.SEND_TOOLS)
    assert swarm_autosend._NOT_RUN_TEXT is ht.NOT_RUN_TEXT


@pytest.mark.parametrize("profile", [
    {"agent": "qa-runner", "surfaces": ["mobile"], "context": {"simulator_udid": "SIM"}},
    {"agent": "qa-runner", "surfaces": ["web_ui"]},
    {"agent": "qa-runner", "surfaces": ["api"]},
])
def test_uat_leg_flags_carry_no_connector_without_its_twin(profile, monkeypatch):
    """UAT legs run --strict-mcp-config (only their own servers load, no
    claude.ai connectors or plugin twins), and their allowlist names no
    twinned service: nothing to race."""
    from src.cli.commands import uat_run_cmd

    monkeypatch.setattr(uat_run_cmd, "backend_logs", lambda p: (None, None, "off"))
    allowed, denied = _flags(["claude", *uat_run_cmd.tool_flags(profile)])
    assert ht.missing_twins(allowed) == []
    for s in ht.SERVICES.values():
        assert not any(t.startswith(s.servers) for t in allowed)


def test_uat_runner_settings_template_names_no_twinned_tool():
    from pathlib import Path

    tpl = json.loads((Path(__file__).resolve().parent.parent / "ops/uat/runner-settings.template.json").read_text())
    perms = tpl.get("permissions") or {}
    tools = [t for k in ("allow", "deny") for t in perms.get(k) or []]
    assert ht.missing_twins(perms.get("allow") or []) == []
    for s in ht.SERVICES.values():
        assert not any(t.startswith(s.servers) for t in tools)
