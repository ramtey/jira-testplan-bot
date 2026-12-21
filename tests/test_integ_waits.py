"""n12: how long a ticket waits for its fix to reach integ, from when a
person could start testing, and which repos' integ builds could not be read.

h4 (2026-12-11) could confirm only 2 blocks: no record said when a person
started waiting, and 20 of 217 runs could not read integ (agent-calculator
14, agent-coach 3, broker-wrapped 3). Two of those three already had integ
copies the build check never matched (``integ-west (agent-coach-api)``,
``integ-east (skysights-api)``); agent-calculator's lives in fnf-deployments
as ``integ.integ-west``.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from mongomock_motor import AsyncMongoMockClient

from src.app import main
from src.app.config import settings
from src.app.db import mongo as db_mongo
from src.app.deploy_check import env_family
from src.app.services import auto_post, integ_waits, queue_watcher
from src.app.services.uat_runs import _build_for

T0 = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)


@pytest.fixture
def db(monkeypatch):
    client = AsyncMongoMockClient()
    database = client["testplan_test"]
    monkeypatch.setattr(db_mongo, "_client", client)
    monkeypatch.setattr(db_mongo, "_db", database)
    monkeypatch.setattr(settings, "auto_post_status", "In Testing")
    monkeypatch.setattr(settings, "uat_test_env", "integ,integ-west")
    return database


class Jira:
    def __init__(self, at="2026-12-10T07:03:12.000-0800", fail=False):
        self.at, self.fail, self.calls = at, fail, 0

    async def last_entered_status(self, key, status):
        self.calls += 1
        assert status == "In Testing"
        if self.fail:
            raise httpx.ConnectError("vpn down")
        return {"at": self.at, "by": "Someone"}


def _b(status, repo="skyslope/files-ui", env="integ", detail=None):
    return {"repo": repo, "status": status, "env": env, "detail": detail}


@pytest.mark.asyncio
async def test_a_wait_runs_from_the_in_testing_move_until_the_fix_is_seen(db):
    jira = Jira()
    await integ_waits.record_entered(db, "sk-3325", jira=jira, now=T0)
    # A later sweep inside the lookback window does not read Jira again.
    await integ_waits.record_entered(db, "SK-3325", jira=jira, now=T0 + timedelta(minutes=5))
    assert jira.calls == 1
    await integ_waits.observe(db, "SK-3325", [_b("not_included", detail="integ runs featureforms-x")],
                              source="build_check", now=T0 + timedelta(minutes=10))
    await integ_waits.observe(db, "SK-3325", [_b("not_included")], source="build_check",
                              now=T0 + timedelta(hours=1))
    await integ_waits.observe(db, "SK-3325", [_b("included")], source="deploy_check",
                              now=T0 + timedelta(hours=2, minutes=24))
    s = await integ_waits.summary(db, now=T0 + timedelta(hours=5))
    assert s["tickets_in_testing"] == 1 and s["starts_from_jira"] == 1
    assert s["waits"] == 1 and s["open_waits"] == 0 and s["tickets_waited"] == 1
    row = s["rows"][0]
    # 07:03:12 PT = 15:03:12 UTC; seen at 17:24 UTC.
    assert row["start_source"] == "entered" and row["hours"] == pytest.approx(2.35, abs=0.01)
    assert s["hours_median_closed"] == row["hours"]
    assert "SK-3325 skyslope/files-ui: 2.35 h from In Testing" in integ_waits.render(s)


@pytest.mark.asyncio
async def test_an_unread_changelog_starts_from_first_seen_and_says_so(db):
    await integ_waits.record_entered(db, "SK-1", jira=Jira(fail=True), now=T0)
    cycle = await integ_waits.latest_cycle(db, "SK-1")
    assert cycle["entered_at"] is None and cycle["entered_source"] == "first_seen"
    await integ_waits.observe(db, "SK-1", [_b("not_included")], source="build_check", now=T0 + timedelta(hours=1))
    s = await integ_waits.summary(db, now=T0 + timedelta(hours=3))
    assert s["rows"][0]["start_source"] == "first_missing" and s["rows"][0]["open"]
    assert s["rows"][0]["hours"] == 2.0 and s["starts_from_jira"] == 0


@pytest.mark.asyncio
async def test_a_ticket_the_watcher_never_saw_enter_reads_the_changelog_once(db):
    jira = Jira()
    await integ_waits.observe(db, "SK-2", [_b("not_included")], source="deploy_check", jira=jira,
                              now=T0 + timedelta(hours=1))
    assert jira.calls == 1
    s = await integ_waits.summary(db, now=T0 + timedelta(hours=1))
    assert s["rows"][0]["start_source"] == "entered"


@pytest.mark.asyncio
async def test_only_integ_answers_open_or_close_a_wait_and_blind_reads_are_counted(db):
    await integ_waits.record_entered(db, "SK-3", jira=Jira(), now=T0)
    blind = _b("unverified", repo="skyslope/agent-calculator", env=None,
               detail="skyslope/agent-calculator has no deploy-state source for UAT_TEST_ENV=integ")
    await integ_waits.observe(db, "SK-3", [_b("not_included", env="staging-east"), blind,
                                           _b("unverifiable", repo="skyslope/agent-coach", env=None,
                                              detail="integ-west: GitHub compare failed")],
                              source="build_check", now=T0 + timedelta(hours=1))
    await integ_waits.observe(db, "SK-3", [blind], source="build_check", now=T0 + timedelta(hours=2))
    s = await integ_waits.summary(db, now=T0 + timedelta(hours=2))
    assert s["waits"] == 0
    by = {b["repo"]: b for b in s["blind"]}
    assert by["skyslope/agent-calculator"]["reads"] == 2
    assert by["skyslope/agent-calculator"]["reasons"] == ["no integ deploy source"]
    assert by["skyslope/agent-coach"]["reasons"] == ["integ build unreadable"]


@pytest.mark.asyncio
async def test_the_watcher_records_the_move_into_testing(db, monkeypatch):
    monkeypatch.setattr(settings, "auto_post_on_queue", False)
    monkeypatch.setattr(settings, "uat_auto_queue", False)
    monkeypatch.setattr(settings, "auto_post_lookback_hours", 24)
    post = AsyncMock(return_value=auto_post.AutoPostOutcome("SK-9", auto_post.POSTED))
    with patch.object(queue_watcher.JiraClient, "search_keys_entered_status", AsyncMock(return_value=["SK-9"])), \
         patch.object(queue_watcher.JiraClient, "last_entered_status",
                      AsyncMock(return_value={"at": "2026-12-11T16:00:00.000+0000"})), \
         patch.object(queue_watcher.auto_post, "auto_post_own_plan", post):
        await queue_watcher.sweep_auto_post(projects=["SK"])
    cycle = await integ_waits.latest_cycle(db, "SK-9")
    assert cycle["entered_source"] == "jira"
    assert integ_waits._aware(cycle["entered_at"]) == datetime(2026, 12, 11, 16, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_the_readout_route(db):
    await integ_waits.record_entered(db, "SK-4", jira=Jira(), now=T0)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://t") as api:
        r = await api.get("/integ-waits", params={"since": "2026-12-01"})
        bad = await api.get("/integ-waits", params={"since": "Dec 1"})
    assert r.status_code == 200 and r.json()["tickets_in_testing"] == 1
    assert r.json()["text"].startswith("Integ waits since 2026-12-01")
    assert bad.status_code == 422


# --- the three blind repos ----------------------------------------------------


def _copy(env, included, tag="main-abc1234", ships=None):
    return {"env": env, "tag": tag, "deployed_commit": tag[-7:], "included": included, "error": None,
            "ships": ships}


def _target(repo, deploy):
    return {"repo": repo, "commit": "f1x0000aaaa", "platform": "backend", "deploy": deploy,
            "gate": {"prs": [{"number": 1, "status": "MERGED"}]}}


def test_cluster_labels_name_their_environment_before_the_dot():
    assert env_family("integ.integ-west") == "integ"
    assert env_family("dev.integ-west") is None
    assert env_family("staging.staging-west") == "staging"
    assert env_family("prod.fnf-prod-west") == "prod"
    assert env_family("integ-east (skysights-api)") == "integ"


def test_agent_coach_reads_its_integ_west_images(db):
    t = _target("skyslope/agent-coach", [
        _copy("integ-west (agent-coach-api)", True, ships=True),
        _copy("integ-west (agent-coach-admin-ui)", False, ships=False),
        _copy("ss-prod-west (agent-coach-api)", False)])
    b = _build_for(t, [])
    assert b["status"] == "included" and b["env"] == "integ-west (agent-coach-api)"


def test_broker_wrapped_reads_its_integ_east_copies(db):
    t = _target("skyslope/broker-wrapped", [
        _copy("integ-east (skysights-api)", False, tag="dev-0000001"),
        _copy("integ-east (skysights-admin-ui)", True),
        _copy("ss-prod-east (skysights-api)", True)])
    b = _build_for(t, [])
    assert b["status"] == "not_included"
    assert b["detail"].startswith("integ-east (skysights-api) runs dev-0000001, which does not contain f1x0000")


def test_agent_calculator_reads_integ_not_its_dev_copy(db):
    t = _target("skyslope/agent-calculator", [
        _copy("dev.integ-west", False, tag="main-e8c94e0"),
        _copy("integ.integ-west", True, tag="main-e8c94e0"),
        _copy("staging-east", True)])
    b = _build_for(t, [])
    assert b["status"] == "included" and b["env"] == "integ.integ-west"


def test_still_no_integ_copy_is_said_not_guessed(db):
    t = _target("skyslope/agent-calculator", [_copy("ss-prod-west", True), _copy("staging-east", True)])
    b = _build_for(t, [])
    assert b["status"] == "unverified" and "no deploy-state source for UAT_TEST_ENV" in b["detail"]


# --- n59: a wait ends when the ticket leaves testing ------------------------
#
# SK-3382 entered In Testing 2026-12-16 16:00Z, read "fix not on integ", and
# moved to Ready for Release ~58 min later. No read ever saw the fix, so the
# readout said "open, 122 h" five days on.


class StatusJira(Jira):
    def __init__(self, status="In Testing", moves=(), fail_status=False, **kw):
        super().__init__(**kw)
        self.status, self.moves, self.fail_status, self.status_calls = status, list(moves), fail_status, 0

    async def status_moves(self, key):
        self.status_calls += 1
        if self.fail_status:
            raise httpx.ConnectError("vpn down")
        return {"status": self.status, "moves": self.moves}


def _mv(at, frm, to):
    return {"at": at, "from": frm, "to": to}


ENTER = _mv("2026-12-10T07:03:12.000-0800", "Ready for Test", "In Testing")


async def _open_wait(db, key="SK-3382"):
    await integ_waits.record_entered(db, key, jira=Jira(), now=T0)
    await integ_waits.observe(db, key, [_b("not_included")], source="build_check",
                              now=T0 + timedelta(minutes=20))


@pytest.mark.asyncio
async def test_a_ticket_that_left_testing_closes_its_wait_at_the_jira_move(db):
    await _open_wait(db)
    jira = StatusJira(status="Ready for Release",
                      moves=[ENTER, _mv("2026-12-10T16:01:00.000+0000", "In Testing", "Ready for Release")])
    closed = await integ_waits.close_left_testing(db, jira=jira, now=T0 + timedelta(days=5))
    assert [c["ticket_key"] for c in closed] == ["SK-3382"]
    s = await integ_waits.summary(db, now=T0 + timedelta(days=5))
    row = s["rows"][0]
    assert not row["open"] and row["closed_reason"] == "left_testing" and row["ended_source"] == "jira"
    assert row["closed_at"] == datetime(2026, 12, 10, 16, 1, tzinfo=timezone.utc)
    assert row["closed_status"] == "Ready for Release" and row["seen_at"] is None
    # 15:03:12 → 16:01: under an hour, not five days.
    assert row["hours"] == pytest.approx(0.96, abs=0.01)
    # Never counted as time waited for the fix, and listed apart.
    assert s["open_waits"] == 0 and s["waits_left_testing"] == 1
    assert s["hours_median_closed"] is None and s["hours_total"] == 0
    assert s["hours_left_testing"] == row["hours"]
    text = integ_waits.render(s)
    assert "left testing 2026-12-10 16:01 UTC to Ready for Release, fix never seen on integ" in text
    assert "0 still open, 1 ended when the ticket left testing" in text
    # A second pass finds nothing open, so reads Jira no more.
    await integ_waits.close_left_testing(db, jira=jira, now=T0 + timedelta(days=5, minutes=5))
    assert jira.status_calls == 1


@pytest.mark.asyncio
async def test_a_ticket_still_in_testing_keeps_its_wait_open_and_confirmed(db):
    await _open_wait(db, "SK-3488")
    jira = StatusJira(moves=[ENTER])
    assert await integ_waits.close_left_testing(db, jira=jira, now=T0 + timedelta(hours=3)) == []
    s = await integ_waits.summary(db, now=T0 + timedelta(hours=3))
    row = s["rows"][0]
    assert row["open"] and row["closed_reason"] is None
    assert row["status_checked_at"] == T0 + timedelta(hours=3) and s["open_waits_unconfirmed"] == 0
    assert "open, still In Testing at 2026-12-10 18:00 UTC" in integ_waits.render(s)


@pytest.mark.asyncio
async def test_an_unread_status_leaves_the_wait_open_and_unconfirmed(db):
    await _open_wait(db)
    assert await integ_waits.close_left_testing(db, jira=StatusJira(fail_status=True),
                                                now=T0 + timedelta(hours=3)) == []
    s = await integ_waits.summary(db, now=T0 + timedelta(hours=3))
    assert s["rows"][0]["open"] and s["open_waits_unconfirmed"] == 1
    assert "open, In Testing not yet confirmed" in integ_waits.render(s)


@pytest.mark.asyncio
async def test_a_bounce_back_into_testing_still_ends_the_old_cycle(db):
    await _open_wait(db)
    jira = StatusJira(moves=[ENTER, _mv("2026-12-10T17:00:00.000+0000", "In Testing", "In Progress"),
                             _mv("2026-12-11T17:00:00.000+0000", "In Progress", "In Testing")])
    closed = await integ_waits.close_left_testing(db, jira=jira, now=T0 + timedelta(days=2))
    assert closed[0]["closed_at"] == datetime(2026, 12, 10, 17, tzinfo=timezone.utc)
    assert closed[0]["status"] == "In Progress"
    # The re-entry opens a new cycle even inside the lookback window.
    jira.at = "2026-12-11T17:00:00.000+0000"
    await integ_waits.record_entered(db, "SK-3382", jira=jira, now=T0 + timedelta(days=2))
    cycle = await integ_waits.latest_cycle(db, "SK-3382")
    assert integ_waits._aware(cycle["entered_at"]) == datetime(2026, 12, 11, 17, tzinfo=timezone.utc)
    assert not cycle.get("ended_at")


@pytest.mark.asyncio
async def test_no_move_in_the_changelog_closes_at_the_pass_that_noticed(db):
    await _open_wait(db)
    jira = StatusJira(status="Done", moves=[])
    closed = await integ_waits.close_left_testing(db, jira=jira, now=T0 + timedelta(hours=4))
    assert closed[0]["ended_source"] == "noticed" and closed[0]["closed_at"] == T0 + timedelta(hours=4)
    assert "(noticed by the watcher) to Done" in integ_waits.render(await integ_waits.summary(db))


@pytest.mark.asyncio
async def test_a_read_after_the_ticket_left_opens_no_new_wait(db):
    await _open_wait(db)
    await integ_waits.close_left_testing(
        db, jira=StatusJira(status="Ready for Release",
                            moves=[ENTER, _mv("2026-12-10T16:01:00.000+0000", "In Testing", "Ready for Release")]),
        now=T0 + timedelta(hours=2))
    await integ_waits.observe(db, "SK-3382", [_b("not_included")], source="deploy_check",
                              now=T0 + timedelta(hours=3))
    s = await integ_waits.summary(db, now=T0 + timedelta(hours=3))
    assert s["waits"] == 1 and s["open_waits"] == 0


@pytest.mark.asyncio
async def test_a_seen_fix_still_closes_the_wait_as_before(db):
    await _open_wait(db)
    await integ_waits.observe(db, "SK-3382", [_b("included")], source="build_check",
                              now=T0 + timedelta(hours=2))
    jira = StatusJira(status="Ready for Release", moves=[ENTER])
    assert await integ_waits.close_left_testing(db, jira=jira, now=T0 + timedelta(hours=3)) == []
    assert jira.status_calls == 0
    s = await integ_waits.summary(db, now=T0 + timedelta(hours=3))
    assert s["rows"][0]["seen_at"] and s["rows"][0]["closed_reason"] is None
    assert s["hours_median_closed"] == s["rows"][0]["hours"] and s["waits_left_testing"] == 0


@pytest.mark.asyncio
async def test_a_stranded_legacy_wait_heals_on_the_next_watcher_pass(db, monkeypatch):
    """A record written before n59 (no closed_reason, no status_checked_at,
    like SK-3382's) is closed by the watcher's own sweep, not by hand."""
    monkeypatch.setattr(settings, "auto_post_on_queue", False)
    monkeypatch.setattr(settings, "uat_auto_queue", False)
    entered = datetime(2026, 12, 16, 16, 0, 22, tzinfo=timezone.utc)
    await db[integ_waits.COLLECTION].insert_one({
        "ticket_key": "SK-3382", "entered_at": entered, "entered_source": "jira",
        "first_seen_at": entered, "created_at": entered, "updated_at": entered, "blind": [],
        "wrong_builds": [],
        "waits": [{"repo": "skyslope/agent-coach", "env": "integ-west (agent-coach-api)",
                   "started_at": entered, "start_source": "entered", "missing_at": entered,
                   "last_missing_at": entered, "missing_source": "build_check", "cause": "missing",
                   "checks": 1, "seen_at": None, "seen_source": None, "seen_detail": None}]})
    moves = AsyncMock(return_value={"status": "Ready for Release", "moves": [
        _mv("2026-12-16T08:00:22.000-0800", "Ready for Test", "In Testing"),
        _mv("2026-12-16T08:58:00.000-0800", "In Testing", "Ready for Release")]})
    with patch.object(queue_watcher.JiraClient, "search_keys_entered_status", AsyncMock(return_value=[])), \
         patch.object(queue_watcher.JiraClient, "status_moves", moves):
        await queue_watcher.sweep_auto_post(projects=["SK"])
    s = await integ_waits.summary(db, now=datetime(2026, 12, 21, 18, tzinfo=timezone.utc))
    row = s["rows"][0]
    assert not row["open"] and row["closed_reason"] == "left_testing"
    assert row["closed_at"] == datetime(2026, 12, 16, 16, 58, tzinfo=timezone.utc)
    assert row["hours"] == pytest.approx(0.96, abs=0.01) and s["open_waits"] == 0


@pytest.mark.asyncio
async def test_a_dry_run_sweep_reads_and_closes_nothing(db, monkeypatch):
    monkeypatch.setattr(settings, "auto_post_on_queue", False)
    await _open_wait(db)
    moves = AsyncMock()
    with patch.object(queue_watcher.JiraClient, "search_keys_entered_status", AsyncMock(return_value=[])), \
         patch.object(queue_watcher.JiraClient, "status_moves", moves):
        await queue_watcher.sweep_auto_post(projects=["SK"], dry_run=True)
    moves.assert_not_called()
