"""One rule for which live plan counts for a ticket (SK-3416 / SK-3417, 2026-12-11).

Three plans were stored for two tickets: group plan 901 hosted on SK-3416
covering both, then each ticket's own plan, 902 and 903. ``/live-plan``
returned every live plan so ``fetch-plan.sh`` stopped to ask, while UAT runs
picked the own plan first. A member with no own plan counted zero results,
the own plan 902 was saved as v2 of the group plan, and a lookup 39 s before
901 posted said "no live plan", which cost two needless regenerations.

The rule: the ticket's own live plan; else a group plan it hosts; else one it
is a member of. Generated-but-unposted or still-generating is "pending".
"""

from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest

from src.app import main
from src.app.db import crud
from src.app.db.base import utcnow
from src.app.db.models.plan import PlanFormat
from src.app.db.models.run import RunStatus, RunType
from src.app.repositories import (
    plan_repository,
    run_repository,
    test_plan_progress_repository,
    user_repository,
)
from src.app.services import escaped_bugs, live_plan, results_slack, run_tracker, uat_runs
from src.app.services import progress_key as pk
from src.app.services.uat_runs import RunRefused

from .test_uat_runs import BODY, db  # noqa: F401  (db is a fixture)

pytestmark = pytest.mark.asyncio

HOST, MEMBER = "SK-3416", "SK-3417"


async def _plan(db, *, keys, host=None, trigger="watcher", posted=True, body=BODY,
                version=1, posted_at=None):
    user = await user_repository.get_or_create_by_email(db, email="service@example.com")
    run = await run_repository.create(
        db, user_id=user.id, run_type=RunType.test_plan, ticket_keys=list(keys),
        model="claude-opus-5", llm_provider="claude", status=RunStatus.ok,
        trigger=trigger, batch_host_key=host,
    )
    run.latency_ms = 1000
    await crud.save(db, run)
    plan = await plan_repository.save_with_cases(
        db, run_id=run.id, format=PlanFormat.json, body=json.dumps(body), cases=[]
    )
    plan.version = version
    if posted:
        plan.jira_comment_id = f"c{plan.id}"
        plan.posted_at = posted_at or utcnow()
    await crud.save(db, plan)
    return run, plan


async def _incident(db):
    """901 (group, hosted on SK-3416), then 902 and 903 (each ticket's own)."""
    t = utcnow()
    _, g = await _plan(db, keys=[HOST, MEMBER], host=HOST, posted_at=t - timedelta(minutes=30))
    _, own_host = await _plan(db, keys=[HOST], trigger="ui", posted_at=t - timedelta(minutes=20))
    _, own_member = await _plan(db, keys=[MEMBER], trigger="ui", posted_at=t - timedelta(minutes=10))
    return g, own_host, own_member


# --- the rule ----------------------------------------------------------------


async def test_901_902_903_each_ticket_counts_its_own_plan(db):
    g, own_host, own_member = await _incident(db)
    host = await live_plan.resolve(db, HOST)
    member = await live_plan.resolve(db, MEMBER)
    assert (host.counted.plan.id, host.counted.role) == (own_host.id, "own")
    assert (member.counted.plan.id, member.counted.role) == (own_member.id, "own")
    # The group plan stays listed, as context, after the counted one.
    assert [(lp.plan.id, lp.role) for lp in host.live] == [(own_host.id, "own"), (g.id, "group_host")]
    assert [(lp.plan.id, lp.role) for lp in member.live] == [(own_member.id, "own"), (g.id, "group_member")]
    assert host.ambiguous == [] and member.ambiguous == []


async def test_resolve_live_plan_unpacks_to_run_plan_role(db):
    _, own_host, _ = await _incident(db)
    run, plan, role = await live_plan.resolve_live_plan(db, HOST.lower())
    assert (plan.id, role, run.ticket_keys) == (own_host.id, "own", [HOST])


async def test_member_only_reads_the_group_plan(db):
    _, g = await _plan(db, keys=[HOST, MEMBER], host=HOST)
    assert (await live_plan.resolve_live_plan(db, HOST))[1:] == (g, "group_host")
    found = await live_plan.resolve_live_plan(db, MEMBER)
    assert (found.plan.id, found.role, found.host_key) == (g.id, "group_member", HOST)


async def test_a_host_tier_beats_a_member_tier(db):
    _, hosted = await _plan(db, keys=["SK-1", "SK-2"], host="SK-1")
    await _plan(db, keys=["SK-3", "SK-1"], host="SK-3")
    found = await live_plan.resolve_live_plan(db, "SK-1")
    assert (found.plan.id, found.role) == (hosted.id, "group_host")


async def test_two_groups_hosted_elsewhere_are_ambiguous_and_nothing_counts(db):
    _, a = await _plan(db, keys=["SK-1", "SK-9"], host="SK-1")
    _, b = await _plan(db, keys=["SK-2", "SK-9"], host="SK-2")
    res = await live_plan.resolve(db, "SK-9")
    assert res.counted is None
    assert sorted(lp.plan.id for lp in res.ambiguous) == sorted([a.id, b.id])


# --- /live-plan --------------------------------------------------------------


@pytest.fixture
def api(db):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test")


async def test_live_plan_route_names_the_counted_plan_and_lists_the_rest(db, api, monkeypatch):
    from src.app import runs_routes

    monkeypatch.setattr(runs_routes, "get_db", lambda: db)
    g, own_host, own_member = await _incident(db)
    body = (await api.get(f"/tickets/{MEMBER}/live-plan")).json()
    assert body["counted_plan_id"] == own_member.id
    assert body["counted_role"] == "own"
    assert body["ambiguous_plan_ids"] == [] and body["pending"] is None
    assert [(p["plan_id"], p["role"], p["counted"]) for p in body["live_plans"]] == [
        (own_member.id, "own", True), (g.id, "group_member", False)]
    assert body["live_plans"][1]["host_key"] == HOST
    assert body["live_plans"][0]["progress_key"].startswith(f"{MEMBER}:")


async def test_live_plan_route_for_a_member_only_counts_the_group_plan(db, api, monkeypatch):
    from src.app import runs_routes

    monkeypatch.setattr(runs_routes, "get_db", lambda: db)
    _, g = await _plan(db, keys=[HOST, MEMBER], host=HOST)
    body = (await api.get(f"/tickets/{MEMBER}/live-plan")).json()
    assert (body["counted_plan_id"], body["counted_role"]) == (g.id, "group_member")


# --- pending (B) -------------------------------------------------------------


async def test_a_group_plan_saved_but_not_posted_is_pending_not_no_plan(db, api, monkeypatch):
    """The 15:59:47Z lookup: 901 saved at 15:59:11, posted 39 s later."""
    from src.app import runs_routes

    monkeypatch.setattr(runs_routes, "get_db", lambda: db)
    _, g = await _plan(db, keys=[HOST, MEMBER], host=HOST, posted=False)
    for key in (HOST, MEMBER):
        body = (await api.get(f"/tickets/{key}/live-plan")).json()
        assert body["live_plans"] == [] and body["counted_plan_id"] is None
        assert body["pending"]["state"] == "generated_not_posted"
        assert body["pending"]["plan_id"] == g.id
        assert "not posted to Jira yet" in body["pending"]["message"]


async def test_a_watcher_lease_on_the_ticket_is_generating(db):
    now = utcnow()
    await db[live_plan.WATCHER_PLAN_CLAIMS].insert_one(
        {"_id": MEMBER, "owner": "w1", "claimed_at": now, "expires_at": now + timedelta(minutes=60)})
    pending = await live_plan.pending_plan(db, MEMBER)
    assert pending["state"] == "generating"


async def test_a_cooldown_lease_is_not_generating(db):
    """A released lease keeps only a retry deadline and no owner."""
    await db[live_plan.WATCHER_PLAN_CLAIMS].insert_one(
        {"_id": MEMBER, "expires_at": utcnow() + timedelta(hours=2)})
    assert await live_plan.pending_plan(db, MEMBER) is None


async def test_a_run_started_and_not_finished_is_generating_until_the_window_ends(db):
    user = await user_repository.get_or_create_by_email(db, email="service@example.com")
    run = await run_repository.create(
        db, user_id=user.id, run_type=RunType.test_plan, ticket_keys=[MEMBER],
        model="claude-opus-5", llm_provider="claude", status=RunStatus.ok)
    pending = await live_plan.pending_plan(db, MEMBER)
    assert (pending["state"], pending["run_id"]) == ("generating", run.id)
    run.created_at = utcnow() - live_plan.GENERATION_WINDOW - timedelta(minutes=1)
    await crud.save(db, run)
    assert await live_plan.pending_plan(db, MEMBER) is None


async def test_nothing_anywhere_is_no_plan(db):
    res = await live_plan.resolve(db, MEMBER, with_pending=True)
    assert res.counted is None and res.pending is None and res.live == []


async def test_an_unposted_own_plan_is_reported_beside_a_counted_group_plan(db):
    _, g = await _plan(db, keys=[HOST, MEMBER], host=HOST, posted_at=utcnow() - timedelta(minutes=5))
    _, own = await _plan(db, keys=[MEMBER], trigger="ui", posted=False)
    res = await live_plan.resolve(db, MEMBER, with_pending=True)
    assert res.counted.plan.id == g.id
    assert (res.pending["plan_id"], res.pending["role"]) == (own.id, "own")


async def test_an_older_unposted_regeneration_never_outranks_a_live_own_plan(db):
    await _plan(db, keys=[MEMBER], trigger="ui", posted=False)
    _, live = await _plan(db, keys=[MEMBER], trigger="ui")
    res = await live_plan.resolve(db, MEMBER, with_pending=True)
    assert res.counted.plan.id == live.id and res.pending is None


async def test_a_refused_run_says_a_plan_is_on_its_way(db):
    await _plan(db, keys=[MEMBER], trigger="ui", posted=False)
    with pytest.raises(RunRefused) as e:
        await uat_runs.queue_run(db, ticket_key=MEMBER)
    assert e.value.code == "waiting_for_plan_post"
    assert "not posted to Jira yet" in e.value.message


# --- version chain (C) -------------------------------------------------------


async def _generate(db, monkeypatch, keys, host=None):
    monkeypatch.setattr(run_tracker, "get_db", lambda: db)
    ctx = await run_tracker.start_run(run_type=RunType.test_plan, ticket_keys=keys,
                                      model="claude-opus-5", llm_provider="anthropic",
                                      batch_host_key=host)
    return await run_tracker.complete_with_plan(
        ctx, plan_body=json.dumps(BODY), plan_format=PlanFormat.json, cases=[])


async def test_a_group_plan_is_not_v1_of_a_members_or_hosts_own_plan(db, monkeypatch):
    group = await _generate(db, monkeypatch, [HOST, MEMBER], host=HOST)
    host_own = await _generate(db, monkeypatch, [HOST])
    member_own = await _generate(db, monkeypatch, [MEMBER])
    assert group["version"] == 1
    assert host_own["version"] == 1 and member_own["version"] == 1
    for saved in (host_own, member_own):
        plan = (await plan_repository.get_plan_with_cases(db, plan_id=saved["plan_id"]))[0]
        assert plan.previous_plan_id is None


async def test_own_regenerations_still_chain_past_a_group_plan(db, monkeypatch):
    v1 = await _generate(db, monkeypatch, [MEMBER])
    await _generate(db, monkeypatch, [HOST, MEMBER], host=HOST)
    v2 = await _generate(db, monkeypatch, [MEMBER])
    plan = (await plan_repository.get_plan_with_cases(db, plan_id=v2["plan_id"]))[0]
    assert (plan.version, plan.previous_plan_id) == (2, v1["plan_id"])


# --- member reads group (D) --------------------------------------------------


async def _mark(db, run, plan, ids):
    key = pk.build_progress_key(list(run.ticket_keys), plan.body)
    await test_plan_progress_repository.record_marks(
        db, progress_key=key, plan_id=plan.id, add=ids,
        actor={"kind": "human", "name": "Ram"}, source="test")


async def test_a_member_with_no_own_plan_counts_the_group_marks(db):
    run, g = await _plan(db, keys=[HOST, MEMBER], host=HOST)
    await _mark(db, run, g, ["happy_path:0", "edge_cases:0"])
    for key in (HOST, MEMBER):
        counts, effective, plan_id = await results_slack.checklist_counts(db, key)
        assert plan_id == g.id
        assert counts["passed"] == 2 and len(effective) == 2


async def test_a_members_own_plan_wins_over_the_group_marks(db):
    run, g = await _plan(db, keys=[HOST, MEMBER], host=HOST, posted_at=utcnow() - timedelta(minutes=5))
    await _mark(db, run, g, ["happy_path:0"])
    _, own = await _plan(db, keys=[MEMBER], trigger="ui")
    counts, _, plan_id = await results_slack.checklist_counts(db, MEMBER)
    assert plan_id == own.id and counts["passed"] == 0


async def test_escaped_bugs_reads_the_group_plan_for_a_member(db):
    run, g = await _plan(db, keys=[HOST, MEMBER], host=HOST)
    await _mark(db, run, g, ["happy_path:0"])
    found_run, found_plan, source = await escaped_bugs.plan_for_ticket(db, MEMBER)
    assert (found_plan.id, source) == (g.id, "live")
    states = await escaped_bugs.case_states(db, found_run, found_plan)
    assert states == {"happy_path:0": "passed"}


# --- runs keep their own rule -------------------------------------------------


async def test_runs_still_go_to_the_host_and_never_to_a_member(db):
    _, g = await _plan(db, keys=[HOST, MEMBER], host=HOST)
    assert (await uat_runs._live_run_plan(db, HOST)).plan.id == g.id
    assert await uat_runs._live_run_plan(db, MEMBER) is None
    with pytest.raises(RunRefused) as e:
        await uat_runs.queue_run(db, ticket_key=MEMBER)
    assert e.value.code == "covered_by_group"


async def test_in_the_incident_each_ticket_runs_its_own_plan(db):
    _, own_host, own_member = await _incident(db)
    assert (await uat_runs._live_run_plan(db, HOST)).plan.id == own_host.id
    assert (await uat_runs._live_run_plan(db, MEMBER)).plan.id == own_member.id


async def test_two_live_marks_in_one_slot_count_the_newer_post(db):
    """A stale mark (the older post not cleared) is not ambiguity."""
    await _plan(db, keys=[MEMBER], trigger="ui", posted_at=utcnow() - timedelta(hours=1))
    _, newer = await _plan(db, keys=[MEMBER], trigger="ui")
    res = await live_plan.resolve(db, MEMBER)
    assert res.counted.plan.id == newer.id and res.ambiguous == []
