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
