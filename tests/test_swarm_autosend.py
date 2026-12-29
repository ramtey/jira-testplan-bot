"""n16 step 1: the Swarm auto-send gates, the exact messages, and a send that
stays off until SWARM_AUTOSEND_ENABLED. Slack is never reached: the headless
runner is a fake everywhere."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from mongomock_motor import AsyncMongoMockClient

from src.app.config import settings
from src.app.db.base import utcnow
from src.app.services import qa_router, swarm_autosend, swarm_handoff
from tests.swarm_send_fakes import CLAUDE_AI, PLUGIN, SendRunner, parse_send_cmd, send_result, send_stream

KEY = "SK-9001"
CH = "D0TEST"


def _case(i: int, pad: int = 0) -> dict:
    return {"id": f"happy_path:{i}", "title": f"Case {i}", "preconditions": [], "steps": [f"Step {'x' * pad}"],
            "expected": "It works", "account": "Forms integ"}


def _handoff(n: int = 3, *, state: str = "pending_approval", gate: str = "confirmed", pad: int = 0) -> dict:
    js = {"ticket": KEY, "plan_id": 5, "builds": [{"repo": "acme/web"}], "gate": "Build already confirmed",
          "shared_preconditions": [{"id": "S1", "text": "Signed in"}], "cases": [_case(i, pad) for i in range(n)],
          "out_of_scope": [], "return": {"where": "files in this DM thread"}}
    dm = (f"*Swarm handoff: {KEY}*\n• *In scope:* {n} web cases. The full case list is in the attached "
          f"{KEY}-swarm.json. Please follow the steps.")
    return {"state": state, "state_at": utcnow(), "json": js, "dm_text": dm, "file_name": f"{KEY}-swarm.json",
            "gate": {"status": gate}, "blocked_reasons": []}


@pytest.fixture
def db():
    return AsyncMongoMockClient()["autosend_test"]


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(settings, "swarm_slack_channel", CH)
    monkeypatch.setattr(settings, "swarm_max_cases", 10)
    monkeypatch.setattr(settings, "swarm_autosend_enabled", False)

    async def live(db, key):
        return 5
    monkeypatch.setattr(swarm_handoff, "_live_plan_id", live)


async def _route(db, handoff: dict, key: str = KEY, **extra) -> None:
    await db[qa_router.COLLECTION].insert_one({
        "ticket_key": key, "plan_id": 5, "created_at": utcnow(), "route": "swarm",
        "cases": {"swarm": [c["id"] for c in handoff["json"]["cases"]]},
        "placement": {c["id"]: {"repos": ["acme/web"]} for c in handoff["json"]["cases"]},
        "handoff": handoff, **extra})


CLEAR = {"ok": True, "self_user_id": "URAM", "messages": [
    {"ts": "3", "user_id": "URAM", "reactions": ["white_check_mark"], "has_hourglass_text": False},
    {"ts": "2", "user_id": "USWARM", "reactions": [], "has_hourglass_text": False}]}


async def _nosleep(s):
    return None


async def _builds_ok(key):
    return {"targets": [{"repo": "acme/web"}]}


@pytest.fixture
def fresh_confirmed(monkeypatch):
    from src.app import deploy_check

    monkeypatch.setattr(deploy_check, "evaluate", lambda ticket, step: {"status": "ok", "families": ["integ"]})
    monkeypatch.setattr(swarm_handoff, "build_gate", lambda check, ticket, repos: {
        "status": "confirmed", "dm": "we confirmed integ web contains abc1234", "text": "confirmed"})


def _gates(prep):
    return {g["gate"]: g["ok"] for g in prep["gates"]}


# --- messages ---------------------------------------------------------------


def test_every_message_is_prefixed_fits_slack_and_the_parts_rebuild_the_json():
    h = _handoff(10, pad=900)
    msgs, problem = swarm_autosend.messages_for(h)
    assert problem is None
    assert all(m["text"].startswith("[agent] ") for m in msgs)
    assert all(len(m["text"]) <= swarm_autosend.SLACK_TEXT_LIMIT for m in msgs)
    assert [m["where"] for m in msgs] == ["top"] + ["thread"] * (len(msgs) - 1)
    assert "attached" not in msgs[0]["text"] and f"{len(msgs) - 1} parts" in msgs[0]["text"]
    parts = [json.loads(m["text"].split("```json\n", 1)[1].rsplit("\n```", 1)[0]) for m in msgs[1:]]
    assert parts[0]["shared_preconditions"] == h["json"]["shared_preconditions"]
    assert [c for p in parts[1:] for c in p["cases"]] == h["json"]["cases"]
    assert len(parts) > 2  # really split


def test_a_case_too_long_for_one_message_is_refused_not_cut():
    msgs, problem = swarm_autosend.messages_for(_handoff(1, pad=6000))
    assert problem and "send it by hand" in problem


# --- Swarm's marker ---------------------------------------------------------


@pytest.mark.parametrize("read, ok", [
    (CLEAR, True),
    ({"ok": True, "messages": []}, True),
    ({"ok": True, "self_user_id": "URAM", "messages": [
        {"ts": "3", "user_id": "URAM", "reactions": ["eyes", "hourglass_flowing_sand"]}]}, False),
    ({"ok": True, "self_user_id": "URAM", "messages": [
        {"ts": "3", "user_id": "URAM", "reactions": ["hourglass_flowing_sand", "white_check_mark"]}]}, True),
    ({"ok": True, "self_user_id": "URAM", "messages": [
        {"ts": "3", "user_id": "URAM", "reactions": []},
        {"ts": "2", "user_id": "USWARM", "reactions": [], "has_hourglass_text": True}]}, False),
    ({"ok": False, "error": "not_authed"}, None),
    (None, None),
])
def test_swarm_marker(read, ok):
    assert swarm_autosend.slack_marker_busy(read)["ok"] is ok


# --- gates ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_clean_confirmed_small_handoff_is_sendable(db, env, fresh_confirmed):
    await _route(db, _handoff(3))
    prep = await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=_builds_ok)
    assert prep["sendable"], prep["gates"]
    assert prep["channel"] == CH and prep["send_enabled"] is False
    out = swarm_autosend.render(prep)
    assert "would send" in out and "Real send flag: off" in out and "[agent] *Swarm handoff" in out


@pytest.mark.asyncio
async def test_more_than_ten_cases_fails(db, env, fresh_confirmed):
    await _route(db, _handoff(11))
    prep = await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=_builds_ok)
    assert _gates(prep)["case_limit"] is False and not prep["sendable"]


@pytest.mark.asyncio
async def test_an_unconfirmed_stored_gate_fails_without_a_fresh_read(db, env):
    await _route(db, _handoff(3, gate="swarm_checks"))

    async def boom(key):
        raise AssertionError("no read when the stored gate already fails")
    prep = await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=boom)
    g = _gates(prep)
    assert g["deploy_check"] is False and g["deploy_check_fresh"] is False


@pytest.mark.asyncio
async def test_a_fresh_deploy_check_that_no_longer_confirms_fails(db, env, monkeypatch):
    monkeypatch.setattr(swarm_handoff, "build_gate", lambda c, t, r: {"status": "not_deployed", "text": "fix gone"})
    from src.app import deploy_check
    monkeypatch.setattr(deploy_check, "evaluate", lambda ticket, step: {})
    await _route(db, _handoff(3))
    prep = await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=_builds_ok)
    assert _gates(prep)["deploy_check_fresh"] is False


@pytest.mark.asyncio
async def test_an_unreadable_ticket_is_unchecked_not_passed(db, env):
    await _route(db, _handoff(3))

    async def down(key):
        raise TimeoutError("jira")
    prep = await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=down)
    assert _gates(prep)["deploy_check_fresh"] is None and not prep["sendable"]


@pytest.mark.asyncio
async def test_swarm_busy_with_another_sent_ticket_fails(db, env, fresh_confirmed):
    await _route(db, _handoff(3))
    await _route(db, _handoff(2, state="sent"), key="SK-9002")
    prep = await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=_builds_ok)
    assert _gates(prep)["swarm_slot"] is False


@pytest.mark.asyncio
async def test_an_old_sent_ticket_no_longer_holds_the_slot(db, env, fresh_confirmed):
    await _route(db, _handoff(3))
    old = _handoff(2, state="sent")
    old["state_at"] = utcnow() - timedelta(hours=settings.swarm_result_wait_hours + 1)
    await _route(db, old, key="SK-9002")
    prep = await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=_builds_ok)
    assert _gates(prep)["swarm_slot"] is True


@pytest.mark.asyncio
async def test_hourglass_on_the_dm_fails_and_an_unread_dm_is_not_a_pass(db, env, fresh_confirmed):
    await _route(db, _handoff(3))
    busy = {"ok": True, "messages": [{"ts": "9", "user_id": "URAM", "reactions": ["hourglass_flowing_sand"]}]}
    assert _gates(await swarm_autosend.prepare(db, KEY, slack_read=busy, read_builds=_builds_ok))["swarm_marker"] is False
    assert _gates(await swarm_autosend.prepare(db, KEY, slack_read=None, read_builds=_builds_ok))["swarm_marker"] is None


@pytest.mark.asyncio
async def test_pii_blocked_stale_or_unrouted_fail(db, env, fresh_confirmed, monkeypatch):
    h = _handoff(3)
    h["json"]["cases"][0]["steps"] = ["Sign in as someone@example.com"]
    await _route(db, h)
    prep = await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=_builds_ok)
    assert _gates(prep)["scans"] is False

    async def moved(db, key):
        return 6
    monkeypatch.setattr(swarm_handoff, "_live_plan_id", moved)
    assert _gates(await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=_builds_ok))["live_plan"] is False
    nothing = await swarm_autosend.prepare(db, "SK-1", slack_read=CLEAR, read_builds=_builds_ok)
    assert nothing["sendable"] is False and nothing["messages"] == []


@pytest.mark.asyncio
async def test_no_channel_fails(db, env, fresh_confirmed, monkeypatch):
    monkeypatch.setattr(settings, "swarm_slack_channel", "")
    await _route(db, _handoff(3))
    assert _gates(await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=_builds_ok))["channel"] is False


# --- headless calls ---------------------------------------------------------


def test_the_dm_read_allows_only_the_read_tool_and_denies_writes():
    seen = {}

    def runner(cmd, *, cwd, timeout=300):
        seen["cmd"] = cmd
        return {"ok": True, "messages": []}
    swarm_autosend.read_dm(CH, cwd="/tmp", runner=runner)
    cmd = seen["cmd"]
    assert cmd[cmd.index("--allowedTools") + 1] == swarm_autosend.READ_ALLOWLIST
    assert swarm_autosend.SEND_TOOL in cmd[cmd.index("--disallowedTools") + 1]
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert CH in cmd[2]


def test_every_headless_claude_runs_with_claude_headless_set(monkeypatch):
    """The global Stop hook skips when CLAUDE_HEADLESS=1; without it the hook
    pushed a prose turn after the JSON answer."""
    import subprocess

    seen = {}

    def fake_run(cmd, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(
            {"is_error": False, "result": '{"ok": true, "messages": []}'}), stderr="")
    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv("TPB_TEST_KEEP", "kept")
    monkeypatch.delenv("CLAUDE_HEADLESS", raising=False)
    out = swarm_autosend.read_dm(CH, cwd="/tmp")
    assert out["ok"] is True
    assert seen["env"]["CLAUDE_HEADLESS"] == "1"
    assert seen["env"]["TPB_TEST_KEEP"] == "kept"  # the rest of the environment is passed on


def test_the_answer_is_read_from_claude_json_output():
    outer = {"is_error": False, "total_cost_usd": 0.01, "permission_denials": [],
             "result": '```json\n{"ok": true, "messages": []}\n```'}
    assert swarm_autosend._result_json(json.dumps(outer))["ok"] is True
    assert swarm_autosend._result_json(json.dumps({"is_error": True, "subtype": "error_max_turns"}))["ok"] is False


# --- the send stays off -----------------------------------------------------


@pytest.mark.asyncio
async def test_send_is_refused_while_the_flag_is_off(db, env, fresh_confirmed):
    await _route(db, _handoff(3))
    prep = await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=_builds_ok)

    def runner(*a, **kw):
        raise AssertionError("nothing may reach Slack")
    with pytest.raises(RuntimeError, match="SWARM_AUTOSEND_ENABLED"):
        await swarm_autosend.send(db, prep, cwd="/tmp", runner=runner)
    assert (await qa_router.latest_for_ticket(db, KEY))["handoff"]["state"] == "pending_approval"


@pytest.mark.asyncio
async def test_send_is_refused_when_a_gate_failed_even_with_the_flag_on(db, env, fresh_confirmed, monkeypatch):
    monkeypatch.setattr(settings, "swarm_autosend_enabled", True)
    await _route(db, _handoff(11))
    prep = await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=_builds_ok)
    with pytest.raises(RuntimeError, match="case_limit"):
        await swarm_autosend.send(db, prep, cwd="/tmp", runner=lambda *a, **kw: {"ok": True})


@pytest.mark.asyncio
async def test_with_the_flag_on_a_send_posts_the_exact_messages_and_marks_it_sent(db, env, fresh_confirmed, monkeypatch):
    monkeypatch.setattr(settings, "swarm_autosend_enabled", True)
    await _route(db, _handoff(3))
    prep = await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=_builds_ok)
    seen = {}

    def runner(cmd, *, cwd, timeout=300):
        seen["cmd"] = cmd
        return send_result(prep["messages"], CH)
    out = await swarm_autosend.send(db, prep, cwd="/tmp", runner=runner)
    assert out["sent"] is True
    cmd = seen["cmd"]
    assert cmd[cmd.index("--allowedTools") + 1] == swarm_autosend.send_allowlist()
    assert json.dumps(prep["messages"], ensure_ascii=False) in cmd[2]
    h = (await qa_router.latest_for_ticket(db, KEY))["handoff"]
    assert h["state"] == "sent" and h["sent"]["ts"] == "1797000000.000000" and h["sent"]["by"]["kind"] == "agent"


@pytest.mark.asyncio
async def test_a_send_that_certainly_posted_nothing_twice_returns_the_handoff_to_pending(db, env, fresh_confirmed,
                                                                                       monkeypatch):
    monkeypatch.setattr(settings, "swarm_autosend_enabled", True)
    await _route(db, _handoff(3))
    prep = await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=_builds_ok)
    runner = SendRunner({"denied": True}, {"missing": True, "tool": PLUGIN})
    out = await swarm_autosend.send(db, prep, cwd="/tmp", runner=runner, sleep=_nosleep)
    assert out["sent"] is False and len(runner.send_cmds) == 2 and not runner.read_cmds
    h = (await qa_router.latest_for_ticket(db, KEY))["handoff"]
    assert h["state"] == "pending_approval" and "retried once" in h["last_send_error"]
    assert "denied: " + CLAUDE_AI in h["last_send_error"]


# --- the DM read through a real (stubbed) claude -p stream ------------------
# 2026-12-28: the claude.ai Slack connector was still connecting when the read
# started, the model loaded the plugin's slack_read_channel instead, dontAsk
# denied it, and every send refused on an UNCHECKED marker.


def _stream(*, tool: str | None, tool_error: bool = False, answer: dict, denials=()) -> str:
    """claude -p stream-json lines: init, (one tool call + its result), the answer, the result event."""
    lines = [{"type": "system", "subtype": "init"}]
    if tool:
        lines.append({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "tu1", "name": tool, "input": {"channel_id": CH}}]}})
        lines.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "tu1", "is_error": tool_error,
             "content": "Permission denied" if tool_error else "messages..."}]}})
    lines.append({"type": "assistant", "message": {"content": [{"type": "text", "text": json.dumps(answer)}]}})
    lines.append({"type": "result", "is_error": False, "result": json.dumps(answer), "total_cost_usd": 0.01,
                  "permission_denials": [{"tool_name": d} for d in denials]})
    return "\n".join(json.dumps(x) for x in lines)


def _stream_runner(*streams):
    """A runner that parses each canned stream the way run_headless does, and records every cmd."""
    calls = []

    def runner(cmd, *, cwd, timeout=300):
        calls.append(cmd)
        return swarm_autosend._result_json(streams[min(len(calls), len(streams)) - 1])
    runner.calls = calls
    return runner


BUSY_ANSWER = {"ok": True, "error": None, "self_user_id": "URAM", "messages": [
    {"ts": "1797300000.000002", "user_id": "USWARM", "reactions": ["hourglass_flowing_sand"],
     "has_hourglass_text": False}]}
CLEAR_ANSWER = {"ok": True, "error": None, "self_user_id": "URAM", "messages": [
    {"ts": "1797300000.000001", "user_id": "USWARM", "reactions": ["white_check_mark"], "has_hourglass_text": False}]}


def test_the_read_allowlist_holds_only_slack_read_tools_on_both_connectors():
    allowed = swarm_autosend.READ_ALLOWLIST.split(",")
    assert allowed == ["mcp__claude_ai_Slack__slack_read_channel", "mcp__plugin_engineering_slack__slack_read_channel"]
    for tool in allowed:
        assert tool.rsplit("__", 1)[-1].startswith("slack_read_")
        assert tool not in swarm_autosend.WRITE_TOOLS
    for word in ("send", "post", "react", "update", "create", "upload", "schedule", "add_"):
        assert not any(word in t for t in allowed), word
    # Every write is denied on both connectors.
    for server in swarm_autosend.SLACK_SERVERS:
        for suffix in ("slack_send_message", "slack_send_message_draft", "slack_add_reaction",
                       "slack_schedule_message", "slack_update_canvas", "slack_complete_file_upload"):
            assert server + suffix in swarm_autosend.WRITE_TOOLS
    # A read allowlist can never be built around a write.
    for bad in (swarm_autosend.SEND_TOOL, "mcp__claude_ai_Slack__slack_add_reaction", "Bash"):
        with pytest.raises(ValueError):
            swarm_autosend.read_allowlist(bad)


def test_every_slack_read_in_the_bot_allows_reads_only():
    """read_dm, find_post and both thread readers: allowlist all slack_read_*, writes denied."""
    from src.app.services import swarm_fix_followup, swarm_followup

    calls = []

    def runner(cmd, *, cwd, timeout=300):  # answers with the first tool each read allows
        calls.append(cmd)
        tool = cmd[cmd.index("--allowedTools") + 1].split(",")[0]
        return swarm_autosend._result_json(_stream(tool=tool, answer={"ok": True, "replies": []}))
    runner.calls = calls
    swarm_autosend.read_dm(CH, cwd="/tmp", runner=runner)
    swarm_autosend.find_post(CH, KEY, utcnow(), cwd="/tmp", runner=runner)
    swarm_followup.read_thread(CH, "1797300000.000001", cwd="/tmp", runner=runner)
    swarm_fix_followup.read_thread(CH, "1797300000.000001", cwd="/tmp", runner=runner)
    assert len(runner.calls) == 4
    for cmd in runner.calls:
        allowed = cmd[cmd.index("--allowedTools") + 1].split(",")
        denied = cmd[cmd.index("--disallowedTools") + 1].split(",")
        assert allowed and all(t.rsplit("__", 1)[-1].startswith("slack_read_") for t in allowed)
        assert not set(allowed) & set(denied)
        assert swarm_autosend.SEND_TOOL in denied
        assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"


@pytest.mark.parametrize("tool", ["mcp__claude_ai_Slack__slack_read_channel",
                                  "mcp__plugin_engineering_slack__slack_read_channel"])
def test_a_clear_dm_read_on_either_connector_passes_the_marker_gate(tool):
    runner = _stream_runner(_stream(tool=tool, answer=CLEAR_ANSWER))
    gate = swarm_autosend.slack_marker_busy(swarm_autosend.read_dm(CH, cwd="/tmp", runner=runner))
    assert gate["ok"] is True and "no open ⏳" in gate["detail"]


def test_a_busy_hourglass_reads_busy():
    runner = _stream_runner(_stream(tool=swarm_autosend.READ_TOOL, answer=BUSY_ANSWER))
    gate = swarm_autosend.slack_marker_busy(swarm_autosend.read_dm(CH, cwd="/tmp", runner=runner))
    assert gate["ok"] is False and "⏳" in gate["detail"]


def test_a_denied_read_is_unchecked_with_the_reason_after_one_retry():
    plugin = "mcp__plugin_engineering_slack__slack_send_message"  # a tool the allowlist denies
    # The model claims a clear DM, but the only tool it called was denied: never a pass.
    denied = _stream(tool=plugin, tool_error=True, answer=CLEAR_ANSWER, denials=[plugin])
    slept = []
    runner = _stream_runner(denied)
    read = swarm_autosend.read_dm(CH, cwd="/tmp", runner=runner, sleep=slept.append)
    assert len(runner.calls) == 2 and slept == [swarm_autosend.READ_RETRY_DELAY_S]
    gate = swarm_autosend.slack_marker_busy(read)
    assert gate["ok"] is None
    assert "no Slack read ran" in gate["detail"] and plugin in gate["detail"] and "retried once" in gate["detail"]


def test_a_read_that_called_no_tool_is_unchecked_not_clear():
    runner = _stream_runner(_stream(tool=None, answer={"ok": True, "self_user_id": "URAM", "messages": []}))
    gate = swarm_autosend.slack_marker_busy(swarm_autosend.read_dm(CH, cwd="/tmp", runner=runner, sleep=lambda s: None))
    assert gate["ok"] is None and "tools called: none" in gate["detail"]


def test_a_connector_that_was_not_ready_is_read_on_the_retry():
    first = _stream(tool="mcp__claude_ai_Slack__slack_read_channel", tool_error=True,
                    answer={"ok": False, "error": "No such tool available"})
    runner = _stream_runner(first, _stream(tool=swarm_autosend.READ_TOOL, answer=BUSY_ANSWER))
    gate = swarm_autosend.slack_marker_busy(swarm_autosend.read_dm(CH, cwd="/tmp", runner=runner,
                                                                    sleep=lambda s: None))
    assert len(runner.calls) == 2 and gate["ok"] is False and "⏳" in gate["detail"]


def test_a_failed_claude_run_is_unchecked_with_its_error():
    def runner(cmd, *, cwd, timeout=300):
        return {"ok": False, "error": "claude -p exited 1: boom"}
    gate = swarm_autosend.slack_marker_busy(swarm_autosend.read_dm(CH, cwd="/tmp", runner=runner))
    assert gate["ok"] is None and "claude -p exited 1: boom" in gate["detail"]


def test_without_our_own_user_id_an_hourglass_in_the_newest_message_still_reads_busy():
    read = {"ok": True, "self_user_id": None, "messages": [
        {"ts": "1797300000.000003", "user_id": "USWARM", "reactions": [], "has_hourglass_text": True}]}
    assert swarm_autosend.slack_marker_busy(read)["ok"] is False
    read["messages"][0]["has_hourglass_text"] = False
    assert swarm_autosend.slack_marker_busy(read)["ok"] is True


# --- the SEND through a real (stubbed) claude -p stream ---------------------
# 2026-12-29: the send raced the same way as the read (17c189f): only the
# claude.ai send was allowed, so a run where the plugin's Slack loaded first
# posted nothing. A send now allows slack_send_message on both connectors and
# nothing else, is judged by its tool trace, and is never re-sent blind.


async def _sending_prep(db, monkeypatch, n: int = 3):
    monkeypatch.setattr(settings, "swarm_autosend_enabled", True)
    monkeypatch.setattr(settings, "swarm_send_lease_minutes", 15)
    await _route(db, _handoff(n))
    return await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=_builds_ok)


async def _send(db, prep, runner):
    return await swarm_autosend.send(db, prep, cwd="/tmp", runner=runner, sleep=_nosleep, read_sleep=lambda s: None)


async def _h(db):
    return (await qa_router.latest_for_ticket(db, KEY))["handoff"]


def test_the_send_allowlist_holds_only_slack_send_message_on_both_connectors():
    assert swarm_autosend.SEND_TOOLS == ("mcp__claude_ai_Slack__slack_send_message",
                                         "mcp__plugin_engineering_slack__slack_send_message")
    assert swarm_autosend.send_allowlist().split(",") == list(swarm_autosend.SEND_TOOLS)
    assert swarm_autosend.send_allowlist(PLUGIN) == swarm_autosend.send_allowlist()
    for bad in ("mcp__claude_ai_Slack__slack_send_message_draft", "mcp__plugin_engineering_slack__slack_add_reaction",
                "mcp__claude_ai_Slack__slack_schedule_message", swarm_autosend.READ_TOOL, "Bash",
                "mcp__other_slack__slack_send_message"):
        with pytest.raises(ValueError):
            swarm_autosend.slack_send_tools(bad)
    cmd = swarm_autosend.send_cmd("post it")
    denied = cmd[cmd.index("--disallowedTools") + 1].split(",")
    assert not set(denied) & set(swarm_autosend.SEND_TOOLS)
    for server in swarm_autosend.SLACK_SERVERS:  # every other write is denied on both connectors
        for suffix in swarm_autosend.SLACK_WRITE_SUFFIXES:
            if suffix != "slack_send_message":
                assert server + suffix in denied
    assert {"Bash", "WebFetch", "WebSearch", "Agent"} <= set(denied)
    # A send command carrying anything more (or denying less) is refused before it runs.
    wider = list(cmd)
    wider[wider.index("--allowedTools") + 1] += ",mcp__claude_ai_Slack__slack_add_reaction"
    with pytest.raises(ValueError):
        swarm_autosend.check_send_cmd(wider)
    narrower = list(cmd)
    narrower[narrower.index("--disallowedTools") + 1] = "Bash"
    with pytest.raises(ValueError):
        swarm_autosend.check_send_cmd(narrower)


def test_every_send_prompt_names_both_twins_and_keeps_the_messages_exact():
    from src.app.services import swarm_fix_send, swarm_followup

    msgs = [{"where": "top", "text": "[agent] hi"}, {"where": "thread", "text": "[agent] part 1/1"}]
    for prompt in (swarm_autosend.send_prompt(CH, msgs), swarm_fix_send.send_prompt(CH, msgs),
                   swarm_followup.nudge_prompt(CH, "1797000000.000001", "[agent] any news?")):
        assert all(t in prompt for t in swarm_autosend.SEND_TOOLS) and f"channel_id {CH!r}" in prompt
    assert json.dumps(msgs, ensure_ascii=False) in swarm_autosend.send_prompt(CH, msgs)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [CLAUDE_AI, PLUGIN])
async def test_a_send_on_either_connector_is_sent_with_the_ts_from_its_trace(db, env, fresh_confirmed, monkeypatch,
                                                                            tool):
    prep = await _sending_prep(db, monkeypatch)
    runner = SendRunner({"tool": tool, "ts_base": 1797400000})
    out = await _send(db, prep, runner)
    assert out["sent"] is True and out["resolved_by"] == "trace" and len(runner.send_cmds) == 1
    assert not runner.read_cmds
    h = await _h(db)
    assert h["state"] == "sent" and h["sent"]["ts"] == "1797400000.000000" and h["send_lease"] is None
    assert h["sent"]["permalink"].endswith("/p1797400000000000")
    # Every message posted starts with "[agent] " and is passed verbatim.
    _, msgs = parse_send_cmd(runner.send_cmds[0])
    assert msgs == prep["messages"] and all(m["text"].startswith("[agent] ") for m in msgs)


@pytest.mark.asyncio
async def test_a_denied_twin_is_retried_once_and_the_retry_posts(db, env, fresh_confirmed, monkeypatch):
    prep = await _sending_prep(db, monkeypatch)
    runner = SendRunner({"denied": True, "tool": PLUGIN}, {"tool": CLAUDE_AI})
    slept = []

    async def sleep(s):
        slept.append(s)
    out = await swarm_autosend.send(db, prep, cwd="/tmp", runner=runner, sleep=sleep)
    assert out["sent"] is True and len(runner.send_cmds) == 2 and not runner.read_cmds
    assert slept == [swarm_autosend.SEND_RETRY_DELAY_S]
    assert [a["status"] for a in out["attempts"]] == ["not_sent", "sent"]
    assert (await _h(db))["state"] == "sent"


@pytest.mark.asyncio
async def test_a_claimed_success_with_no_send_call_is_not_trusted(db, env, fresh_confirmed, monkeypatch):
    prep = await _sending_prep(db, monkeypatch)
    lie = {"ok": True, "ts": "1797000000.000000", "posted": 3, "permalink": None, "error": None}
    runner = SendRunner({"posts": 0, "answer": lie}, {"posts": 0, "answer": lie})
    out = await _send(db, prep, runner)
    assert out["sent"] is False and len(runner.send_cmds) == 2
    assert (await _h(db))["state"] == "pending_approval"


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [
    {"fail_at": 0, "fail_text": "upstream timeout"},                     # errored after the call started
    {"pending_at": 0},                                                    # the call never returned
    {"ok": False, "error": "TimeoutExpired: claude -p timed out"},       # no trace at all
    {"to_channel": "C0WRONG"},                                            # posted, but not to Swarm's DM
])
async def test_an_uncertain_send_found_in_the_dm_is_marked_sent_and_never_resent(db, env, fresh_confirmed,
                                                                                 monkeypatch, first):
    prep = await _sending_prep(db, monkeypatch)
    runner = SendRunner(first, read={"ok": True, "error": None, "ts": "1797000000.000777",
                                     "permalink": "https://x/p1797000000000777"})
    out = await _send(db, prep, runner)
    assert out["sent"] is True and out["resolved_by"] == "find_post"
    assert len(runner.send_cmds) == 1 and len(runner.read_cmds) == 1  # read, never re-sent
    h = await _h(db)
    assert h["state"] == "sent" and h["sent"]["ts"] == "1797000000.000777" and "uncertain" in h["sent"]["note"]


@pytest.mark.asyncio
async def test_an_uncertain_send_with_no_post_in_the_dm_needs_a_person_and_is_not_resent(db, env, fresh_confirmed,
                                                                                         monkeypatch):
    prep = await _sending_prep(db, monkeypatch)
    runner = SendRunner({"pending_at": 0}, read={"ok": True, "error": None, "ts": None, "permalink": None})
    out = await _send(db, prep, runner)
    assert out["sent"] is False and len(runner.send_cmds) == 1 and len(runner.read_cmds) == 1
    h = await _h(db)
    assert h["state"] == "needs_check" and "no post in the DM yet" in h["last_send_error"]
    assert "not re-sent" in h["last_send_error"]


@pytest.mark.asyncio
async def test_an_uncertain_send_with_an_unreadable_dm_needs_a_person(db, env, fresh_confirmed, monkeypatch):
    prep = await _sending_prep(db, monkeypatch)
    runner = SendRunner({"ok": False, "error": "claude -p exited 1: boom"},
                        read={"ok": False, "error": "MCP connect timeout"})
    out = await _send(db, prep, runner)
    assert out["sent"] is False and len(runner.send_cmds) == 1
    h = await _h(db)
    assert h["state"] == "needs_check" and "could not be read" in h["last_send_error"]


@pytest.mark.asyncio
async def test_a_partial_post_needs_a_person_without_a_read_or_a_resend(db, env, fresh_confirmed, monkeypatch):
    prep = await _sending_prep(db, monkeypatch)
    for spec in ({"fail_at": 1, "fail_text": "<tool_use_error>No such tool available</tool_use_error>"},
                 {"fail_at": 2}):  # part 2 certainly did not post / part 3 may have
        await db[qa_router.COLLECTION].delete_many({})
        prep = await _sending_prep(db, monkeypatch)
        runner = SendRunner(spec)
        out = await _send(db, prep, runner)
        assert out["sent"] is False and len(runner.send_cmds) == 1 and not runner.read_cmds
        h = await _h(db)
        assert h["state"] == "needs_check" and "of 3 messages" in h["last_send_error"]


@pytest.mark.asyncio
async def test_a_lost_lease_stops_the_send_before_the_retry(db, env, fresh_confirmed, monkeypatch):
    prep = await _sending_prep(db, monkeypatch)

    async def sleep(s):  # the lease is settled by someone else meanwhile
        await db[qa_router.COLLECTION].update_one({"ticket_key": KEY}, {"$set": {
            "handoff.state": "pending_approval", "handoff.send_lease": None}})
    runner = SendRunner({"denied": True})
    out = await swarm_autosend.send(db, prep, cwd="/tmp", runner=runner, sleep=sleep)
    assert out["sent"] is False and "no longer ours" in out["error"] and len(runner.send_cmds) == 1


@pytest.mark.asyncio
async def test_renewing_a_lease_pushes_it_out_only_for_its_owner(db, env, monkeypatch):
    monkeypatch.setattr(settings, "swarm_send_lease_minutes", 15)
    await _route(db, _handoff(3))
    doc = await swarm_handoff.claim_send(db, await qa_router.latest_for_ticket(db, KEY), owner="autosend", by="t")
    await db[qa_router.COLLECTION].update_one({"_id": doc["_id"]}, {"$set": {
        "handoff.send_lease.expires_at": utcnow() + timedelta(minutes=1)}})
    assert await swarm_handoff.renew_lease(db, doc) is True
    exp = (await _h(db))["send_lease"]["expires_at"]
    assert qa_router._utc(exp) > utcnow() + timedelta(minutes=14)
    stranger = {**doc, "handoff": {**doc["handoff"], "send_lease": {"token": "not-mine"}}}
    assert await swarm_handoff.renew_lease(db, stranger) is False


@pytest.mark.asyncio
async def test_run_send_refuses_a_message_without_the_agent_prefix():
    async def renew():
        return True
    with pytest.raises(ValueError):
        await swarm_autosend.run_send([{"where": "top", "text": "hi"}], "p", channel=CH, ticket_key=KEY,
                                      since=utcnow(), what="x", cwd="/tmp", runner=SendRunner(), renew=renew)


def test_classify_send_reads_the_trace_not_the_answer():
    msgs = [{"text": "[agent] a"}, {"text": "[agent] b"}]
    c = swarm_autosend.classify_send
    assert c(send_result(msgs, CH), msgs, CH)["status"] == "sent"
    assert c(send_result(msgs, CH, tool=PLUGIN), msgs, CH)["status"] == "sent"
    assert c(send_result(msgs, CH, denied=True), msgs, CH)["status"] == "not_sent"
    assert c(send_result(msgs, CH, missing=True), msgs, CH)["status"] == "not_sent"
    assert c(send_result(msgs, CH, posts=1), msgs, CH)["status"] == "partial"
    assert c(send_result(msgs, CH, fail_at=0), msgs, CH)["status"] == "uncertain"
    assert c(send_result(msgs, CH, is_error=True), msgs, CH)["status"] == "sent"  # all posted, then the run failed
    assert c({"ok": False, "error": "OSError", "_not_started": True}, msgs, CH)["status"] == "not_sent"
    assert c({"ok": True, "posted": 2, "ts": "1797000000.000000"}, msgs, CH)["status"] == "uncertain"  # no trace
    # The stream's answer is garbled, but the trace shows both posts.
    garbled = send_stream(msgs, CH, answer={"no": "ok key"})
    assert c(swarm_autosend._result_json(garbled), msgs, CH)["status"] == "sent"


# --- c5 fix-brief send and the follow-up nudge use the same twins ----------


def test_the_nudge_allows_both_twins_and_trusts_only_the_trace():
    from src.app.services import swarm_followup

    assert swarm_followup.SEND_TOOL == CLAUDE_AI
    msgs = [{"text": "[agent] any news?"}]
    assert swarm_autosend.classify_send(send_result(msgs, CH, tool=PLUGIN), msgs, CH)["status"] == "sent"
