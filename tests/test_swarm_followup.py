"""n16 step 2: the bot follows a sent Swarm handoff's thread.

Pilot #2 (SK-3261): Swarm promised a rerun window (Mon 12/14 7:30-8:00 PT),
the scheduled run failed to start, and it only ran after we nudged. The
follow-up records the ack, the promised window, questions and results.json,
and nudges once per window when nothing comes. Slack is never reached: every
runner is a fake, and the results.json below is the shape SK-3261's came in.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from src.app.config import settings
from src.app.db.base import utcnow
from src.app.db.models.case_result import CaseResult
from src.app.services import qa_router, swarm_autosend, swarm_followup
from src.app.services.progress_key import build_progress_key
from tests.swarm_send_fakes import PLUGIN, is_send, parse_send_cmd, send_result
from tests.test_uat_runs import BODY, _live_plan, db  # noqa: F401

KEY = "SK-1"
PKEY = build_progress_key(["SK-1"], json.dumps(BODY)).upper()
RAM, SWARM = "URAM", "USWARM"
CH = "D0TEST"
SENT_TS = "1797023955.289129"  # 2026-12-11 21:19:15Z
SENT_AT = datetime.fromtimestamp(float(SENT_TS), tz=timezone.utc)
HANDED = ["happy_path:0", "edge_cases:0", "regression_checklist:0"]


def _ts(at: datetime) -> str:
    return f"{at.timestamp():.6f}"


def _results(**over) -> str:
    data = {"ticket": KEY, "plan_id": 1, "status": "final: all cases rerun with screenshots", "cases": [
        {"id": "happy_path:0", "status": "passed", "observed": "Forms reloaded", "evidence": ["hp0.png"]},
        {"id": "edge_cases:0", "status": "failed", "observed": "reload accepted", "evidence": ["ec0.png"]},
        {"id": "regression_checklist:0", "status": "blocked", "observed": "logout dead-ends",
         "blocked_reason": "A signed-out frame never shows /logged_out in the demo host"}]}
    data.update(over)
    return json.dumps(data)


@pytest.fixture(autouse=True)
def cfg(monkeypatch):
    monkeypatch.setattr(settings, "swarm_slack_channel", CH)
    monkeypatch.setattr(settings, "swarm_autosend_enabled", False)
    monkeypatch.setattr(settings, "swarm_nudge_no_reply_hours", 2.0)
    monkeypatch.setattr(settings, "swarm_nudge_grace_minutes", 60)
    monkeypatch.setattr(settings, "swarm_nudge_quiet_hours", 24.0)
    monkeypatch.setattr(settings, "swarm_nudge_human_after_hours", 4.0)
    monkeypatch.setattr(settings, "swarm_followup_poll_minutes", 15)
    monkeypatch.setattr(settings, "swarm_local_tz", "America/Los_Angeles")


def _h(**fu) -> dict:
    return {"state": "sent", "state_at": SENT_AT, "sent": {"ts": SENT_TS, "channel": CH, "at": SENT_AT},
            "followup": fu}


def _reply(at: datetime, user=SWARM, kind="progress", **kw) -> dict:
    return {"ts": _ts(at), "user_id": user, "kind": kind, "summary": kw.pop("summary", kind), **kw}


def _read(*replies, results_text=None, file_id=None) -> dict:
    return {"ok": True, "parent_user_id": RAM, "replies": list(replies), "results_text": results_text,
            "results_file_id": file_id}


def _decide(h, read, now):
    return swarm_followup.decide(h, read, ticket_key=KEY, handed=HANDED, plan_id=1, now=now)


# --- results parsing ---------------------------------------------------------


def test_final_results_map_blocked_to_not_run_with_swarms_reason():
    r = swarm_followup.parse_results(_results(), handed=HANDED, ticket_key=KEY, plan_id=1)
    assert r["ok"] and r["final"]
    by = {x["case_id"]: x for x in r["results"]}
    assert by["happy_path:0"]["status"] == "passed" and "hp0.png" in by["happy_path:0"]["note"]
    assert by["edge_cases:0"]["status"] == "failed"
    assert by["regression_checklist:0"]["status"] == "not_run"
    assert "never shows /logged_out" in by["regression_checklist:0"]["note"]
    assert r["counts"] == {"passed": 1, "failed": 1, "not_run": 1}


@pytest.mark.parametrize("over,problem", [
    ({"ticket": "SK-2"}, "is for SK-2"),
    ({"plan_id": 99}, "plan 99"),
    ({"cases": [{"id": "happy_path:9", "status": "passed"}]}, "not handed"),
    ({"cases": [{"id": "happy_path:0", "status": "mostly ok"}]}, "unknown status"),
])
def test_results_that_would_record_a_wrong_verdict_record_nothing(over, problem):
    r = swarm_followup.parse_results(_results(**over), handed=HANDED, ticket_key=KEY, plan_id=1)
    assert not r["ok"] and any(problem in p for p in r["problems"])


def test_interim_results_are_not_final_and_garbage_is_not_json():
    r = swarm_followup.parse_results(_results(status="interim: screenshots need a rerun"),
                                     handed=HANDED, ticket_key=KEY, plan_id=1)
    assert r["ok"] and not r["final"]
    assert not swarm_followup.parse_results("not json", handed=HANDED, ticket_key=KEY, plan_id=1)["ok"]


# --- nudge timing ----------------------------------------------------------------


def test_no_reply_waits_then_nudges_once_then_asks_a_person():
    h = _h()
    assert _decide(h, _read(), SENT_AT + timedelta(hours=1))["action"]["kind"] == "none"
    d = _decide(h, _read(), SENT_AT + timedelta(hours=2, minutes=1))
    assert d["action"]["kind"] == "nudge" and d["action"]["key"] == "no_reply"
    assert d["action"]["text"].startswith("[agent] ") and KEY in d["action"]["text"]
    # Nudged: no second nudge for the same window ...
    nudged = _h(nudges=[{"key": "no_reply", "at": SENT_AT + timedelta(hours=2, minutes=1)}])
    assert _decide(nudged, _read(), SENT_AT + timedelta(hours=4))["action"]["kind"] == "none"
    # ... and once the nudge has gone unanswered long enough, a person is asked.
    d = _decide(nudged, _read(), SENT_AT + timedelta(hours=6, minutes=2))
    assert d["action"]["kind"] == "needs_human" and "has not replied" in d["action"]["reason"]


def test_a_promised_window_that_passed_gets_one_nudge():
    """SK-3261: Swarm promised Mon 12/14 7:30-8:00 PT; nothing came."""
    ack = _reply(SENT_AT + timedelta(minutes=1), kind="ack")
    promise_at = SENT_AT + timedelta(minutes=39)
    promise = _reply(promise_at, kind="eta", window={"start": "2026-12-14T07:30:00-08:00",
                                                     "end": "2026-12-14T08:00:00-08:00"})
    read = _read(ack, promise)
    end = datetime(2026, 12, 14, 16, 0, tzinfo=timezone.utc)
    d = _decide(_h(), read, end + timedelta(minutes=30))  # inside the grace: wait
    assert d["action"]["kind"] == "none"
    assert d["facts"]["window"]["end"] == end and d["facts"]["ack"]["ts"] == ack["ts"]
    d = _decide(_h(), read, end + timedelta(minutes=61))
    assert d["action"]["kind"] == "nudge" and d["action"]["key"] == f"window:{end.isoformat()}"
    assert "Mon 12/14 7:30am PST" in d["action"]["text"]
    # One nudge per window: already nudged for it, nothing more (until a person is due).
    nudged = _h(nudges=[{"key": d["action"]["key"], "at": end + timedelta(minutes=61)}])
    assert _decide(nudged, read, end + timedelta(hours=2))["action"]["kind"] == "none"


def test_a_new_window_after_a_nudge_may_be_nudged_again():
    end1 = datetime(2026, 12, 14, 16, 0, tzinfo=timezone.utc)
    p1 = _reply(SENT_AT + timedelta(minutes=39), kind="eta",
                window={"start": "2026-12-14T07:30:00-08:00", "end": "2026-12-14T08:00:00-08:00"})
    nudge = _reply(end1 + timedelta(minutes=65), user=RAM, kind="other")
    p2 = _reply(end1 + timedelta(minutes=80), kind="eta",
                window={"start": "2026-12-14T13:00:00-08:00", "end": "2026-12-14T14:00:00-08:00"})
    h = _h(nudges=[{"key": f"window:{end1.isoformat()}", "at": end1 + timedelta(minutes=65)}])
    end2 = datetime(2026, 12, 14, 22, 0, tzinfo=timezone.utc)
    d = _decide(h, _read(p1, nudge, p2), end2 + timedelta(minutes=61))
    assert d["action"]["kind"] == "nudge" and d["action"]["key"] == f"window:{end2.isoformat()}"


def test_a_window_with_no_time_zone_is_never_guessed():
    p = _reply(SENT_AT + timedelta(minutes=5), kind="eta", window={"start": "2026-12-14T07:30:00",
                                                                    "end": "2026-12-14T08:00:00"})
    d = _decide(_h(), _read(p), SENT_AT + timedelta(hours=3))
    assert d["facts"]["window"] is None and d["action"]["kind"] == "none"  # quiet rule: 24h


def test_an_open_question_goes_to_a_person_and_is_never_nudged_over():
    q = _reply(SENT_AT + timedelta(minutes=5), kind="question", question="Which account for S2?")
    d = _decide(_h(), _read(q), SENT_AT + timedelta(hours=30))
    assert d["action"]["kind"] == "needs_human" and "Which account for S2?" in d["action"]["reason"]
    assert d["facts"]["questions"][0]["text"] == "Which account for S2?"
    answered = _reply(SENT_AT + timedelta(minutes=20), user=RAM, kind="other")
    d = _decide(_h(), _read(q, answered), SENT_AT + timedelta(hours=1))
    assert d["facts"]["questions"] == [] and d["action"]["kind"] == "none"


def test_final_results_are_recorded_not_nudged():
    rep = _reply(SENT_AT + timedelta(days=3), kind="results", results_file_id="F1")
    d = _decide(_h(), _read(rep, results_text=_results(), file_id="F1"), SENT_AT + timedelta(days=3, hours=1))
    assert d["action"]["kind"] == "record_results" and len(d["action"]["results"]) == 3


def test_interim_results_keep_watching():
    rep = _reply(SENT_AT + timedelta(minutes=38), kind="interim_results", results_file_id="F0")
    d = _decide(_h(), _read(rep, results_text=_results(status="final"), file_id="F0"),
                SENT_AT + timedelta(hours=1))
    assert d["facts"]["results"]["final"] is False and d["action"]["kind"] == "none"


# --- acting on it ------------------------------------------------------------------


async def _sent_route(db, plan, state="sent", **fu):
    await db[qa_router.COLLECTION].insert_one({
        "ticket_key": KEY, "plan_id": plan.id, "plan_version": 1, "route": "swarm", "progress_key": PKEY,
        "cases": {"swarm": HANDED, "local": [], "excluded": {}}, "created_at": utcnow(),
        "handoff": {**_h(**fu), "state": state, "history": []}})
    return await qa_router.latest_for_ticket(db, KEY)


class Runner:
    def __init__(self, read, post=None):
        self.read, self.post, self.calls = read, post or {"ts_base": 1797300001}, []

    def __call__(self, cmd, *, cwd, timeout=300):
        tools = cmd[cmd.index("--allowedTools") + 1]
        if is_send(cmd):
            swarm_autosend.check_send_cmd(cmd)
            self.calls.append(swarm_followup.SEND_TOOL)
            channel, msgs = parse_send_cmd(cmd)
            return send_result(msgs, channel, **self.post)
        self.calls.append(tools)
        assert swarm_followup.SEND_TOOL in cmd[cmd.index("--disallowedTools") + 1]  # reads never write
        return self.read


@pytest.mark.asyncio
async def test_results_json_is_recorded_and_frees_the_slot(db):  # noqa: F811
    plan = await _live_plan(db)
    doc = await _sent_route(db, plan)
    rep = _reply(utcnow() - timedelta(minutes=5), kind="results", results_file_id="F1")
    runner = Runner(_read(rep, results_text=_results(plan_id=plan.id), file_id="F1"))
    out = await swarm_followup.follow_one(db, doc, cwd="/tmp", runner=runner)
    assert any("recorded Swarm's results.json: 1 passed, 1 failed, 1 not run" in x for x in out["lines"])
    h = (await qa_router.latest_for_ticket(db, KEY))["handoff"]
    assert h["state"] == "results_received" and h["followup"]["results_by"] == "agent:swarm-followup"
    rows = {r["case_id"]: r async for r in db[CaseResult.__collection__].find({})}
    assert rows["regression_checklist:0"]["status"] == "not_run"
    assert "logged_out" in rows["regression_checklist:0"]["not_run"]["detail"]
    assert {r["source"] for r in rows.values()} == {"swarm_import"}


@pytest.mark.asyncio
async def test_a_nudge_is_posted_once_with_the_flag_on(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "swarm_autosend_enabled", True)
    plan = await _live_plan(db)
    doc = await _sent_route(db, plan)
    runner = Runner(_read())
    now = SENT_AT + timedelta(hours=3)
    out = await swarm_followup.follow_one(db, doc, cwd="/tmp", runner=runner, now=now)
    assert any("nudged Swarm" in x for x in out["lines"])
    assert runner.calls.count(swarm_followup.SEND_TOOL) == 1
    h = (await qa_router.latest_for_ticket(db, KEY))["handoff"]
    assert [n["key"] for n in h["followup"]["nudges"]] == ["no_reply"] and h["followup"]["nudges"][0]["posted"]
    # A second sweep (or an overlapping one holding the stale doc) never nudges again.
    await swarm_followup.follow_one(db, doc, cwd="/tmp", runner=runner, now=now + timedelta(minutes=20))
    assert runner.calls.count(swarm_followup.SEND_TOOL) == 1


@pytest.mark.asyncio
async def test_with_the_flag_off_a_nudge_is_only_said(db):  # noqa: F811
    plan = await _live_plan(db)
    doc = await _sent_route(db, plan)
    runner = Runner(_read())
    out = await swarm_followup.follow_one(db, doc, cwd="/tmp", runner=runner, now=SENT_AT + timedelta(hours=3))
    assert any("SWARM_AUTOSEND_ENABLED is off" in x for x in out["lines"])
    assert swarm_followup.SEND_TOOL not in runner.calls


@pytest.mark.asyncio
async def test_an_unreadable_thread_is_never_read_as_no_reply(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "swarm_autosend_enabled", True)
    plan = await _live_plan(db)
    doc = await _sent_route(db, plan)
    runner = Runner({"ok": False, "error": "claude -p exited 1"})
    for i in range(3):
        doc = await qa_router.latest_for_ticket(db, KEY)
        out = await swarm_followup.follow_one(db, doc, cwd="/tmp", runner=runner,
                                              now=SENT_AT + timedelta(hours=3 + i))
    assert swarm_followup.SEND_TOOL not in runner.calls
    fu = (await qa_router.latest_for_ticket(db, KEY))["handoff"]["followup"]
    assert fu["read_fails"] == 3 and "could not be read 3 times" in fu["needs_human"]
    assert "needs a person" in out["lines"][-1]


@pytest.mark.asyncio
async def test_a_settled_handoff_is_only_shown_never_acted_on(db):  # noqa: F811
    plan = await _live_plan(db)
    doc = await _sent_route(db, plan, state="results_received")
    rep = _reply(utcnow() - timedelta(minutes=5), kind="results", results_file_id="F1")
    runner = Runner(_read(rep, results_text=_results(plan_id=plan.id), file_id="F1"))
    out = await swarm_followup.follow_one(db, doc, cwd="/tmp", runner=runner, force=True)
    assert out["verdict"].startswith("nothing to do") and out["decision"]["action"]["kind"] == "record_results"
    assert [r async for r in db[CaseResult.__collection__].find({})] == []
    assert (await qa_router.latest_for_ticket(db, KEY))["handoff"].get("followup") == {}


def test_a_hand_marked_send_is_followed_from_its_permalink():
    h = {"sent": {"note": "Posted: https://skyslope.slack.com/archives/D0CPBHHCNKC/p1797023955289129 — ok"}}
    assert swarm_followup.thread_of(h) == ("D0CPBHHCNKC", "1797023955.289129")


def test_an_answer_wrapped_in_prose_is_still_read_and_prose_alone_is_a_failed_read():
    """A live SK-3261 replay came back as a sentence around the JSON."""
    from src.app.services import swarm_autosend

    outer = {"is_error": False, "total_cost_usd": 0.02, "permission_denials": [],
             "result": 'Here is the thread:\n{"ok": true, "replies": [], "parent_user_id": "U1"}\nDone.'}
    assert swarm_autosend._result_json(json.dumps(outer))["parent_user_id"] == "U1"
    with pytest.raises(ValueError, match="no JSON object"):
        swarm_autosend._result_json(json.dumps({**outer, "result": "I could not read it."}))


def test_a_stop_hook_turn_after_the_answer_does_not_lose_it():
    """Live replay: Ram's require-links Stop hook made the model answer again
    in prose after its JSON; the JSON is taken from the earlier message."""
    from src.app.services import swarm_autosend

    lines = [
        {"type": "system", "subtype": "init"},
        {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "slack_read_thread"}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": '{"ok": true, "replies": [], '
                                                                               '"parent_user_id": "URAM"}'}]}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Links: [SK-3261](https://x)"}]}},
        {"type": "result", "is_error": False, "result": "Links: [SK-3261](https://x)", "total_cost_usd": 0.02,
         "permission_denials": []},
    ]
    out = swarm_autosend._result_json("\n".join(json.dumps(x) for x in lines))
    assert out["ok"] is True and out["parent_user_id"] == "URAM" and out["_cost_usd"] == 0.02


@pytest.mark.asyncio
async def test_a_nudge_posts_on_the_plugin_twin_and_an_unconfirmed_one_goes_to_a_person(db, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "swarm_autosend_enabled", True)
    plan = await _live_plan(db)
    doc = await _sent_route(db, plan)
    out = await swarm_followup.follow_one(db, doc, cwd="/tmp", runner=Runner(_read(), post={"tool": PLUGIN}),
                                          now=SENT_AT + timedelta(hours=3))
    assert any("nudged Swarm" in x for x in out["lines"])
    await db[qa_router.COLLECTION].delete_many({})
    doc = await _sent_route(db, plan)
    runner = Runner(_read(), post={"pending_at": 0})
    out = await swarm_followup.follow_one(db, doc, cwd="/tmp", runner=runner, now=SENT_AT + timedelta(hours=3))
    assert runner.calls.count(swarm_followup.SEND_TOOL) == 1  # never re-posted
    fu = (await qa_router.latest_for_ticket(db, KEY))["handoff"]["followup"]
    assert fu["nudges"][0]["posted"] is False and "uncertain" in fu["needs_human"]
