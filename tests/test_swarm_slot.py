"""n23: one rule for what holds Swarm's one slot (``qa_router.slot_windows``).

On 2026-12-11 SK-3325's handoff had sat ``blocked`` on its build since
12-10 15:33Z and was never sent, yet the router counted it as "Swarm busy" for
the full 48h result wait and routed SK-3261 local (R2). Auto-send, meanwhile,
counted only ``sent`` handoffs, so the two disagreed about the same slot.

Ram's rule ("fix slot"): only ``sending`` or ``sent`` hold the slot (for
SWARM_RESULT_WAIT_HOURS); ``pending_approval`` holds it for at most
SWARM_PENDING_HOLD_HOURS; a never-sent ``blocked`` or ``build_failed`` handoff
never does. The router, auto-send and the Send button must agree on every case.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi import HTTPException

from src.app.config import settings
from src.app.db.base import utcnow
from src.app.services import qa_router, swarm_autosend, swarm_handoff
from tests.test_qa_router import NoModel, _reads, _ticket, swarm  # noqa: F401
from tests.test_swarm_autosend import CLEAR, KEY, _builds_ok, _gates, _handoff, _route, env, fresh_confirmed  # noqa: F401
from tests.test_uat_runs import _live_plan, db  # noqa: F401

HOLDER = "SK-9002"

# (state, hours since state_at, holds the slot)
CASES = [
    ("blocked", 1, False),
    ("blocked", 30, False),  # SK-3325 at the time SK-3261 was routed
    ("build_failed", 1, False),
    ("pending_approval", 3, True),
    ("pending_approval", 5, False),
    # n16: a send holds the slot for its lease (15 min), not the 48h result
    # wait: a crash mid-send no longer blocks Swarm for two days.
    ("sending", 0.1, True),
    ("sending", 1, False),
    ("sending", 49, False),
    ("needs_check", 3, True),
    ("needs_check", 5, False),
    ("sent", 47, True),
    ("sent", 49, False),
    ("withdrawn", 1, False),
    ("results_received", 1, False),
]


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(settings, "swarm_result_wait_hours", 48)
    monkeypatch.setattr(settings, "swarm_send_lease_minutes", 15)
    monkeypatch.setattr(settings, "swarm_pending_hold_hours", 4)


async def _hold(db, state: str, hours: float, key: str = HOLDER, built_hours: float | None = None) -> dict:
    h = _handoff(2, state=state)
    h["state_at"] = utcnow() - timedelta(hours=hours)
    h["built_at"] = utcnow() - timedelta(hours=hours if built_hours is None else built_hours)
    await _route(db, h, key=key)
    return h


@pytest.mark.asyncio
@pytest.mark.parametrize("state,hours,holds", CASES)
async def test_swarm_busy_follows_the_rule(db, windows, state, hours, holds):
    await _hold(db, state, hours)
    busy = await qa_router.swarm_busy(db, except_key=KEY)
    assert (busy is not None) is holds
    if holds:
        assert busy["ticket_key"] == HOLDER and busy["state"] == state
        assert "holds the slot until" in busy["state_words"]


@pytest.mark.asyncio
async def test_a_ticket_never_blocks_itself(db, windows):
    await _hold(db, "sent", 1)
    assert await qa_router.swarm_busy(db, except_key=HOLDER) is None


@pytest.mark.asyncio
async def test_the_hold_window_is_a_setting(db, windows, monkeypatch):
    await _hold(db, "pending_approval", 5)
    assert await qa_router.swarm_busy(db) is None
    monkeypatch.setattr(settings, "swarm_pending_hold_hours", 6)
    assert (await qa_router.swarm_busy(db))["ticket_key"] == HOLDER


@pytest.mark.asyncio
@pytest.mark.parametrize("state,hours,holds", CASES)
async def test_router_auto_send_and_send_button_agree(db, monkeypatch, windows, swarm, env, fresh_confirmed,
                                                      state, hours, holds):
    await _hold(db, state, hours)

    # The router: a one-web-case ticket goes to Swarm unless the slot is held (R2).
    body = {"happy_path": [{"title": "Web", "surface": "web_ui", "steps": ["Open Forms"], "expected": "Shown"}]}
    _reads(monkeypatch, _ticket(targets=[{"repo": "example-org/files-ui", "commit": "c" * 40,
                                          "platform": "web", "changed": [], "deploy": []}], prs=[]))
    await _live_plan(db, body=body, ticket_key="SK-1")
    routed = await qa_router.route_ticket(db, "SK-1", llm=NoModel())
    assert (routed.rule == "R2") is holds, routed.reason
    if holds:
        assert f"busy with {HOLDER}" in routed.reason
    await db[qa_router.COLLECTION].delete_many({"ticket_key": "SK-1"})

    # Auto-send's slot gate on a sendable handoff for another ticket.
    await _route(db, _handoff(3))
    prep = await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=_builds_ok)
    assert _gates(prep)["swarm_slot"] is (not holds)

    # The Send button: refused as busy exactly when the slot is held (with no
    # channel set, a free slot is refused one step later, so nothing is sent).
    monkeypatch.setattr(settings, "swarm_slack_channel", "")
    with pytest.raises(HTTPException) as e:
        await swarm_handoff.send(db, KEY, confirm=True)
    assert (e.value.detail["error"] == "swarm_busy") is holds, e.value.detail


@pytest.mark.asyncio
async def test_a_failed_send_does_not_restart_the_approval_hold(db, windows):
    # Built 5h ago; a failed send put it back to pending_approval 1h ago.
    await _hold(db, "pending_approval", 1, built_hours=5)
    assert await qa_router.swarm_busy(db) is None


@pytest.mark.asyncio
async def test_a_pending_handoff_the_annotation_guard_blocks_holds_nothing(db, windows):
    h = _handoff(2)
    h["json"]["cases"][0]["steps"] = ["Open file (a). [A new annotation (rule ZZ)]"]
    assert swarm_handoff.annotation_block_reason(h)
    await _route(db, h, key=HOLDER)
    assert await qa_router.swarm_busy(db) is None


@pytest.mark.asyncio
async def test_two_unsent_handoffs_never_block_each_other(db, env, fresh_confirmed, windows):
    older = await _hold(db, "pending_approval", 2, key=HOLDER)
    newer = await _hold(db, "pending_approval", 1, key=KEY)
    # The router, for a third ticket, sees the slot held.
    assert await qa_router.swarm_busy(db, except_key="SK-1") is not None
    # The earlier-built handoff may be sent; the later one waits for it.
    assert await qa_router.swarm_busy(db, except_key=HOLDER, own_built_at=older["built_at"]) is None
    assert (await qa_router.swarm_busy(db, except_key=KEY, own_built_at=newer["built_at"]))["ticket_key"] == HOLDER
    prep = await swarm_autosend.prepare(db, KEY, slack_read=CLEAR, read_builds=_builds_ok)
    assert _gates(prep)["swarm_slot"] is False


@pytest.mark.asyncio
async def test_the_longest_hold_is_the_one_reported(db, windows):
    await _hold(db, "sent", 2, key="SK-9003")
    await _hold(db, "pending_approval", 1, key=HOLDER)
    busy = await qa_router.swarm_busy(db)
    assert busy["ticket_key"] == "SK-9003" and busy["state"] == "sent"
