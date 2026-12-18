"""n31 auto-intake: gates, idempotency and Jira failures, on a fake Jira."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from mongomock_motor import AsyncMongoMockClient

from src.app.config import settings
from src.app.db.base import utcnow
from src.app.jira_client import JiraConnectionError
from src.app.models import PullRequest
from src.app.repositories import ticket_hold_repository
from src.app.services import auto_intake, live_plan, plan_service

pytestmark = pytest.mark.asyncio

QUEUE = "Ready to Test"
TARGET = "In Testing"
RAM = "acct-ram"
DEV = "acct-dev"


def _pr(n, *, status="MERGED", branch=None, repo="org/app"):
    return PullRequest(
        title=f"{branch or 'SK-1'} change", status=status,
        url=f"https://github.com/{repo}/pull/{n}", source_branch=branch or "SK-1-change",
        destination_branch="dev", repository=repo)


class FakeJira:
    """Just enough Jira: status, assignee with history, PRs, transitions."""

    def __init__(self):
        self.tickets: dict[str, dict] = {}
        self.transitions_made: list[tuple[str, str]] = []
        self.assigned: list[tuple[str, str]] = []
        self.fail_transition: Exception | None = None
        self.fail_assign: Exception | None = None
        self.fail_snapshot: Exception | None = None
        self.snapshots = 0
        # Called after the n-th snapshot, to let a "person" act mid-sweep.
        self.after_snapshot = None

    def add(self, key, *, prs=None, assignee=DEV, changes=None, status=QUEUE,
            unavailable=False, transitions=None, issue_type="Story", description=None,
            comments=None, text_error=None, summary="A ticket", labels=None,
            entered_by=None, prior_assignee=None):
        self.tickets[key] = {
            "entered_by": entered_by, "prior_assignee": prior_assignee,
            "summary": summary, "labels": labels or [],
            "status": status, "assignee": assignee, "changes": changes or [],
            "issue_type": issue_type, "description": description,
            "comments": comments or [], "text_error": text_error,
            "prs": prs if prs is not None else [_pr(1, branch=f"{key}-x")],
            "unavailable": unavailable,
            "transitions": transitions if transitions is not None else [
                {"id": "31", "name": "Start testing", "to": {"name": TARGET}},
                {"id": "41", "name": "Back", "to": {"name": "In Progress"}},
            ],
        }

    async def search_project_issues(self, project, status):
        return [SimpleNamespace(key=k) for k, t in self.tickets.items() if t["status"] == status]

    async def intake_snapshot(self, key, status_name):
        self.snapshots += 1
        if self.fail_snapshot:
            raise self.fail_snapshot
        t = self.tickets[key]
        snap = {
            "issue_id": f"id-{key}", "issue_type": t["issue_type"],
            "status": t["status"], "status_category": "indeterminate",
            "assignee_account_id": t["assignee"], "assignee_name": t["assignee"],
            "entered_at": "2026-12-16T10:00:00.000-0800",
            "entered_by": t["entered_by"], "entered_by_account_id": t["entered_by"],
            "prior_assignee_account_id": t["prior_assignee"],
            "assignee_changes": list(t["changes"]),
        }
        if self.after_snapshot:
            self.after_snapshot(self, key, self.snapshots)
        return snap

    async def get_issue_pull_requests(self, issue_id, key):
        t = self.tickets[key]
        return list(t["prs"]), t["unavailable"]

    async def get_text_linked_pr_urls(self, key):
        from src.app.pr_links import pr_urls_in

        t = self.tickets[key]
        self.text_reads = getattr(self, "text_reads", 0) + 1
        if t["text_error"]:
            raise t["text_error"]
        return pr_urls_in(t["description"], [{"body": c} for c in t["comments"]])

    async def get_doc_only_links(self, key):
        from src.app.doc_deliverable import doc_only_links

        t = self.tickets[key]
        self.doc_reads = getattr(self, "doc_reads", 0) + 1
        return doc_only_links(issue_type=t["issue_type"], summary=t["summary"],
                              labels=t["labels"],
                              texts=[t["description"], [{"body": c} for c in t["comments"]]])

    async def list_transitions(self, key):
        return self.tickets[key]["transitions"]

    async def transition_issue(self, key, transition_id):
        if self.fail_transition:
            raise self.fail_transition
        t = self.tickets[key]
        to = next(x["to"]["name"] for x in t["transitions"] if x["id"] == transition_id)
        t["status"] = to
        self.transitions_made.append((key, transition_id))

    async def assign_issue(self, key, account_id):
        if self.fail_assign:
            raise self.fail_assign
        self.tickets[key]["assignee"] = account_id
        self.assigned.append((key, account_id))

    async def get_issue_status(self, key):
        return self.tickets[key]["status"]

    async def get_my_account_id(self):
        return RAM


@pytest_asyncio.fixture
async def env(monkeypatch):
    client = AsyncMongoMockClient(tz_aware=True)
    db = client[f"test_intake_{uuid4().hex}"]
    monkeypatch.setattr(auto_intake, "get_db", lambda: db)
    monkeypatch.setattr(settings, "watch_auto_intake_enabled", True)
    monkeypatch.setattr(settings, "watch_auto_intake_assignee_account_id", RAM)
    monkeypatch.setattr(settings, "watch_auto_intake_max_per_cycle", 2)
    monkeypatch.setattr(settings, "watch_auto_intake_max_load", 38.0)
    monkeypatch.setattr(settings, "watch_auto_intake_max_uat_backlog", 3)
    monkeypatch.setattr(settings, "watch_auto_intake_retry_minutes", 30)
    monkeypatch.setattr(settings, "watch_status", QUEUE)
    monkeypatch.setattr(settings, "auto_post_status", TARGET)
    monkeypatch.setattr(settings, "github_orgs", ["org"])
    monkeypatch.setattr(auto_intake, "mac_load", lambda: 2.0)

    # Every ticket has a counted plan unless a test says otherwise.
    plans: dict[str, object] = {}

    async def resolve(_db, key, *, with_pending=False):
        got = plans.get(key, "counted")
        if got == "counted":
            return SimpleNamespace(counted=object(), ambiguous=[], pending=None)
        if got == "ambiguous":
            two = [SimpleNamespace(plan=SimpleNamespace(id=7)), SimpleNamespace(plan=SimpleNamespace(id=8))]
            return SimpleNamespace(counted=None, ambiguous=two, pending=None)
        if got == "pending":
            return SimpleNamespace(counted=None, ambiguous=[],
                                   pending={"message": "plan 9 is not posted to Jira yet"})
        return SimpleNamespace(counted=None, ambiguous=[], pending=None)

    monkeypatch.setattr(live_plan, "resolve", resolve)

    # Ticket match from the branch alone (no GitHub commit reads).
    async def annotate(dev, keys):
        from src.app.build_targets import match_ticket_reason

        for pr in dev["pull_requests"]:
            pr["ticket_match"], _ = match_ticket_reason(pr, keys, [])
    monkeypatch.setattr(plan_service, "_annotate_ticket_match", annotate)

    github = SimpleNamespace(fetch_pr_metadata=AsyncMock(return_value={"state": "open"}))
    monkeypatch.setattr("src.app.github_client.GitHubClient", lambda: github)

    jira = FakeJira()
    try:
        yield SimpleNamespace(db=db, jira=jira, plans=plans, github=github)
    finally:
        client.close()


async def _sweep(env, **kw):
    return await auto_intake.sweep(projects=["SK"], jira=env.jira, **kw)


def _by_key(result):
    return {o.ticket_key: o for o in result.outcomes}


# ---------------------------------------------------------------------------
# Sweep-wide gates
# ---------------------------------------------------------------------------

async def test_disabled_does_nothing(env, monkeypatch):
    monkeypatch.setattr(settings, "watch_auto_intake_enabled", False)
    env.jira.add("SK-1")
    result = await _sweep(env)
    assert result.paused == auto_intake.SKIP_DISABLED
    assert result.outcomes == [] and env.jira.snapshots == 0


async def test_no_assignee_does_nothing(env, monkeypatch):
    monkeypatch.setattr(settings, "watch_auto_intake_assignee_account_id", "")
    env.jira.add("SK-1")
    result = await _sweep(env)
    assert result.paused == auto_intake.SKIP_NO_ASSIGNEE
    assert env.jira.transitions_made == []


async def test_busy_mac_pauses_and_says_why(env, monkeypatch):
    monkeypatch.setattr(auto_intake, "mac_load", lambda: 41.5)
    env.jira.add("SK-1")
    result = await _sweep(env)
    assert result.paused == auto_intake.SKIP_MAC_BUSY
    assert result.log_lines() == ["auto-intake skipped mac_busy (1-minute load 41.5 >= 38)"]
    assert env.jira.transitions_made == []


async def test_full_uat_backlog_pauses(env):
    await env.db["uat_runs"].insert_many(
        [{"status": "queued"}, {"status": "running"}, {"status": "waiting_for_build"},
         {"status": "finished"}])
    env.jira.add("SK-1")
    result = await _sweep(env)
    assert result.paused == auto_intake.SKIP_UAT_BACKLOG
    assert "3 UAT runs" in result.paused_detail
    assert env.jira.transitions_made == []


# ---------------------------------------------------------------------------
# The move
# ---------------------------------------------------------------------------

async def test_ready_ticket_is_moved_by_transition_name_and_assigned(env):
    env.jira.add("SK-1")
    result = await _sweep(env)
    out = _by_key(result)["SK-1"]
    assert out.action == auto_intake.MOVED
    assert env.jira.transitions_made == [("SK-1", "31")]
    assert env.jira.assigned == [("SK-1", RAM)]
    assert env.jira.tickets["SK-1"]["status"] == TARGET
    assert out.log_line() == "auto-intake SK-1: moved (to In Testing, assigned)"
    events = await env.db[auto_intake.EVENTS].find({}).to_list(None)
    assert [(e["ticket_key"], e["action"]) for e in events] == [("SK-1", "moved")]
    # The lease is gone, not left as a cooldown.
    assert await env.db[auto_intake.CLAIMS].count_documents({}) == 0


async def test_already_assigned_to_ram_is_not_reassigned(env):
    env.jira.add("SK-1", assignee=RAM)
    await _sweep(env)
    assert env.jira.transitions_made == [("SK-1", "31")]
    assert env.jira.assigned == []


async def test_dry_run_lists_and_writes_nothing(env, monkeypatch):
    monkeypatch.setattr(settings, "watch_auto_intake_enabled", False)
    monkeypatch.setattr(settings, "watch_auto_intake_assignee_account_id", "")
    env.jira.add("SK-1")
    env.jira.add("SK-2", prs=[_pr(2, status="OPEN", branch="SK-2-x")])
    result = await _sweep(env, dry_run=True)
    outs = _by_key(result)
    assert outs["SK-1"].action == auto_intake.WOULD_MOVE
    assert outs["SK-2"].reason == auto_intake.SKIP_PR_OPEN
    assert "token's own account" in result.note
    assert env.jira.transitions_made == [] and env.jira.assigned == []
    for coll in (auto_intake.EVENTS, auto_intake.OUTCOMES, auto_intake.CLAIMS):
        assert await env.db[coll].count_documents({}) == 0


async def test_cap_per_sweep(env):
    for k in ("SK-1", "SK-2", "SK-3"):
        env.jira.add(k)
    result = await _sweep(env)
    outs = _by_key(result)
    assert [outs[k].action for k in ("SK-1", "SK-2")] == ["moved", "moved"]
    assert outs["SK-3"].reason == auto_intake.SKIP_CAP_REACHED
    assert env.jira.tickets["SK-3"]["status"] == QUEUE


# ---------------------------------------------------------------------------
# Plan gate
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("state,reason", [
    ("none", auto_intake.SKIP_NO_PLAN),
    ("pending", auto_intake.SKIP_PLAN_PENDING),
    ("ambiguous", auto_intake.SKIP_PLAN_AMBIGUOUS),
])
async def test_no_counted_plan_waits(env, state, reason):
    env.jira.add("SK-1")
    env.plans["SK-1"] = state
    out = _by_key(await _sweep(env))["SK-1"]
    assert (out.action, out.reason) == ("skipped", reason)
    assert env.jira.transitions_made == []


async def test_on_hold_waits(env, monkeypatch):
    held = AsyncMock(side_effect=lambda db, *, ticket_key: object() if ticket_key == "SK-1" else None)
    monkeypatch.setattr(ticket_hold_repository, "get_hold", held)
    env.jira.add("SK-1")
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.reason == auto_intake.SKIP_ON_HOLD


# ---------------------------------------------------------------------------
# PR gate
# ---------------------------------------------------------------------------

async def test_open_own_pr_waits(env):
    env.jira.add("SK-1", prs=[_pr(1, branch="SK-1-a"), _pr(2, status="OPEN", branch="SK-1-b")])
    out = _by_key(await _sweep(env))["SK-1"]
    assert (out.reason, out.detail) == (auto_intake.SKIP_PR_OPEN, "org/app#2")


async def test_open_pr_of_another_ticket_does_not_block(env):
    """Own-PRs rule: once a PR is tagged with the key, other-key PRs are set aside."""
    env.jira.add("SK-1", prs=[_pr(1, branch="SK-1-a"), _pr(2, status="OPEN", branch="SK-9-b")])
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.action == auto_intake.MOVED


async def test_other_key_only_ticket_keeps_its_prs(env):
    env.jira.add("SK-1", prs=[_pr(1, branch="SK-9-a"), _pr(2, status="OPEN", branch="SK-9-b")])
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.reason == auto_intake.SKIP_PR_OPEN


async def test_jira_mirror_lag_is_settled_by_github(env):
    env.jira.add("SK-1", prs=[_pr(1, status="OPEN", branch="SK-1-a")])
    env.github.fetch_pr_metadata.return_value = {"state": "closed", "merged_at": "2026-12-16T18:00:00Z"}
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.action == auto_intake.MOVED


async def test_unreadable_pr_state_waits(env):
    env.jira.add("SK-1", prs=[_pr(1, status="OPEN", branch="SK-1-a")])
    env.github.fetch_pr_metadata.return_value = None
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.reason == auto_intake.SKIP_PR_UNKNOWN


async def test_declined_prs_ignored_but_one_must_merge(env):
    env.jira.add("SK-1", prs=[_pr(1, branch="SK-1-a"), _pr(2, status="DECLINED", branch="SK-1-b")])
    env.jira.add("SK-2", prs=[_pr(3, status="DECLINED", branch="SK-2-a")])
    env.jira.add("SK-3", prs=[])
    outs = _by_key(await _sweep(env))
    assert outs["SK-1"].action == auto_intake.MOVED
    assert outs["SK-2"].reason == auto_intake.SKIP_NO_PR
    assert outs["SK-3"].reason == auto_intake.SKIP_NO_PR


async def test_dev_panel_down_is_not_no_pr(env):
    env.jira.add("SK-1", prs=[], unavailable=True)
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.reason == auto_intake.SKIP_PRS_UNREADABLE


# ---------------------------------------------------------------------------
# Race safety and idempotency
# ---------------------------------------------------------------------------

async def test_someone_else_took_it(env):
    env.jira.add("SK-1", assignee="acct-other", changes=[
        {"at": "2026-12-16T11:00", "to_account_id": "acct-other", "to_name": "Megan", "by": "Megan"}])
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.reason == auto_intake.SKIP_TAKEN
    assert "Megan" in out.detail
    assert env.jira.transitions_made == [] and env.jira.assigned == []


def _chg(to, by, at="2026-12-16T10:00:01.000-0800", frm=None):
    return {"at": at, "from_account_id": frm, "to_account_id": to, "to_name": to,
            "by": by, "by_account_id": by}


async def test_dev_self_assign_at_handoff_is_not_a_claim(env):
    """n58, SK-3488: the dev moves it to Ready to Test, then assigns it to
    themselves in a separate entry a second later. Intake takes it."""
    env.jira.add("SK-1", assignee=DEV, entered_by=DEV,
                 changes=[_chg(DEV, DEV)])
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.action == auto_intake.MOVED
    assert env.jira.assigned == [("SK-1", RAM)]


@pytest.mark.parametrize("snap,taken", [
    # Same entry as the move: not a change at all, so no claim.
    ({"assignee_account_id": DEV, "entered_by_account_id": DEV,
      "assignee_changes": []}, False),
    # Separate entry, within a second, by the mover, to themselves.
    ({"assignee_account_id": DEV, "entered_by_account_id": DEV,
      "assignee_changes": [_chg(DEV, DEV)]}, False),
    # Five minutes later, still the mover to themselves: decided handoff (no window).
    ({"assignee_account_id": DEV, "entered_by_account_id": DEV,
      "assignee_changes": [_chg(DEV, DEV, at="2026-12-16T10:05:00.000-0800")]}, False),
    # A lead moved it in and handed it back to the In Progress assignee.
    ({"assignee_account_id": DEV, "entered_by_account_id": "acct-lead",
      "prior_assignee_account_id": DEV,
      "assignee_changes": [_chg(DEV, "acct-lead", frm=None)]}, False),
    # The mover fiddled (to QA and back to themselves): still only the mover.
    ({"assignee_account_id": DEV, "entered_by_account_id": DEV,
      "assignee_changes": [_chg("acct-megan", DEV), _chg(DEV, DEV)]}, False),
    # Third party claims it.
    ({"assignee_account_id": "acct-megan", "entered_by_account_id": DEV,
      "assignee_changes": [_chg("acct-megan", "acct-megan")]}, True),
    # Third party assigns it to the dev: someone else touched it, so a claim.
    ({"assignee_account_id": DEV, "entered_by_account_id": DEV,
      "assignee_changes": [_chg(DEV, "acct-megan")]}, True),
    # Dev self-assigns, then someone else re-assigns it to themselves.
    ({"assignee_account_id": "acct-megan", "entered_by_account_id": DEV,
      "assignee_changes": [_chg(DEV, DEV), _chg("acct-megan", "acct-megan")]}, True),
    # The dev hands it to another QA person.
    ({"assignee_account_id": "acct-megan", "entered_by_account_id": DEV,
      "assignee_changes": [_chg("acct-megan", DEV)]}, True),
    # The prior assignee (a QA it bounced from) is not the mover: a claim.
    ({"assignee_account_id": "acct-megan", "entered_by_account_id": DEV,
      "prior_assignee_account_id": "acct-megan",
      "assignee_changes": [_chg("acct-megan", "acct-megan")]}, True),
    # Unknown mover (old snapshot shape): no exemption.
    ({"assignee_account_id": DEV, "assignee_changes": [_chg(DEV, DEV)]}, True),
])
async def test_taken_by_dev_handoff_vs_claim(snap, taken):
    assert (auto_intake._taken_by(snap, RAM) is not None) is taken


async def test_status_changed_just_before_the_move(env):
    """The re-read right before the transition sees a person's move."""
    env.jira.add("SK-1")

    def person_moves(jira, key, n):
        if n == 1:  # after the checks' read, before the move's read
            jira.tickets[key]["status"] = TARGET
            jira.tickets[key]["assignee"] = "acct-megan"
    env.jira.after_snapshot = person_moves
    out = _by_key(await _sweep(env))["SK-1"]
    assert (out.action, out.reason) == ("skipped", auto_intake.SKIP_NOT_IN_QUEUE)
    assert env.jira.transitions_made == [] and env.jira.assigned == []


async def test_live_lease_means_another_sweep_has_it(env):
    env.jira.add("SK-1")
    await env.db[auto_intake.CLAIMS].insert_one(
        {"_id": "SK-1", "owner": "auto-intake-other", "expires_at": utcnow() + timedelta(minutes=4)})
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.reason == auto_intake.SKIP_IN_PROGRESS
    assert env.jira.transitions_made == []


async def test_second_sweep_does_not_move_again(env):
    env.jira.add("SK-1")
    await _sweep(env)
    again = await _sweep(env)
    assert again.outcomes == []
    assert env.jira.transitions_made == [("SK-1", "31")]


async def test_repeated_skip_records_one_event(env):
    env.jira.add("SK-1")
    env.plans["SK-1"] = "none"
    await _sweep(env)
    await _sweep(env)
    assert await env.db[auto_intake.EVENTS].count_documents({}) == 1
    env.plans["SK-1"] = "pending"
    await _sweep(env)
    assert await env.db[auto_intake.EVENTS].count_documents({}) == 2


# ---------------------------------------------------------------------------
# Jira failures
# ---------------------------------------------------------------------------

async def test_jira_error_on_transition_is_an_error_not_a_fact(env):
    env.jira.add("SK-1")
    env.jira.fail_transition = JiraConnectionError("Failed to reach Jira: timed out")
    out = _by_key(await _sweep(env))["SK-1"]
    assert (out.action, out.reason) == ("failed", auto_intake.FAIL_JIRA_ERROR)
    assert out.detail.startswith("Jira call failed, retrying in 30 min: JiraConnectionError")
    assert env.jira.tickets["SK-1"]["status"] == QUEUE
    event = await env.db[auto_intake.EVENTS].find_one({})
    assert event["action"] == "failed" and event["reason"] == "jira_error"

    # The next sweep waits out the cooldown instead of hammering Jira.
    env.jira.fail_transition = None
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.reason == auto_intake.SKIP_RETRY_LATER
    assert env.jira.transitions_made == []

    # After the cooldown it is tried again.
    await env.db[auto_intake.CLAIMS].update_one(
        {"_id": "SK-1"}, {"$set": {"expires_at": utcnow() - timedelta(seconds=1)}})
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.action == auto_intake.MOVED


async def test_jira_error_while_checking_retries_next_sweep(env):
    env.jira.add("SK-1")
    env.jira.fail_snapshot = JiraConnectionError("Failed to reach Jira: 503")
    out = _by_key(await _sweep(env))["SK-1"]
    assert (out.action, out.reason) == ("failed", auto_intake.FAIL_CHECK)
    assert out.detail.startswith("could not check:")
    assert await env.db[auto_intake.CLAIMS].count_documents({}) == 0


async def test_assign_failure_after_move_is_recorded(env):
    env.jira.add("SK-1")
    env.jira.fail_assign = JiraConnectionError("Failed to reach Jira: reset")
    out = _by_key(await _sweep(env))["SK-1"]
    assert (out.action, out.reason) == ("failed", auto_intake.FAIL_ASSIGN)
    assert "moved to In Testing" in out.detail


async def test_missing_transition_names_what_jira_offers(env):
    env.jira.add("SK-1", transitions=[{"id": "41", "name": "Back", "to": {"name": "In Progress"}}])
    out = _by_key(await _sweep(env))["SK-1"]
    assert (out.action, out.reason) == ("failed", auto_intake.FAIL_NO_TRANSITION)
    assert "In Progress" in out.detail
    assert env.jira.transitions_made == []


async def test_queue_read_failure_is_reported(env, monkeypatch):
    env.jira.search_project_issues = AsyncMock(side_effect=JiraConnectionError("down"))
    result = await _sweep(env)
    assert result.queue_error and "down" in result.queue_error
    assert result.outcomes == []


# ---------------------------------------------------------------------------
# Snapshot parsing
# ---------------------------------------------------------------------------

async def test_intake_snapshot_finds_assignee_changes_after_entry(monkeypatch):
    from src.app import jira_client

    payload = {
        "id": "10001",
        "fields": {"status": {"name": "Ready to Test", "statusCategory": {"key": "indeterminate"}},
                   "assignee": {"accountId": "acct-megan", "displayName": "Megan"}},
        "changelog": {"histories": [
            {"created": "2026-12-16T09:00:00.000-0800", "author": {"displayName": "Dev"},
             "items": [{"field": "status", "toString": "Ready to Test"},
                       {"field": "assignee", "to": "acct-dev", "toString": "Dev"}]},
            {"created": "2026-12-16T11:00:00.000-0800", "author": {"displayName": "Megan"},
             "items": [{"field": "assignee", "to": "acct-megan", "toString": "Megan"}]},
        ]},
    }

    class Resp:
        status_code = 200

        def json(self):
            return payload

        def raise_for_status(self):
            pass

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **kw):
            return Resp()

    monkeypatch.setattr(jira_client, "retrying_client", lambda **kw: Client())
    jira = jira_client.JiraClient.__new__(jira_client.JiraClient)
    jira.base_url = "https://example.atlassian.net"
    jira._headers = lambda: {}
    snap = await jira.intake_snapshot("SK-1", "Ready to Test")
    assert snap["issue_id"] == "10001" and snap["status"] == "Ready to Test"
    # The handoff's own assignment (same entry as the move) is not a change.
    assert [c["to_account_id"] for c in snap["assignee_changes"]] == ["acct-megan"]
    assert auto_intake._taken_by(snap, RAM).startswith("Megan assigned it to Megan")
    assert auto_intake._taken_by({**snap, "assignee_changes": []}, RAM) is None


async def test_intake_snapshot_sk3488_shape_is_a_handoff(monkeypatch):
    """The real SK-3488 changelog (2026-12-18): Kyle moves it to Ready To Test,
    then assigns it to himself in the next entry 0.7 s later."""
    from src.app import jira_client

    kyle = {"accountId": "acct-kyle", "displayName": "Kyle"}
    payload = {
        "id": "10002",
        "fields": {"status": {"name": "Ready To Test", "statusCategory": {"key": "indeterminate"}},
                   "assignee": kyle},
        "changelog": {"histories": [
            {"created": "2026-12-18T10:40:04.418-0800", "author": kyle,
             "items": [{"field": "status", "toString": "In Progress"}]},
            {"created": "2026-12-18T15:31:22.373-0800", "author": kyle,
             "items": [{"field": "status", "toString": "Ready To Test"}]},
            {"created": "2026-12-18T15:31:23.089-0800", "author": kyle,
             "items": [{"field": "assignee", "from": None, "to": "acct-kyle",
                        "toString": "Kyle"}]},
        ]},
    }

    class Resp:
        status_code = 200

        def json(self):
            return payload

        def raise_for_status(self):
            pass

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, *a, **kw):
            return Resp()

    monkeypatch.setattr(jira_client, "retrying_client", lambda **kw: Client())
    jira = jira_client.JiraClient.__new__(jira_client.JiraClient)
    jira.base_url = "https://example.atlassian.net"
    jira._headers = lambda: {}
    snap = await jira.intake_snapshot("SK-3488", "Ready To Test")
    assert snap["entered_by_account_id"] == "acct-kyle"
    assert snap["prior_assignee_account_id"] is None
    assert [c["by_account_id"] for c in snap["assignee_changes"]] == ["acct-kyle"]
    assert auto_intake._taken_by(snap, RAM) is None
    # The same shape with Megan's claim on top is still a claim.
    megan = {"at": "2026-12-18T15:40:00.000-0800", "from_account_id": "acct-kyle",
             "to_account_id": "acct-megan", "to_name": "Megan", "by": "Megan",
             "by_account_id": "acct-megan"}
    claimed = {**snap, "assignee_account_id": "acct-megan",
               "assignee_changes": snap["assignee_changes"] + [megan]}
    assert auto_intake._taken_by(claimed, RAM).startswith("Megan assigned it to Megan")


# ---------------------------------------------------------------------------
# n50: PRs pasted in the description or comments; Spikes
# ---------------------------------------------------------------------------

def _adf_comment(text, href=None):
    """A Jira comment body: a sentence, then the PR as a smart link (or a
    link mark on other text when ``href`` is given)."""
    node = ({"type": "text", "text": "this PR", "marks": [{"type": "link", "attrs": {"href": href}}]}
            if href else {"type": "inlineCard", "attrs": {"url": text}})
    return {"type": "doc", "version": 1, "content": [{"type": "paragraph", "content": [
        {"type": "text", "text": "Merged PR (live on integ & staging v0.1.0): "}, node]}]}


def _meta(state, merged=False, title="SK-1 change", ref="SK-1-x"):
    return {"state": state, "merged_at": "2026-12-01T00:00:00Z" if merged else None,
            "title": title, "head": {"ref": ref}}


def _metas(env, table):
    env.github.fetch_pr_metadata.side_effect = lambda url: table[url]


async def test_merged_pr_in_a_comment_passes(env):
    url = "https://github.com/org/mcp/pull/202"
    env.jira.add("SK-1", prs=[], comments=[_adf_comment(url)])
    _metas(env, {url: _meta("closed", merged=True)})
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.action == auto_intake.MOVED
    assert out.pr_source == auto_intake.PR_SOURCE_COMMENT
    assert "[PRs: comment]" in out.log_line()
    row = await env.db[auto_intake.EVENTS].find_one({"ticket_key": "SK-1"})
    assert row["pr_source"] == "comment"


async def test_link_mark_and_description_links_are_read_and_deduped(env):
    url = "https://github.com/org/mcp/pull/7"
    env.jira.add("SK-1", prs=[], description=f"Shipped in {url}/files.",
                 comments=[_adf_comment(None, href=url), _adf_comment(url.replace("/pull/", "/pulls/"))])
    _metas(env, {url: _meta("closed", merged=True)})
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.action == auto_intake.MOVED
    assert env.github.fetch_pr_metadata.await_count == 1


async def test_open_pr_in_a_comment_waits(env):
    url = "https://github.com/org/mcp/pull/203"
    env.jira.add("SK-1", prs=[], comments=[_adf_comment(url)])
    _metas(env, {url: _meta("open")})
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.reason == auto_intake.SKIP_PR_OPEN
    assert out.pr_source == auto_intake.PR_SOURCE_COMMENT
    assert env.jira.transitions_made == []


async def test_closed_unmerged_pr_in_a_comment_is_no_pr(env):
    url = "https://github.com/org/mcp/pull/204"
    env.jira.add("SK-1", prs=[], comments=[_adf_comment(url)])
    _metas(env, {url: _meta("closed")})
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.reason == auto_intake.SKIP_NO_PR
    assert env.jira.transitions_made == []


async def test_other_org_and_non_pr_urls_are_ignored(env):
    env.jira.add("SK-1", prs=[], description="see https://github.com/org/mcp/issues/5",
                 comments=[_adf_comment("https://github.com/upstream/lib/pull/9")])
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.reason == auto_intake.SKIP_NO_PR
    assert "description or comments" in out.detail
    env.github.fetch_pr_metadata.assert_not_awaited()


async def test_unreadable_comment_pr_fails_closed(env):
    url = "https://github.com/org/mcp/pull/205"
    env.jira.add("SK-1", prs=[], comments=[_adf_comment(url)])
    _metas(env, {url: None})
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.reason == auto_intake.SKIP_PR_UNKNOWN
    assert env.jira.transitions_made == []


async def test_comments_unreadable_is_check_failed_not_no_pr(env):
    env.jira.add("SK-1", prs=[], text_error=JiraConnectionError("down"))
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.action == auto_intake.FAILED and out.reason == auto_intake.FAIL_CHECK
    assert env.jira.transitions_made == []


async def test_dev_panel_prs_win_over_comment_links(env):
    env.jira.add("SK-1", prs=[_pr(1, branch="SK-1-a")],
                 comments=[_adf_comment("https://github.com/org/mcp/pull/206")])
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.action == auto_intake.MOVED
    assert out.pr_source == auto_intake.PR_SOURCE_DEV_PANEL
    assert getattr(env.jira, "text_reads", 0) == 0


async def test_spike_with_no_pr_anywhere_passes(env):
    env.jira.add("SK-1", prs=[], issue_type="Spike")
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.action == auto_intake.MOVED
    assert out.pr_source == auto_intake.PR_SOURCE_NONE


async def test_spike_with_an_open_pr_waits(env):
    url = "https://github.com/org/mcp/pull/207"
    env.jira.add("SK-1", prs=[], issue_type="Spike", comments=[_adf_comment(url)])
    env.jira.add("SK-2", prs=[_pr(2, status="OPEN", branch="SK-2-a")], issue_type="Spike")
    _metas(env, {url: _meta("open"), "https://github.com/org/app/pull/2": {"state": "open"}})
    outs = _by_key(await _sweep(env))
    assert outs["SK-1"].reason == auto_intake.SKIP_PR_OPEN
    assert outs["SK-2"].reason == auto_intake.SKIP_PR_OPEN
    assert env.jira.transitions_made == []


async def test_story_with_no_pr_anywhere_still_waits(env):
    env.jira.add("SK-1", prs=[], issue_type="Story")
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.reason == auto_intake.SKIP_NO_PR


async def test_dry_run_with_comment_prs_writes_nothing(env):
    url = "https://github.com/org/mcp/pull/208"
    env.jira.add("SK-1", prs=[], comments=[_adf_comment(url)])
    _metas(env, {url: _meta("closed", merged=True)})
    out = _by_key(await _sweep(env, dry_run=True))["SK-1"]
    assert out.action == auto_intake.WOULD_MOVE and out.pr_source == "comment"
    assert env.jira.transitions_made == [] and env.jira.assigned == []
    assert await env.db[auto_intake.EVENTS].count_documents({}) == 0
    assert await env.db[auto_intake.OUTCOMES].count_documents({}) == 0
    assert await env.db[auto_intake.CLAIMS].count_documents({}) == 0


# ---------------------------------------------------------------------------
# n57: doc-only tickets
# ---------------------------------------------------------------------------

GDOC = "https://docs.google.com/document/d/1Ko82ZH9KgDxmMSnblutg/edit"
DOC_SUMMARY = "Mobile embedding doc: add a Forms onboarding section"


async def test_doc_only_ticket_passes_with_its_reason(env):
    env.jira.add("SK-1", prs=[], issue_type="Task", summary=DOC_SUMMARY,
                 comments=[_adf_comment(GDOC)])
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.action == auto_intake.MOVED
    assert out.pr_source == auto_intake.PR_SOURCE_NONE_DOC_ONLY
    assert "[PRs: none_doc_only]" in out.log_line()
    row = await env.db[auto_intake.EVENTS].find_one({"ticket_key": "SK-1"})
    assert row["pr_source"] == "none_doc_only"


async def test_doc_link_with_an_open_comment_pr_still_waits(env):
    url = "https://github.com/org/mcp/pull/301"
    env.jira.add("SK-1", prs=[], issue_type="Task", summary=DOC_SUMMARY,
                 comments=[_adf_comment(GDOC), _adf_comment(url)])
    env.jira.add("SK-2", prs=[_pr(2, status="OPEN", branch="SK-2-a")], issue_type="Task",
                 summary=DOC_SUMMARY, comments=[_adf_comment(GDOC)])
    _metas(env, {url: _meta("open"), "https://github.com/org/app/pull/2": {"state": "open"}})
    outs = _by_key(await _sweep(env))
    assert outs["SK-1"].reason == auto_intake.SKIP_PR_OPEN
    assert outs["SK-2"].reason == auto_intake.SKIP_PR_OPEN
    assert env.jira.transitions_made == []
    assert getattr(env.jira, "doc_reads", 0) == 0


async def test_doc_link_with_a_merged_pr_takes_the_code_path(env):
    env.jira.add("SK-1", prs=[_pr(1, branch="SK-1-a")], issue_type="Task",
                 summary=DOC_SUMMARY, comments=[_adf_comment(GDOC)])
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.action == auto_intake.MOVED
    assert out.pr_source == auto_intake.PR_SOURCE_DEV_PANEL
    assert getattr(env.jira, "doc_reads", 0) == 0


async def test_doc_link_with_only_a_declined_pr_is_no_pr(env):
    url = "https://github.com/org/mcp/pull/302"
    env.jira.add("SK-1", prs=[], issue_type="Task", summary=DOC_SUMMARY,
                 comments=[_adf_comment(GDOC), _adf_comment(url)])
    _metas(env, {url: _meta("closed")})
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.reason == auto_intake.SKIP_NO_PR


async def test_doc_summary_without_a_doc_link_keeps_no_pr(env):
    env.jira.add("SK-1", prs=[], issue_type="Task", summary=DOC_SUMMARY,
                 comments=[_adf_comment("https://example.com/notes")])
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.reason == auto_intake.SKIP_NO_PR
    assert env.jira.transitions_made == []


async def test_doc_link_on_a_bug_keeps_no_pr(env):
    env.jira.add("SK-1", prs=[], issue_type="Bug", summary="Docs page crashes",
                 comments=[_adf_comment(GDOC)])
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.reason == auto_intake.SKIP_NO_PR


async def test_doc_only_read_failure_is_check_failed(env):
    env.jira.add("SK-1", prs=[], issue_type="Task", summary=DOC_SUMMARY,
                 comments=[_adf_comment(GDOC)])

    async def boom(key):
        raise JiraConnectionError("down")

    env.jira.get_doc_only_links = boom
    out = _by_key(await _sweep(env))["SK-1"]
    assert out.action == auto_intake.FAILED and out.reason == auto_intake.FAIL_CHECK


async def test_keys_replace_the_queue_read(env):
    env.jira.add("SK-1")
    env.jira.add("SK-2", status="In Testing")
    res = await _sweep(env, dry_run=True, keys=["sk-2"])
    assert [o.ticket_key for o in res.outcomes] == ["SK-2"]
    assert res.outcomes[0].reason == auto_intake.SKIP_NOT_IN_QUEUE
