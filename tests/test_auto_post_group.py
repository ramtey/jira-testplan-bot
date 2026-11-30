"""Auto-posting a group plan the watcher wrote for related tickets.

One plan for related tickets is only half the fix if the post still goes
ticket by ticket: before this, a batch-only ticket was skipped as "no own
plan" and nothing ever reached Jira. What's pinned here: the group plan is
posted once, to its recorded host, with pointers on the rest, from whichever
member is swept first; never twice; never over a batch comment someone else
put there; and a batch a person put together is still left to them.
"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.app.services import auto_post

from .conftest import noop_get_db

pytestmark = pytest.mark.asyncio

BODY = {"happy_path": [{"title": "Order totals match", "steps": ["Open"], "expected_result": "Match"}]}
MEMBERS = ("SK-1", "SK-2")


def _group_row(plan_id=8, keys=MEMBERS, host="SK-1", trigger="watcher", case_count=3):
    return {"plan_id": plan_id, "ticket_keys": list(keys), "case_count": case_count,
            "trigger": trigger, "batch_host_key": host, "version": 1}


def _merged(merged_at="2026-11-01T00:00:00Z"):
    return {"url": "https://github.com/acme/api/pull/42", "status": "MERGED", "merged_at": merged_at}


def _live_batch(plan_id, keys=MEMBERS):
    return (SimpleNamespace(ticket_keys=list(keys)),
            SimpleNamespace(id=plan_id, version=1, jira_comment_id="c-b", posted_at=None))


class _Harness:
    def __init__(self, *, rows=None, live=(), comments=None, prs=None, post_result=None,
                 claim=True):
        self.rows = [_group_row()] if rows is None else rows
        self.live = list(live)
        self.comments = comments or {}
        self.prs = prs or {}
        self.claims: list[str] = []
        self.releases: list[str] = []
        self._claim_ok = claim
        self.post_result = post_result or {
            "host_key": "SK-1",
            "host": {"recorded": True, "comment_id": "c-1", "parts": 1, "posted_parts": 1},
            "pointers": [{"issue_key": "SK-2"}], "pointer_errors": [],
        }
        self.jira = MagicMock()
        self.jira.get_comments = AsyncMock(side_effect=lambda key: self.comments.get(key, []))
        self.jira.get_issue = AsyncMock(side_effect=lambda key: SimpleNamespace(key=key))
        self.record = AsyncMock(return_value=None)

    def __enter__(self):
        repo = auto_post.plan_repository

        async def _claim(_db, *, ticket_key, owner, lease_seconds):
            self.claims.append(ticket_key)
            # The member's own lease always succeeds; `claim=False` makes the
            # host's lease the one another process holds.
            return self._claim_ok or len(self.claims) == 1

        async def _release(_db, *, ticket_key, owner):
            self.releases.append(ticket_key)

        stored = SimpleNamespace(id=8, version=1, body=json.dumps(BODY),
                                 created_at=datetime(2026, 11, 10, tzinfo=timezone.utc))
        self.post_batch = AsyncMock(return_value=self.post_result)
        self.post_one = AsyncMock(return_value={"recorded": True, "comment_id": "c-own"})
        self._patches = [
            patch.object(auto_post, "get_db", noop_get_db),
            patch.object(repo, "list_runs_with_plans_by_ticket", AsyncMock(return_value=self.rows)),
            patch.object(repo, "list_live_plans_for_ticket", AsyncMock(return_value=self.live)),
            patch.object(repo, "get_plan_with_cases", AsyncMock(return_value=(stored, []))),
            patch.object(auto_post.uat_readiness, "fetch_readiness", AsyncMock(return_value={})),
            patch.object(auto_post, "render_jira_text", AsyncMock(return_value="plan text")),
            patch.object(auto_post, "recheck_pr_states",
                         AsyncMock(return_value={"refuse": [], "changes": [], "modified": False})),
            patch.object(auto_post.plan_posting, "post_batch", self.post_batch),
            patch.object(auto_post.plan_posting, "post_one", self.post_one),
            patch.object(auto_post.auto_post_repository, "record", self.record),
            patch.object(auto_post.auto_post_repository, "add_event", AsyncMock()),
            patch.object(auto_post.auto_post_repository, "claim", _claim),
            patch.object(auto_post.auto_post_repository, "release", _release),
            patch.object(auto_post.plan_service, "serialize_issue", lambda issue: {
                "development_info": {"pull_requests": self.prs.get(issue.key, [_merged()])},
                "dev_status_unavailable": False,
            }),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()


async def test_the_host_posts_the_group_plan_with_pointers_on_the_rest():
    with _Harness() as h:
        out = await auto_post.auto_post_own_plan(h.jira, "SK-1")
    assert (out.action, out.reason) == (auto_post.POSTED, auto_post.POSTED_GROUP)
    assert "posted on SK-1, pointers on SK-2" in out.detail
    kwargs = h.post_batch.await_args.kwargs
    assert kwargs["ticket_keys"] == ["SK-1", "SK-2"] and kwargs["plan_id"] == 8
    h.post_one.assert_not_awaited()
    assert h.claims == ["SK-1"], "the host's own lease covers it"


async def test_a_member_swept_first_posts_through_the_host_under_the_hosts_lease():
    with _Harness() as h:
        out = await auto_post.auto_post_own_plan(h.jira, "SK-2")
    assert out.reason == auto_post.POSTED_GROUP
    h.post_batch.assert_awaited_once()
    assert h.claims == ["SK-2", "SK-1"]
    assert sorted(h.releases) == ["SK-1", "SK-2"]
    assert h.record.await_args.kwargs["ticket_key"] == "SK-2"


async def test_a_member_does_not_post_while_the_host_is_being_posted():
    with _Harness(claim=False) as h:
        out = await auto_post.auto_post_own_plan(h.jira, "SK-2")
    assert out.reason == auto_post.SKIP_POST_IN_PROGRESS
    assert "SK-1" in out.detail
    h.post_batch.assert_not_awaited()


async def test_a_live_group_plan_is_not_posted_again_from_another_member():
    with _Harness(live=[_live_batch(8)]) as h:
        out = await auto_post.auto_post_own_plan(h.jira, "SK-2")
    assert out.reason == auto_post.SKIP_ALREADY_LIVE
    h.post_batch.assert_not_awaited()


async def test_a_batch_a_person_put_together_is_still_left_to_them():
    with _Harness(rows=[_group_row(trigger="ui")]) as h:
        out = await auto_post.auto_post_own_plan(h.jira, "SK-1")
    assert out.reason == auto_post.SKIP_NO_OWN_PLAN
    h.post_batch.assert_not_awaited()


async def test_a_tickets_own_plan_wins_over_the_group_plan():
    own = {"plan_id": 5, "ticket_keys": ["SK-1"], "case_count": 2, "trigger": "ui",
           "batch_host_key": None}
    with _Harness(rows=[_group_row(), own]) as h, patch.object(
        auto_post, "_comment_marker_kind", return_value=None
    ):
        out = await auto_post.auto_post_own_plan(h.jira, "SK-1")
    assert out.action == auto_post.POSTED and out.reason is None
    assert h.post_one.await_args.kwargs["plan_id"] == 5
    h.post_batch.assert_not_awaited()


async def test_another_live_batch_on_the_host_is_never_posted_over():
    with _Harness(live=[_live_batch(3, keys=("SK-1", "SK-9"))]) as h:
        out = await auto_post.auto_post_own_plan(h.jira, "SK-1")
    assert out.reason == auto_post.SKIP_COMMENT_EXISTS
    assert "live batch plan 3" in out.detail
    h.post_batch.assert_not_awaited()


async def test_a_batch_comment_on_a_member_is_never_deleted_to_make_room():
    # post_batch clears batch comments off non-host tickets before writing a
    # pointer; unattended, that would delete someone's plan.
    with _Harness(comments={"SK-2": [{"id": "c-theirs"}]}) as h, patch.object(
        auto_post, "_comment_marker_kind",
        side_effect=lambda c: auto_post.PlanCommentKind.batch if c["id"] == "c-theirs" else None,
    ):
        out = await auto_post.auto_post_own_plan(h.jira, "SK-1")
    assert out.reason == auto_post.SKIP_COMMENT_EXISTS
    assert "SK-2" in out.detail and "c-theirs" in out.detail
    h.post_batch.assert_not_awaited()


async def test_a_merge_on_any_member_after_the_plan_makes_it_stale():
    with _Harness(prs={"SK-2": [_merged("2026-11-20T00:00:00Z")]}) as h:
        out = await auto_post.auto_post_own_plan(h.jira, "SK-1")
    assert out.reason == auto_post.SKIP_STALE_PLAN
    assert out.detail.startswith("SK-2:")
    h.post_batch.assert_not_awaited()


async def test_an_empty_group_plan_is_not_posted():
    with _Harness(rows=[_group_row(case_count=0)]) as h:
        out = await auto_post.auto_post_own_plan(h.jira, "SK-1")
    assert out.reason == auto_post.SKIP_EMPTY_PLAN
    h.post_batch.assert_not_awaited()


async def test_a_missing_pointer_is_a_failure_not_a_success():
    with _Harness(post_result={
        "host_key": "SK-1",
        "host": {"recorded": True, "parts": 1, "posted_parts": 1},
        "pointer_errors": [{"issue_key": "SK-2", "error": "403"}],
    }) as h:
        out = await auto_post.auto_post_own_plan(h.jira, "SK-1")
    assert (out.action, out.reason) == (auto_post.FAILED, "pointer_failed")
    assert "SK-2" in out.detail


async def test_a_dry_run_runs_every_check_and_posts_nothing():
    with _Harness() as h:
        out = await auto_post.auto_post_own_plan(h.jira, "SK-2", dry_run=True)
    assert out.reason == "dry_run"
    assert "on SK-1 with pointers on SK-2" in out.detail
    h.post_batch.assert_not_awaited()
    assert h.claims == []
