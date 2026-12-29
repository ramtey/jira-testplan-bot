"""n16: the Swarm send lock and its lease.

The Send button, mark-sent and auto-send must never both send one handoff, nor
send two handoffs at once for Swarm's one slot. A send claims the handoff
atomically (``pending_approval`` -> ``sending`` with a lease) under a short
global mutex that also re-checks the slot. A send that crashed used to hold
the slot for the full 48h result wait; now its lease runs out in minutes and
the next sweep settles it from a read of the DM, never by sending again.
Slack is never reached: every runner is a fake.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from fastapi import HTTPException

from src.app.config import settings
from src.app.db.base import utcnow
from src.app.services import qa_router, swarm_autosend, swarm_handoff
from tests.swarm_send_fakes import SendRunner, is_send, parse_send_cmd, send_result
from tests.test_swarm_autosend import CLEAR, KEY, _builds_ok, _handoff, _route, db, env, fresh_confirmed  # noqa: F401

OTHER = "SK-9003"


@pytest.fixture
def on(monkeypatch, env, fresh_confirmed):  # noqa: F811
    monkeypatch.setattr(settings, "swarm_autosend_enabled", True)
    monkeypatch.setattr(settings, "swarm_send_lease_minutes", 15)
    monkeypatch.setattr(settings, "swarm_pending_hold_hours", 4)
    monkeypatch.setattr(settings, "swarm_result_wait_hours", 48)

    async def human(db):
        return {"kind": "human", "email": "qa@example.com"}
    monkeypatch.setattr(swarm_handoff, "_actor", human)


class SlowRunner:
    """A headless runner that posts after a pause, so two senders overlap."""

    def __init__(self):
        self.posts = []

    def __call__(self, cmd, *, cwd, timeout=300):
        import time

        time.sleep(0.05)
        assert is_send(cmd)
        self.posts.append(cmd)
        channel, msgs = parse_send_cmd(cmd)
        return send_result(msgs, channel, ts_base=1797000000 + len(self.posts))


async def _state(db, key=KEY):
    return (await qa_router.latest_for_ticket(db, key))["handoff"]


@pytest.mark.asyncio
async def test_two_concurrent_auto_sends_of_one_handoff_post_once(db, on):  # noqa: F811
    await _route(db, _handoff(3))
    prep = await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=_builds_ok)
    assert prep["sendable"]
    runner = SlowRunner()
    a, b = await asyncio.gather(swarm_autosend.send(db, prep, cwd="/tmp", runner=runner),
                                swarm_autosend.send(db, prep, cwd="/tmp", runner=runner))
    assert sorted([a["sent"], b["sent"]]) == [False, True]
    assert len(runner.posts) == 1
    loser = a if not a["sent"] else b
    assert loser["claimed"] is False
    h = await _state(db)
    assert h["state"] == "sent" and h["send_lease"] is None


@pytest.mark.asyncio
async def test_two_tickets_sending_at_once_only_one_takes_swarms_slot(db, on, monkeypatch):  # noqa: F811
    # Widen the window between "is Swarm free?" and the claim, as a slow
    # database would: without the mutex both senders see it free and both post.
    real_busy = qa_router.swarm_busy

    async def slow_busy(*a, **kw):
        out = await real_busy(*a, **kw)
        await asyncio.sleep(0.02)
        return out
    monkeypatch.setattr(qa_router, "swarm_busy", slow_busy)
    # Both pass the gates: KEY's unapproved handoff is past its 4h hold, and
    # OTHER's was built later, so neither holds the slot against the other.
    old = _handoff(3)
    old["built_at"] = old["state_at"] = utcnow() - timedelta(hours=5)
    await _route(db, old)
    other = _handoff(3)
    other["json"]["ticket"] = OTHER
    other["built_at"] = utcnow()
    await _route(db, other, key=OTHER)
    p1 = await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=_builds_ok)
    p2 = await swarm_autosend.prepare(db, OTHER, slack_read=CLEAR, read_builds=_builds_ok)
    assert p1["sendable"] and p2["sendable"]  # both looked free before either claimed
    runner = SlowRunner()
    a, b = await asyncio.gather(swarm_autosend.send(db, p1, cwd="/tmp", runner=runner),
                                swarm_autosend.send(db, p2, cwd="/tmp", runner=runner))
    assert sorted([a["sent"], b["sent"]]) == [False, True]
    assert len(runner.posts) == 1
    loser = a if not a["sent"] else b
    assert "busy" in loser["error"] or "being claimed" in loser["error"]
    states = sorted([(await _state(db, KEY))["state"], (await _state(db, OTHER))["state"]])
    assert states == ["pending_approval", "sent"]


@pytest.mark.asyncio
async def test_the_button_and_mark_sent_are_refused_while_auto_send_holds_the_lease(db, on, monkeypatch):  # noqa: F811
    await _route(db, _handoff(3))
    doc = await qa_router.latest_for_ticket(db, KEY)
    await swarm_handoff.claim_send(db, doc, owner="autosend", by="agent")

    class NeverSend:
        async def send(self, *a, **kw):
            raise AssertionError("the button must not post while another sender holds the lease")
    with pytest.raises(HTTPException) as e:
        await swarm_handoff.send(db, KEY, confirm=True, sender=NeverSend())
    assert e.value.status_code == 409
    with pytest.raises(HTTPException) as e:
        await swarm_handoff.mark_sent(db, KEY, confirm=True, note="posted it myself")
    assert e.value.detail["error"] == "send_in_progress"
    assert (await _state(db))["state"] == "sending"


@pytest.mark.asyncio
async def test_a_held_mutex_refuses_a_claim_and_an_abandoned_one_expires(db, on):  # noqa: F811
    await _route(db, _handoff(3))
    doc = await qa_router.latest_for_ticket(db, KEY)
    await db[swarm_handoff.LOCKS].insert_one({"_id": swarm_handoff.SLOT_MUTEX, "owner": "someone",
                                              "expires_at": utcnow() + timedelta(seconds=30)})
    with pytest.raises(HTTPException) as e:
        await swarm_handoff.claim_send(db, doc, owner="autosend", by="agent")
    assert e.value.detail["error"] == "send_in_progress"
    await db[swarm_handoff.LOCKS].update_one({"_id": swarm_handoff.SLOT_MUTEX},
                                             {"$set": {"expires_at": utcnow() - timedelta(seconds=1)}})
    doc = await swarm_handoff.claim_send(db, doc, owner="autosend", by="agent")
    assert doc["handoff"]["state"] == "sending"
    assert await db[swarm_handoff.LOCKS].find_one({"_id": swarm_handoff.SLOT_MUTEX}) is None  # released


@pytest.mark.asyncio
async def test_a_partial_post_goes_to_a_person_not_back_to_pending(db, on):  # noqa: F811
    await _route(db, _handoff(3))
    prep = await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=_builds_ok)
    runner = SendRunner({"posts": 1})
    out = await swarm_autosend.send(db, prep, cwd="/tmp", runner=runner)
    assert len(runner.send_cmds) == 1 and not runner.read_cmds  # never re-sent, nothing to read
    assert out["sent"] is False
    h = await _state(db)
    assert h["state"] == "needs_check" and "posted 1 of" in h["last_send_error"]
    # needs_check holds the slot (the post may have landed), like an unapproved handoff.
    assert (await qa_router.swarm_busy(db, except_key=OTHER))["state"] == "needs_check"


# --- the lease -------------------------------------------------------------


async def _expired_sending(db):
    await _route(db, _handoff(3))
    doc = await qa_router.latest_for_ticket(db, KEY)
    doc = await swarm_handoff.claim_send(db, doc, owner="autosend", by="agent")
    past = utcnow() - timedelta(minutes=20)
    await db[qa_router.COLLECTION].update_one({"_id": doc["_id"]}, {"$set": {
        "handoff.state_at": past, "handoff.send_lease.at": past,
        "handoff.send_lease.expires_at": past + timedelta(minutes=15)}})
    return doc


@pytest.mark.asyncio
async def test_an_expired_lease_no_longer_holds_swarms_slot(db, on):  # noqa: F811
    await _expired_sending(db)
    assert await qa_router.swarm_busy(db, except_key=OTHER) is None


@pytest.mark.asyncio
async def test_a_live_lease_is_left_alone(db, on):  # noqa: F811
    await _route(db, _handoff(3))
    doc = await qa_router.latest_for_ticket(db, KEY)
    await swarm_handoff.claim_send(db, doc, owner="autosend", by="agent")

    async def find(key, since):
        raise AssertionError("a live send is not checked")
    assert await swarm_handoff.settle_expired_sends(db, find_post=find) == []
    assert (await _state(db))["state"] == "sending"


@pytest.mark.asyncio
async def test_expired_lease_with_the_post_in_the_dm_becomes_sent(db, on):  # noqa: F811
    await _expired_sending(db)

    async def find(key, since):
        assert key == KEY
        return {"ok": True, "ts": "1797000000.000123", "permalink": "https://x/p1797000000000123"}
    done = await swarm_handoff.settle_expired_sends(db, find_post=find)
    assert [d["to"] for d in done] == ["sent"]
    h = await _state(db)
    assert h["state"] == "sent" and h["sent"]["ts"] == "1797000000.000123" and h["send_lease"] is None


@pytest.mark.asyncio
async def test_expired_lease_with_no_post_returns_to_pending_without_sending(db, on):  # noqa: F811
    await _expired_sending(db)

    async def find(key, since):
        return {"ok": True, "ts": None}
    done = await swarm_handoff.settle_expired_sends(db, find_post=find)
    assert [d["to"] for d in done] == ["pending_approval"]
    h = await _state(db)
    assert h["state"] == "pending_approval" and "no post was found" in h["last_send_error"]


@pytest.mark.asyncio
async def test_expired_lease_with_an_unreadable_dm_needs_a_person(db, on):  # noqa: F811
    await _expired_sending(db)

    async def find(key, since):
        return {"ok": False, "error": "claude -p exited 1"}
    done = await swarm_handoff.settle_expired_sends(db, find_post=find)
    assert [d["to"] for d in done] == ["needs_check"]
    h = await _state(db)
    assert h["state"] == "needs_check" and "could not be read" in h["last_send_error"]
    # A person who checked the DM can now mark it sent.
    doc = await swarm_handoff.mark_sent(db, KEY, confirm=True, note="it was there")
    assert doc["handoff"]["state"] == "sent"


@pytest.mark.asyncio
async def test_mark_sent_after_an_expired_lease_is_allowed(db, on):  # noqa: F811
    await _expired_sending(db)
    doc = await swarm_handoff.mark_sent(db, KEY, confirm=True, note="posted by hand after the crash")
    assert doc["handoff"]["state"] == "sent" and doc["handoff"]["send_lease"] is None


def test_find_post_reads_only_and_never_trusts_a_malformed_ts():
    seen = {}

    def runner(cmd, *, cwd, timeout=300):
        seen["cmd"] = cmd
        return {"ok": True, "ts": "yesterday"}
    out = swarm_autosend.find_post("D0TEST", KEY, utcnow(), cwd="/tmp", runner=runner)
    assert out["ok"] is False
    cmd = seen["cmd"]
    assert cmd[cmd.index("--allowedTools") + 1] == swarm_autosend.READ_ALLOWLIST
    assert swarm_autosend.SEND_TOOL in cmd[cmd.index("--disallowedTools") + 1]


# --- the watcher's auto-send pass --------------------------------------------


class SweepRunner:
    def __init__(self):
        self.tools = []

    def __call__(self, cmd, *, cwd, timeout=300):
        tools = cmd[cmd.index("--allowedTools") + 1]
        self.tools.append(tools)
        if tools == swarm_autosend.READ_ALLOWLIST:
            return CLEAR
        channel, msgs = parse_send_cmd(cmd)
        return send_result(msgs, channel, ts_base=1797300000)


@pytest.mark.asyncio
async def test_the_sweep_auto_sends_a_passing_handoff_once(db, on, monkeypatch):  # noqa: F811
    from src.app.services import swarm_followup, uat_runs

    monkeypatch.setattr(uat_runs, "read_ticket_builds", _builds_ok)
    h = _handoff(3)
    h["built_at"] = utcnow()
    await _route(db, h)
    runner = SweepRunner()
    lines = await swarm_followup.autosend_pending(db, cwd="/tmp", runner=runner)
    assert any("SENT ts 1797300000.000000" in x for x in lines)
    assert runner.tools == [swarm_autosend.READ_ALLOWLIST, swarm_autosend.send_allowlist()]
    assert (await _state(db))["state"] == "sent"
    # The next sweep finds nothing pending: nothing more is posted.
    assert await swarm_followup.autosend_pending(db, cwd="/tmp", runner=runner) == []
    assert runner.tools.count(swarm_autosend.send_allowlist()) == 1


@pytest.mark.asyncio
async def test_the_sweep_reads_no_slack_when_a_gate_fails_and_rechecks_only_after_the_retry(db, on, monkeypatch):  # noqa: F811
    from src.app.services import swarm_followup, uat_runs

    monkeypatch.setattr(uat_runs, "read_ticket_builds", _builds_ok)
    h = _handoff(11)  # over the case limit
    h["built_at"] = utcnow()
    await _route(db, h)
    runner = SweepRunner()
    lines = await swarm_followup.autosend_pending(db, cwd="/tmp", runner=runner)
    assert lines == [f"swarm auto-send {KEY}: not sent: case_limit"] and runner.tools == []
    assert (await _state(db))["autosend"]["failed"] == ["case_limit"]
    assert await swarm_followup.autosend_pending(db, cwd="/tmp", runner=runner) == []  # throttled
