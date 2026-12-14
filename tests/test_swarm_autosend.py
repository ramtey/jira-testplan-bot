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
    assert cmd[cmd.index("--allowedTools") + 1] == swarm_autosend.READ_TOOL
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
        return {"ok": True, "ts": "123.4", "posted": len(prep["messages"]), "permalink": None}
    out = await swarm_autosend.send(db, prep, cwd="/tmp", runner=runner)
    assert out["sent"] is True
    cmd = seen["cmd"]
    assert cmd[cmd.index("--allowedTools") + 1] == swarm_autosend.SEND_TOOL
    assert json.dumps(prep["messages"], ensure_ascii=False) in cmd[2]
    h = (await qa_router.latest_for_ticket(db, KEY))["handoff"]
    assert h["state"] == "sent" and h["sent"]["ts"] == "123.4" and h["sent"]["by"]["kind"] == "agent"


@pytest.mark.asyncio
async def test_a_failed_send_returns_the_handoff_to_pending(db, env, fresh_confirmed, monkeypatch):
    monkeypatch.setattr(settings, "swarm_autosend_enabled", True)
    await _route(db, _handoff(3))
    prep = await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=_builds_ok)
    out = await swarm_autosend.send(db, prep, cwd="/tmp",
                                    runner=lambda cmd, *, cwd, timeout=300: {"ok": False, "error": "not_authed"})
    assert out["sent"] is False
    h = (await qa_router.latest_for_ticket(db, KEY))["handoff"]
    assert h["state"] == "pending_approval" and "not_authed" in h["last_send_error"]
