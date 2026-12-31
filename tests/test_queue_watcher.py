"""Guard tests for the QA-queue watcher.

The watcher spends real Opus calls with nobody watching, so what's pinned
here is mostly the *refusals*: every guard that stops a ticket short of the
LLM, and the order they run in (cheapest first). A regression that quietly
disables one of these doesn't fail loudly — it just costs money, so it needs
a test rather than a comment.
"""
from unittest.mock import AsyncMock, patch

import pytest
from mongomock_motor import AsyncMongoMockClient

from src.app.config import settings
from src.app.models import EpicChildSummary
from src.app.services import queue_watcher

from .conftest import noop_get_db


def _rows(*keys) -> list[EpicChildSummary]:
    return [
        EpicChildSummary(key=k, summary=f"{k} summary", issue_type="Story")
        for k in keys
    ]


def _merged_pr():
    return {"url": "pr/1", "status": "MERGED"}


def _payload(*, pull_requests=None, issue_type="Story") -> dict:
    """A prompt payload as plan_service would build it."""
    return {
        "ticket_key": "SK-1",
        "summary": "A ticket",
        "description": "body",
        "issue_type": issue_type,
        "testing_context": {},
        "development_info": {"pull_requests": pull_requests or []},
        "image_urls": None,
        "comments": None,
        "parent_info": None,
        "child_info": None,
        "linked_info": None,
        "bounce_history": None,
    }


class _Harness:
    """Patches the watcher's four collaborators: the board, the dedupe
    screen, the Jira fetch, and generation."""

    def __init__(
        self,
        *,
        queue=("SK-1",),
        screen=None,
        payload=None,
        plan=None,
        generate_error=None,
        github_hold=None,
        payloads=None,
        serialized=None,
        group_plan=None,
    ):
        self.queue = list(queue)
        # Per-ticket overrides, for the related-ticket tests: a payload (PRs,
        # parent) and the serialized extras (link_keys) for each key.
        self.payloads = payloads or {}
        self.serialized = serialized or {}
        self.group_plan = group_plan
        self.groups: list[list[str]] = []
        self.noted: list[tuple[str, dict]] = []
        self.github_hold = github_hold
        self.screen = screen or {}
        self.payload = payload or _payload(pull_requests=[_merged_pr()])
        self.plan = plan or {"happy_path": [{"title": "t"}], "plan_id": 7}
        self.generate_error = generate_error
        self.generated: list[str] = []
        self.requests: list = []
        self.triggers: list[str | None] = []
        self.bug_lens_calls: list[str] = []

    def __enter__(self):
        async def _search(_self, project_key, status_name, *, all_pages):
            assert all_pages
            return _rows(*self.queue)

        async def _screen(ticket_key):
            return self.screen.get(ticket_key)

        async def _generate(request, **kwargs):
            if self.generate_error:
                raise self.generate_error
            self.generated.append(request.ticket_key)
            self.requests.append(request)
            self.triggers.append(kwargs.get("trigger"))
            return self.plan

        async def _generate_multi(tickets, **kwargs):
            if self.generate_error:
                raise self.generate_error
            keys = [t.ticket_key for t in tickets]
            self.groups.append(keys)
            self.triggers.append(kwargs.get("trigger"))
            return self.group_plan or {
                "ticket_keys": keys, "happy_path": [{"title": "t"}], "plan_id": 8,
                "batch_host_key": keys[0],
            }

        async def _note(key, plan):
            self.noted.append((key, plan))

        async def _hold():
            return self.github_hold

        async def _bug_lens(payload, serialized):
            self.bug_lens_calls.append(payload["ticket_key"])

        def _prompt_payload(_serialized):
            key = _serialized["key"]
            if key in self.payloads:
                return {**self.payloads[key], "ticket_key": key}
            # Each ticket its own PR by default: the same PR on two tickets
            # makes them one piece of work, which these tests are not about.
            dev = self.payload.get("development_info") or {}
            prs = [{**pr, "url": f"{pr.get('url')}-{key}"} for pr in dev.get("pull_requests") or []]
            return {**self.payload, "ticket_key": key,
                    "development_info": {**dev, "pull_requests": prs}}

        self.db = AsyncMongoMockClient()["watcher_test"]
        self._patches = [
            patch.object(queue_watcher, "get_db", lambda: self.db),
            patch.object(
                queue_watcher.JiraClient, "search_project_issues", _search
            ),
            patch.object(
                queue_watcher.JiraClient,
                "get_issue",
                AsyncMock(side_effect=lambda key: _FakeIssue(key)),
            ),
            patch.object(queue_watcher, "_screen", _screen),
            patch.object(
                queue_watcher.plan_service,
                "serialize_issue",
                lambda issue: {"key": issue.key, "status": "Ready to Test",
                               "status_category": "indeterminate",
                               **self.serialized.get(issue.key, {})},
            ),
            patch.object(queue_watcher.plan_service, "prompt_payload", _prompt_payload),
            patch.object(queue_watcher.plan_service, "generate_single", _generate),
            patch.object(queue_watcher.plan_service, "generate_multi", _generate_multi),
            patch.object(queue_watcher.auto_post, "note_watcher_plan", _note),
            patch.object(queue_watcher, "_dispatch_bug_lens", _bug_lens),
            patch.object(queue_watcher, "_github_hold_reason", _hold),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self._patches:
            p.stop()
        return False


class _FakeIssue:
    def __init__(self, key):
        self.key = key


def _reasons(result) -> dict[str, str | None]:
    return {o.ticket_key: o.reason for o in result.outcomes}


# ---------------------------------------------------------------------------
# The guards
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_generates_for_a_fresh_ticket_with_a_pr():
    with _Harness() as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == ["SK-1"]
    assert [o.action for o in result.outcomes] == ["generated"]
    assert result.scanned == 1
    # `testplan timings` splits generation time by what started the run.
    assert h.triggers == ["watcher"]


@pytest.mark.asyncio
async def test_skips_a_ticket_that_already_has_a_plan():
    """Never regenerate unattended — a second version is a human decision."""
    with _Harness(screen={"SK-1": queue_watcher.SKIP_ALREADY_PLANNED}) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == []
    assert _reasons(result) == {"SK-1": queue_watcher.SKIP_ALREADY_PLANNED}


@pytest.mark.asyncio
async def test_skips_a_ticket_attempted_within_the_cooldown():
    """A ticket that fails every sweep would otherwise burn a call per cycle."""
    with _Harness(screen={"SK-1": queue_watcher.SKIP_COOLDOWN}) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == []
    assert _reasons(result) == {"SK-1": queue_watcher.SKIP_COOLDOWN}


@pytest.mark.asyncio
async def test_skips_a_ticket_with_no_pr_at_all(monkeypatch):
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    with _Harness(payload=_payload(pull_requests=[])) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == []
    assert _reasons(result) == {"SK-1": queue_watcher.SKIP_NO_MERGED_PR}


@pytest.mark.asyncio
async def test_skips_a_ticket_whose_pr_is_still_open(monkeypatch):
    """The permanence trap: the watcher never regenerates, so a plan written
    against an open PR outlives the code it describes."""
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    with _Harness(payload=_payload(pull_requests=[{"url": "pr/1", "status": "OPEN"}])) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == []
    assert _reasons(result) == {"SK-1": queue_watcher.SKIP_NO_MERGED_PR}


@pytest.mark.asyncio
async def test_skips_a_ticket_whose_only_pr_was_declined(monkeypatch):
    """A declined PR describes code that will never ship."""
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    with _Harness(
        payload=_payload(pull_requests=[{"url": "pr/1", "status": "DECLINED"}])
    ) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == []
    assert _reasons(result) == {"SK-1": queue_watcher.SKIP_NO_MERGED_PR}


@pytest.mark.asyncio
async def test_one_merged_pr_among_others_is_enough(monkeypatch):
    """Real tickets carry a declined first attempt alongside the merged fix —
    SK-2563 in the live queue looks exactly like this."""
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    with _Harness(
        payload=_payload(
            pull_requests=[
                {"url": "pr/1", "status": "DECLINED"},
                {"url": "pr/2", "status": "merged"},  # case-insensitive
            ]
        )
    ) as h:
        await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == ["SK-1"]


@pytest.mark.asyncio
async def test_pr_gate_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(settings, "watch_require_merged_pr", False, raising=False)
    with _Harness(payload=_payload(pull_requests=[])) as h:
        await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == ["SK-1"]


@pytest.mark.asyncio
async def test_a_generator_refusal_is_reported_as_skipped(monkeypatch):
    """With the merged-PR gate off, the generator can still refuse a ticket
    it finds no source for. Recording that as "generated, 0 cases" would
    read as a degraded plan rather than as a deliberate refusal."""
    monkeypatch.setattr(settings, "watch_require_merged_pr", False, raising=False)
    with _Harness(
        payload=_payload(pull_requests=[]),
        plan={"no_source": True, "happy_path": [], "searched": ["PRs", "branches"]},
    ) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == ["SK-1"], "the generator was called and declined"
    assert _reasons(result) == {"SK-1": queue_watcher.SKIP_NO_SOURCE}
    assert result.generated == []


@pytest.mark.asyncio
async def test_skips_a_ticket_a_qa_put_on_hold():
    """A hold means a human parked the ticket. `code-review` means the PR is
    still in review, so a plan written now describes code that will change —
    and never-regenerate would make it permanent."""
    with _Harness(screen={"SK-1": queue_watcher.SKIP_ON_HOLD}) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == []
    assert _reasons(result) == {"SK-1": queue_watcher.SKIP_ON_HOLD}


@pytest.mark.asyncio
async def test_stops_at_the_per_sweep_cap():
    """Bounds the bill when a sprint's worth of tickets moves at once."""
    with _Harness(queue=("SK-1", "SK-2", "SK-3", "SK-4")) as h:
        result = await queue_watcher.sweep_once(projects=["SK"], max_per_cycle=2)
    assert len(h.generated) == 2
    capped = [
        o for o in result.outcomes if o.reason == queue_watcher.SKIP_CAP_REACHED
    ]
    assert len(capped) == 2


@pytest.mark.asyncio
async def test_dry_run_reaches_every_guard_but_never_the_llm():
    """--dry-run has to be honest: same guards, same verdicts, no spend."""
    with _Harness(queue=("SK-1", "SK-2"), screen={"SK-2": queue_watcher.SKIP_ALREADY_PLANNED}) as h:
        result = await queue_watcher.sweep_once(projects=["SK"], dry_run=True)
    assert h.generated == []
    assert _reasons(result) == {"SK-1": "dry_run", "SK-2": queue_watcher.SKIP_ALREADY_PLANNED}


# ---------------------------------------------------------------------------
# Failure containment — one bad ticket must not end the sweep
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_generation_failure_does_not_stop_the_sweep():
    class _Boom(Exception):
        pass

    with _Harness(queue=("SK-1", "SK-2"), generate_error=_Boom("model exploded")) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == []
    assert [o.action for o in result.outcomes] == ["failed", "failed"]
    assert "model exploded" in result.outcomes[0].detail


@pytest.mark.asyncio
async def test_a_non_testable_ticket_is_a_skip_not_a_failure():
    with _Harness(
        generate_error=queue_watcher.plan_service.NonTestableIssueError("Epic")
    ) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == []
    assert _reasons(result) == {"SK-1": queue_watcher.SKIP_NON_TESTABLE}


@pytest.mark.asyncio
async def test_an_unreadable_queue_is_reported_not_swallowed():
    """An empty result and an unreachable Jira must not look the same — a
    silent 'nothing to do' would hide an expired token indefinitely."""
    from src.app.jira_client import JiraAuthError

    async def _boom(_self, project_key, status_name, *, all_pages):
        assert all_pages
        raise JiraAuthError("token expired", status_code=401)

    alerted = []

    async def _alert():
        alerted.append(True)

    with patch.object(queue_watcher.JiraClient, "search_project_issues", _boom), \
            patch.object(queue_watcher, "_alert_jira_refused", _alert):
        result = await queue_watcher.sweep_once(projects=["SK"])

    assert result.queue_error is not None
    assert "token expired" in result.queue_error
    assert result.outcomes == []
    # A refused token runs the token check now, so the desktop alert says
    # "token expired" within this sweep, not at the next six-hourly slot.
    assert alerted == [True]


@pytest.mark.asyncio
async def test_one_unreadable_project_does_not_block_the_others():
    from src.app.jira_client import JiraConnectionError

    async def _half_broken(_self, project_key, status_name, *, all_pages):
        assert all_pages
        if project_key == "BAD":
            raise JiraConnectionError("unreachable")
        return _rows("SK-1")

    with _Harness() as h:
        with patch.object(
            queue_watcher.JiraClient, "search_project_issues", _half_broken
        ):
            result = await queue_watcher.sweep_once(projects=["BAD", "SK"])

    assert h.generated == ["SK-1"]
    assert result.queue_error is not None


# ---------------------------------------------------------------------------
# Bug Lens hand-off
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bug_tickets_also_get_bug_lens():
    with _Harness(
        payload=_payload(pull_requests=[_merged_pr()], issue_type="Bug")
    ) as h:
        await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == ["SK-1"]
    assert h.bug_lens_calls == ["SK-1"]


@pytest.mark.asyncio
async def test_non_bug_tickets_do_not_get_bug_lens():
    with _Harness() as h:
        await queue_watcher.sweep_once(projects=["SK"])
    assert h.bug_lens_calls == []


@pytest.mark.asyncio
async def test_dry_run_does_not_dispatch_bug_lens():
    with _Harness(
        payload=_payload(pull_requests=[_merged_pr()], issue_type="Bug")
    ) as h:
        await queue_watcher.sweep_once(projects=["SK"], dry_run=True)
    assert h.bug_lens_calls == []


# ---------------------------------------------------------------------------
# Project resolution
# ---------------------------------------------------------------------------


def test_watched_projects_falls_back_to_the_workflow_prefixes(monkeypatch):
    """One place to name the team's projects — a team that configured the QA
    workflow buttons shouldn't have to repeat itself for the watcher."""
    monkeypatch.setattr(settings, "watch_projects", [], raising=False)
    monkeypatch.setattr(settings, "workflow_project_prefixes", ["SK", "sl"], raising=False)
    assert queue_watcher.watched_projects() == ["SK", "SL"]


def test_explicit_watch_projects_win(monkeypatch):
    monkeypatch.setattr(settings, "watch_projects", ["qa"], raising=False)
    monkeypatch.setattr(settings, "workflow_project_prefixes", ["SK"], raising=False)
    assert queue_watcher.watched_projects() == ["QA"]


# ---------------------------------------------------------------------------
# _screen — the DB-only guard the sweep runs before spending a Jira fetch
# ---------------------------------------------------------------------------


def _patch_screen_db(*, has_plan: bool, last_attempt, hold=None, recent=()):
    """Patch the repository reads _screen makes, plus the db handle."""
    return [
        patch.object(queue_watcher, "get_db", noop_get_db),
        patch.object(
            queue_watcher.plan_repository,
            "has_successful_test_plan",
            AsyncMock(return_value=has_plan),
        ),
        patch.object(
            queue_watcher.ticket_hold_repository,
            "get_hold",
            AsyncMock(return_value=hold),
        ),
        patch.object(
            queue_watcher.plan_repository,
            "find_last_test_plan_attempt_at",
            AsyncMock(return_value=last_attempt),
        ),
        patch.object(
            queue_watcher.plan_repository,
            "find_test_plan_attempts_since",
            AsyncMock(return_value=list(recent)),
        ),
    ]


@pytest.mark.asyncio
async def test_screen_passes_a_ticket_with_no_history():
    for p in _patch_screen_db(has_plan=False, last_attempt=None):
        p.start()
    try:
        assert await queue_watcher._screen("SK-1") is None
    finally:
        patch.stopall()


@pytest.mark.asyncio
async def test_screen_blocks_a_ticket_with_a_stored_plan():
    for p in _patch_screen_db(has_plan=True, last_attempt=None):
        p.start()
    try:
        assert await queue_watcher._screen("SK-1") == queue_watcher.SKIP_ALREADY_PLANNED
    finally:
        patch.stopall()


@pytest.mark.asyncio
async def test_screen_blocks_a_recent_failed_attempt(monkeypatch):
    """A failed run leaves no plan row, so only the cooldown stops the
    retry loop — this is the guard that keeps a reliably-failing ticket
    from costing a call every interval."""
    from datetime import datetime, timedelta, timezone

    monkeypatch.setattr(settings, "watch_retry_cooldown_hours", 6, raising=False)
    recent = datetime.now(timezone.utc) - timedelta(hours=1)
    for p in _patch_screen_db(has_plan=False, last_attempt=recent):
        p.start()
    try:
        assert await queue_watcher._screen("SK-1") == queue_watcher.SKIP_COOLDOWN
    finally:
        patch.stopall()


@pytest.mark.asyncio
async def test_screen_retries_once_the_cooldown_has_passed(monkeypatch):
    from datetime import datetime, timedelta, timezone

    monkeypatch.setattr(settings, "watch_retry_cooldown_hours", 6, raising=False)
    stale = datetime.now(timezone.utc) - timedelta(hours=7)
    for p in _patch_screen_db(has_plan=False, last_attempt=stale):
        p.start()
    try:
        assert await queue_watcher._screen("SK-1") is None
    finally:
        patch.stopall()


@pytest.mark.asyncio
async def test_screen_treats_a_naive_timestamp_as_utc(monkeypatch):
    """Whether created_at comes back tz-aware depends on the driver; a naive
    one must not crash the sweep with a subtraction TypeError."""
    from datetime import datetime, timedelta, timezone

    monkeypatch.setattr(settings, "watch_retry_cooldown_hours", 6, raising=False)
    naive_recent = (datetime.now(timezone.utc) - timedelta(hours=1)).replace(tzinfo=None)
    for p in _patch_screen_db(has_plan=False, last_attempt=naive_recent):
        p.start()
    try:
        assert await queue_watcher._screen("SK-1") == queue_watcher.SKIP_COOLDOWN
    finally:
        patch.stopall()


@pytest.mark.asyncio
async def test_screen_cooldown_can_be_disabled(monkeypatch):
    from datetime import datetime, timezone

    monkeypatch.setattr(settings, "watch_retry_cooldown_hours", 0, raising=False)
    for p in _patch_screen_db(has_plan=False, last_attempt=datetime.now(timezone.utc)):
        p.start()
    try:
        assert await queue_watcher._screen("SK-1") is None
    finally:
        patch.stopall()


def _attempt(minutes_ago: float, *, status="error", error_code=None):
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    return SimpleNamespace(
        created_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
        status=status, error_code=error_code,
    )


async def _screen_with(monkeypatch, *attempts):
    monkeypatch.setattr(settings, "watch_retry_cooldown_hours", 6, raising=False)
    monkeypatch.setattr(settings, "watch_transient_retry_minutes", 15, raising=False)
    monkeypatch.setattr(settings, "watch_transient_max_retries", 2, raising=False)
    for p in _patch_screen_db(
        has_plan=False, last_attempt=attempts[0].created_at, recent=attempts,
    ):
        p.start()
    try:
        return await queue_watcher._screen("SK-1")
    finally:
        patch.stopall()


@pytest.mark.asyncio
async def test_screen_retries_a_plan_the_database_refused_after_the_short_backoff(monkeypatch):
    """SK-3462's run 1504: a $6.42 plan lost to an aborted Atlas transaction,
    then 6 h of recent_attempt skips. The plan was fine; the save wasn't."""
    assert await _screen_with(
        monkeypatch, _attempt(20, error_code="plan_not_persisted"),
    ) is None


@pytest.mark.asyncio
async def test_screen_waits_out_the_short_backoff_first(monkeypatch):
    assert await _screen_with(
        monkeypatch, _attempt(5, error_code="plan_not_persisted"),
    ) == queue_watcher.SKIP_COOLDOWN


@pytest.mark.asyncio
async def test_screen_retries_after_an_unreachable_database(monkeypatch):
    code = "ServerSelectionTimeoutError: cluster0.example.net:27017: timed out"
    assert await _screen_with(monkeypatch, _attempt(20, error_code=code)) is None


@pytest.mark.asyncio
async def test_screen_keeps_the_full_cooldown_for_a_real_generation_failure(monkeypatch):
    for code in ("LLMError: overloaded", "TimeoutError: ", "KeyError: 'cases' (at x.py:1 in f)"):
        assert await _screen_with(
            monkeypatch, _attempt(20, error_code=code),
        ) == queue_watcher.SKIP_COOLDOWN, code


@pytest.mark.asyncio
async def test_screen_keeps_the_full_cooldown_for_skipped_and_running_attempts(monkeypatch):
    """A no-source skip and a run still in flight (status ok, no plan yet)
    are not database failures either."""
    assert await _screen_with(
        monkeypatch, _attempt(20, status="skipped", error_code="no_source"),
    ) == queue_watcher.SKIP_COOLDOWN
    assert await _screen_with(monkeypatch, _attempt(20, status="ok")) == queue_watcher.SKIP_COOLDOWN


@pytest.mark.asyncio
async def test_screen_a_real_failure_in_the_window_still_counts(monkeypatch):
    """The newest attempt was transient, but an earlier one in the same window
    was a real failure, which started the cooldown on its own."""
    assert await _screen_with(
        monkeypatch,
        _attempt(20, error_code="plan_not_persisted"),
        _attempt(90, error_code="LLMError: overloaded"),
    ) == queue_watcher.SKIP_COOLDOWN


@pytest.mark.asyncio
async def test_screen_caps_transient_retries_per_window(monkeypatch):
    """A save that fails every time is a bug, not the cluster: after the retry
    budget the full cooldown applies, so it can't cost a plan every sweep."""
    assert await _screen_with(
        monkeypatch,
        _attempt(20, error_code="plan_not_persisted"),
        _attempt(60, error_code="plan_not_persisted"),
    ) is None
    assert await _screen_with(
        monkeypatch,
        _attempt(20, error_code="plan_not_persisted"),
        _attempt(60, error_code="plan_not_persisted"),
        _attempt(100, error_code="plan_not_persisted"),
    ) == queue_watcher.SKIP_COOLDOWN


@pytest.mark.asyncio
async def test_screen_short_backoff_can_be_disabled(monkeypatch):
    monkeypatch.setattr(settings, "watch_transient_retry_minutes", 0, raising=False)
    for p in _patch_screen_db(
        has_plan=False, last_attempt=_attempt(20).created_at,
        recent=[_attempt(20, error_code="plan_not_persisted")],
    ):
        p.start()
    try:
        assert await queue_watcher._screen("SK-1") == queue_watcher.SKIP_COOLDOWN
    finally:
        patch.stopall()


@pytest.mark.asyncio
async def test_screen_blocks_a_held_ticket():
    """The interaction that motivated this guard: a ticket held for
    `code-review` is in the QA queue but its PR is still changing, and the
    never-regenerate rule would freeze whatever plan got written now."""
    for p in _patch_screen_db(
        has_plan=False, last_attempt=None, hold=object()
    ):
        p.start()
    try:
        assert await queue_watcher._screen("SK-1") == queue_watcher.SKIP_ON_HOLD
    finally:
        patch.stopall()


@pytest.mark.asyncio
async def test_screen_checks_the_hold_before_spending_a_jira_fetch():
    """_screen is the free DB pass; a held ticket must not cost a round-trip."""
    for p in _patch_screen_db(has_plan=False, last_attempt=None, hold=object()):
        p.start()
    try:
        # Reached a verdict without the cooldown lookup mattering either way.
        assert await queue_watcher._screen("SK-1") is not None
    finally:
        patch.stopall()


@pytest.mark.asyncio
async def test_a_screening_error_costs_one_ticket_not_the_whole_sweep():
    """``_screen`` reads the database, so it fails when the database blips.

    It used to be called outside the per-ticket try/except, so that exception
    escaped ``sweep_once`` and killed the run. On 2026-09-15 four consecutive
    sweeps died this way on an Atlas ServerSelectionTimeoutError raised while
    screening SK-2342, and SK-2246 — queued behind it and perfectly healthy —
    was never looked at at all.
    """
    async def _boom(ticket_key):
        if ticket_key == "SK-1":
            raise RuntimeError("No servers found yet")
        return None

    with _Harness(queue=("SK-1", "SK-2")) as h:
        with patch.object(queue_watcher, "_screen", _boom):
            result = await queue_watcher.sweep_once(projects=["SK"])

    # The healthy ticket behind the failing one still got its plan.
    assert h.generated == ["SK-2"]
    outcomes = {o.ticket_key: o.action for o in result.outcomes}
    assert outcomes["SK-1"] == "failed"
    assert outcomes["SK-2"] == "generated"
    assert "No servers found yet" in result.outcomes[0].detail


@pytest.mark.asyncio
async def test_a_github_outage_holds_every_ticket_and_writes_nothing():
    """2026-10-07 and 2026-10-12: GitHub refused the bot and the sweep kept
    posting plans that read no code. Held tickets get no plan and no attempt,
    so the next sweep picks them up."""
    reason = "GitHub refuses this machine: the skyslope org has an IP allow list"
    with _Harness(queue=("SK-1", "SK-2"), github_hold=reason) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == []
    assert _reasons(result) == {"SK-1": queue_watcher.SKIP_GITHUB_UNREADABLE,
                                "SK-2": queue_watcher.SKIP_GITHUB_UNREADABLE}
    assert all(o.detail == reason for o in result.outcomes)


# ---------------------------------------------------------------------------
# No-PR alerts and log lines
# ---------------------------------------------------------------------------
#
# 2026-11-24/25: SK-3210 and SK-3211 sat in Ready to Test unplanned for most
# of a day because their fix PR was titled under another ticket. The watcher
# skipped them every sweep and the log showed only timestamps.


@pytest.fixture
def alerts(monkeypatch):
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(queue_watcher, "notify", lambda t, m, **k: sent.append((t, m)))
    return sent


def _sweep(*outcomes, queue_error=None) -> queue_watcher.SweepResult:
    result = queue_watcher.SweepResult(queue_error=queue_error)
    for key, action, reason in outcomes:
        result.outcomes.append(queue_watcher.TicketOutcome(key, action, reason))
    return result


_NO_PR = ("SK-3210", "skipped", queue_watcher.SKIP_NO_MERGED_PR)


@pytest.mark.asyncio
async def test_a_no_pr_skip_alerts_with_the_ticket_and_the_fix(monkeypatch, alerts):
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    with _Harness(queue=("SK-3210",), payload=_payload(pull_requests=[])):
        await queue_watcher.sweep_once(projects=["SK"])
    assert len(alerts) == 1
    title, message = alerts[0]
    assert "no PR" in title
    assert "SK-3210" in message
    assert "Link the PR on the ticket" in message and "comment" in message


@pytest.mark.asyncio
async def test_a_generator_refusal_alerts_too(monkeypatch, alerts):
    monkeypatch.setattr(settings, "watch_require_merged_pr", False, raising=False)
    with _Harness(payload=_payload(pull_requests=[]), plan={"no_source": True}):
        await queue_watcher.sweep_once(projects=["SK"])
    assert len(alerts) == 1 and "SK-1" in alerts[0][1]


@pytest.mark.asyncio
async def test_a_dry_run_neither_alerts_nor_records(monkeypatch, alerts):
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    with _Harness(payload=_payload(pull_requests=[])):
        await queue_watcher.sweep_once(projects=["SK"], dry_run=True)
    assert alerts == []
    assert not queue_watcher.NO_PR_ALERT_STATE_PATH.exists()


def test_several_tickets_share_one_alert(alerts):
    due = queue_watcher.alert_no_pr_tickets(
        _sweep(_NO_PR, ("SK-3211", "skipped", queue_watcher.SKIP_NO_SOURCE)), now=1000
    )
    assert due == ["SK-3210", "SK-3211"]
    assert len(alerts) == 1
    assert "SK-3210, SK-3211 are in" in alerts[0][1]


def test_the_same_ticket_does_not_alert_every_sweep(alerts):
    queue_watcher.alert_no_pr_tickets(_sweep(_NO_PR), now=1000)
    for minutes in (5, 10, 60 * 23):
        assert queue_watcher.alert_no_pr_tickets(_sweep(_NO_PR), now=1000 + minutes * 60) == []
    assert len(alerts) == 1


def test_it_alerts_again_after_the_cooldown(alerts):
    queue_watcher.alert_no_pr_tickets(_sweep(_NO_PR), now=1000)
    later = 1000 + queue_watcher.NO_PR_REALERT_HOURS * 3600
    assert queue_watcher.alert_no_pr_tickets(_sweep(_NO_PR), now=later) == ["SK-3210"]
    assert len(alerts) == 2


def test_other_skips_keep_the_ticket_quiet(alerts):
    """After a generator refusal the ticket shows as recent_attempt, and the
    cap or a hold can also hide it. None of those means the PR was linked."""
    queue_watcher.alert_no_pr_tickets(_sweep(_NO_PR), now=1000)
    for reason in (queue_watcher.SKIP_COOLDOWN, queue_watcher.SKIP_CAP_REACHED,
                   queue_watcher.SKIP_ON_HOLD):
        queue_watcher.alert_no_pr_tickets(_sweep(("SK-3210", "skipped", reason)), now=2000)
    assert queue_watcher.alert_no_pr_tickets(_sweep(_NO_PR), now=3000) == []
    assert len(alerts) == 1


def test_a_ticket_that_got_a_plan_alerts_again_if_it_comes_back(alerts):
    queue_watcher.alert_no_pr_tickets(_sweep(_NO_PR), now=1000)
    queue_watcher.alert_no_pr_tickets(
        _sweep(("SK-3210", "skipped", queue_watcher.SKIP_ALREADY_PLANNED)), now=2000
    )
    assert queue_watcher.alert_no_pr_tickets(_sweep(_NO_PR), now=3000) == ["SK-3210"]


def test_a_ticket_that_left_the_queue_alerts_again_if_it_comes_back(alerts):
    queue_watcher.alert_no_pr_tickets(_sweep(_NO_PR), now=1000)
    queue_watcher.alert_no_pr_tickets(_sweep(), now=2000)  # queue read, ticket gone
    assert queue_watcher.alert_no_pr_tickets(_sweep(_NO_PR), now=3000) == ["SK-3210"]


def test_an_unreadable_queue_does_not_forget_who_was_alerted(alerts):
    queue_watcher.alert_no_pr_tickets(_sweep(_NO_PR), now=1000)
    queue_watcher.alert_no_pr_tickets(_sweep(queue_error="JiraConnectionError"), now=2000)
    assert queue_watcher.alert_no_pr_tickets(_sweep(_NO_PR), now=3000) == []


def test_unreadable_state_alerts_rather_than_staying_silent(alerts):
    queue_watcher.NO_PR_ALERT_STATE_PATH.write_text("not json")
    assert queue_watcher.alert_no_pr_tickets(_sweep(_NO_PR), now=1000) == ["SK-3210"]


def test_a_failing_notification_never_breaks_the_sweep(monkeypatch):
    def _boom(*a, **k):
        raise RuntimeError("no notification centre")

    monkeypatch.setattr(queue_watcher, "notify", _boom)
    assert queue_watcher.alert_no_pr_tickets(_sweep(_NO_PR), now=1000) == []


def test_quiet_log_has_one_line_per_skipped_ticket():
    from src.cli.commands.watch_cmd import skip_lines

    result = _sweep(
        ("SK-1", "generated", None),
        _NO_PR,
        ("SK-3211", "skipped", queue_watcher.SKIP_NO_SOURCE),
        ("SK-9", "skipped", queue_watcher.SKIP_ALREADY_PLANNED),
        ("SK-5", "failed", "fetch_failed"),
    )
    lines = skip_lines(result)
    assert lines == [
        "skipped SK-3210 no_merged_pr: no merged PR linked — link it on the ticket or in a comment",
        "skipped SK-3211 no_source: generator found no PR — link it on the ticket or in a comment",
        "skipped SK-9 already_has_plan: already has a plan",
    ]


# ---------------------------------------------------------------------------
# Related tickets: one plan, whatever epic each sits under
# ---------------------------------------------------------------------------


def _related_payload(*urls, epic=None, issue_type="Story", title=None, parent=None):
    p = _payload(
        pull_requests=[{"url": u, "status": "MERGED", "title": title or "change"} for u in urls],
        issue_type=issue_type,
    )
    if epic:
        p["parent_info"] = {"key": epic, "issue_type": "Epic"}
    if parent:
        p["parent_info"] = {"key": parent, "issue_type": "Story"}
    return p


PR42 = "https://github.com/acme/api/pull/42"


@pytest.fixture
def grouping(monkeypatch):
    monkeypatch.setattr(settings, "watch_group_related", True)
    monkeypatch.setattr(settings, "watch_group_signals", "shared_pr,shared_branch,issue_link,parent_child")
    monkeypatch.setattr(settings, "watch_group_max_tickets", 6)
    # The sibling wait has its own tests; here nothing names a sibling anyway.
    monkeypatch.setattr(settings, "watch_group_wait_minutes", 0)


@pytest.mark.asyncio
async def test_tickets_sharing_a_pr_under_different_epics_get_one_plan(grouping):
    """The repeat failure: same PR, different epics, two plans and two passes."""
    with _Harness(
        queue=("SK-1", "SK-2"),
        payloads={
            "SK-1": _related_payload(PR42, epic="SK-100"),
            "SK-2": _related_payload(PR42, epic="SK-200"),
        },
    ) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.groups == [["SK-1", "SK-2"]]
    assert h.generated == [], "no per-ticket plan beside the group plan"
    assert h.triggers == ["watcher"]
    assert [(o.ticket_key, o.action) for o in result.outcomes] == [
        ("SK-1", "generated"), ("SK-2", "generated"),
    ]
    assert all("one plan for SK-1, SK-2" in o.detail and "hosted on SK-1" in o.detail
               for o in result.outcomes)
    # Posted once, through the host, not once per member.
    assert [k for k, _ in h.noted] == ["SK-1"]


@pytest.mark.asyncio
async def test_tickets_linked_across_epics_get_one_plan(grouping):
    with _Harness(
        queue=("SK-1", "SK-2"),
        payloads={
            "SK-1": _related_payload("https://github.com/acme/api/pull/1", epic="SK-100"),
            "SK-2": _related_payload("https://github.com/acme/app/pull/2", epic="SK-200"),
        },
        serialized={"SK-2": {"link_keys": ["SK-1"]}},
    ) as h:
        await queue_watcher.sweep_once(projects=["SK"])
    assert h.groups == [["SK-1", "SK-2"]]
    assert h.generated == []


@pytest.mark.asyncio
async def test_related_tickets_under_the_same_epic_get_one_plan(grouping):
    with _Harness(
        queue=("SK-1", "SK-2"),
        payloads={
            "SK-1": _related_payload(PR42, epic="SK-100"),
            "SK-2": _related_payload(PR42, epic="SK-100"),
        },
    ) as h:
        await queue_watcher.sweep_once(projects=["SK"])
    assert h.groups == [["SK-1", "SK-2"]]


@pytest.mark.asyncio
async def test_unrelated_tickets_under_the_same_epic_stay_separate(grouping):
    with _Harness(
        queue=("SK-1", "SK-2"),
        payloads={
            "SK-1": _related_payload("https://github.com/acme/api/pull/1", epic="SK-100"),
            "SK-2": _related_payload("https://github.com/acme/api/pull/2", epic="SK-100"),
        },
    ) as h:
        await queue_watcher.sweep_once(projects=["SK"])
    assert h.groups == []
    assert h.generated == ["SK-1", "SK-2"]


@pytest.mark.asyncio
async def test_a_mixed_queue_groups_only_what_is_related(grouping):
    with _Harness(
        queue=("SK-1", "SK-2", "SK-3"),
        payloads={
            "SK-1": _related_payload(PR42),
            "SK-2": _related_payload("https://github.com/acme/web/pull/7"),
            "SK-3": _related_payload(PR42),
        },
    ) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.groups == [["SK-1", "SK-3"]]
    assert h.generated == ["SK-2"]
    assert "one plan for" not in next(o.detail for o in result.outcomes if o.ticket_key == "SK-2")


@pytest.mark.asyncio
async def test_a_group_counts_once_against_the_cap(grouping):
    with _Harness(
        queue=("SK-1", "SK-2", "SK-3", "SK-4"),
        payloads={
            "SK-1": _related_payload(PR42),
            "SK-2": _related_payload(PR42),
            "SK-3": _related_payload("https://github.com/acme/api/pull/3"),
            "SK-4": _related_payload("https://github.com/acme/api/pull/4"),
        },
    ) as h:
        result = await queue_watcher.sweep_once(projects=["SK"], max_per_cycle=2)
    assert h.groups == [["SK-1", "SK-2"]]
    assert h.generated == ["SK-3"]
    assert _reasons(result)["SK-4"] == queue_watcher.SKIP_CAP_REACHED


@pytest.mark.asyncio
async def test_a_capped_group_is_held_whole_never_split(grouping):
    with _Harness(
        queue=("SK-1", "SK-2", "SK-3"),
        payloads={
            "SK-1": _related_payload("https://github.com/acme/api/pull/1"),
            "SK-2": _related_payload(PR42),
            "SK-3": _related_payload(PR42),
        },
    ) as h:
        result = await queue_watcher.sweep_once(projects=["SK"], max_per_cycle=1)
    assert h.generated == ["SK-1"] and h.groups == []
    assert _reasons(result)["SK-2"] == _reasons(result)["SK-3"] == queue_watcher.SKIP_CAP_REACHED


@pytest.mark.asyncio
async def test_a_ticket_that_already_has_a_plan_is_never_pulled_into_a_group(grouping):
    """Never regenerate unattended, a group plan included."""
    with _Harness(
        queue=("SK-1", "SK-2"),
        screen={"SK-1": queue_watcher.SKIP_ALREADY_PLANNED},
        payloads={"SK-1": _related_payload(PR42), "SK-2": _related_payload(PR42)},
    ) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.groups == []
    assert h.generated == ["SK-2"]
    assert _reasons(result)["SK-1"] == queue_watcher.SKIP_ALREADY_PLANNED


@pytest.mark.asyncio
async def test_an_epic_in_the_queue_is_skipped_not_grouped(grouping):
    with _Harness(
        queue=("SK-100", "SK-1"),
        payloads={
            "SK-100": _related_payload(PR42, issue_type="Epic"),
            "SK-1": _related_payload(PR42),
        },
    ) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.groups == []
    assert h.generated == ["SK-1"]
    assert _reasons(result)["SK-100"] == queue_watcher.SKIP_NON_TESTABLE


@pytest.mark.asyncio
async def test_a_component_too_big_to_merge_is_planned_ticket_by_ticket(grouping, monkeypatch):
    monkeypatch.setattr(settings, "watch_group_max_tickets", 2)
    with _Harness(
        queue=("SK-1", "SK-2", "SK-3"),
        payloads={k: _related_payload(PR42) for k in ("SK-1", "SK-2", "SK-3")},
    ) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.groups == []
    assert h.generated == ["SK-1", "SK-2", "SK-3"]
    assert all("planned alone" in o.detail for o in result.outcomes)


@pytest.mark.asyncio
async def test_grouping_switched_off_plans_every_ticket_alone(grouping, monkeypatch):
    monkeypatch.setattr(settings, "watch_group_related", False)
    with _Harness(
        queue=("SK-1", "SK-2"),
        payloads={"SK-1": _related_payload(PR42), "SK-2": _related_payload(PR42)},
    ) as h:
        await queue_watcher.sweep_once(projects=["SK"])
    assert h.groups == []
    assert h.generated == ["SK-1", "SK-2"]


@pytest.mark.asyncio
async def test_a_dry_run_names_the_group_and_never_reaches_the_llm(grouping):
    with _Harness(
        queue=("SK-1", "SK-2"),
        payloads={"SK-1": _related_payload(PR42), "SK-2": _related_payload(PR42)},
    ) as h:
        result = await queue_watcher.sweep_once(projects=["SK"], dry_run=True)
    assert h.groups == [] and h.generated == [] and h.noted == []
    assert [o.reason for o in result.outcomes] == ["dry_run", "dry_run"]
    assert all("one plan for SK-1, SK-2" in o.detail for o in result.outcomes)


@pytest.mark.asyncio
async def test_a_failed_group_fails_every_member_and_says_which_group(grouping):
    with _Harness(
        queue=("SK-1", "SK-2"),
        payloads={"SK-1": _related_payload(PR42), "SK-2": _related_payload(PR42)},
        generate_error=RuntimeError("model exploded"),
    ) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert [(o.action, o.reason) for o in result.outcomes] == [("failed", "generate_failed")] * 2
    assert all("one plan for SK-1, SK-2" in o.detail and "model exploded" in o.detail
               for o in result.outcomes)
    assert h.noted == []


@pytest.mark.asyncio
async def test_a_group_the_generator_refuses_is_a_skip_for_every_member(grouping):
    with _Harness(
        queue=("SK-1", "SK-2"),
        payloads={"SK-1": _related_payload(PR42), "SK-2": _related_payload(PR42)},
        group_plan={"no_source": True, "happy_path": []},
    ) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert _reasons(result) == {"SK-1": queue_watcher.SKIP_NO_SOURCE, "SK-2": queue_watcher.SKIP_NO_SOURCE}
    assert h.noted == []


@pytest.mark.asyncio
async def test_a_bug_in_a_group_still_gets_bug_lens(grouping):
    with _Harness(
        queue=("SK-1", "SK-2"),
        payloads={"SK-1": _related_payload(PR42), "SK-2": _related_payload(PR42, issue_type="Bug")},
    ) as h:
        await queue_watcher.sweep_once(projects=["SK"])
    assert h.bug_lens_calls == ["SK-2"]


@pytest.mark.asyncio
async def test_the_group_is_posted_through_its_recorded_host(grouping):
    with _Harness(
        queue=("SK-1", "SK-2"),
        payloads={"SK-1": _related_payload(PR42), "SK-2": _related_payload(PR42)},
        group_plan={"happy_path": [{"title": "t"}], "plan_id": 8, "batch_host_key": "SK-2"},
    ) as h:
        await queue_watcher.sweep_once(projects=["SK"])
    assert [k for k, _ in h.noted] == ["SK-2"]


# A sibling named by the PR that has not reached the queue yet --------------


class _Siblings:
    """Patches what `_hold_for_pending_siblings` reads: the sibling's plan and
    status, and which queued tickets entered the queue recently."""

    def __init__(self, *, has_plan=False, status=("In Progress", "indeterminate"),
                 recent=("SK-1",), status_error=None):
        self.status_reads: list[str] = []
        self.has_plan = has_plan
        self.status = status
        self.recent = list(recent)
        self.status_error = status_error

    def __enter__(self):
        async def _detail(_self, key):
            self.status_reads.append(key)
            if self.status_error:
                raise self.status_error
            return self.status

        async def _recent(_self, project_key, status_name, **kw):
            return self.recent

        self._patches = [
            patch.object(queue_watcher.plan_repository, "has_successful_test_plan",
                         AsyncMock(return_value=self.has_plan)),
            patch.object(queue_watcher.JiraClient, "get_issue_status_detail", _detail),
            patch.object(queue_watcher.JiraClient, "search_keys_entered_status", _recent),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self._patches:
            p.stop()
        return False


def _names_sibling():
    return {"SK-1": _related_payload(PR42, title="SK-1 SK-2: fix the order totals")}


@pytest.mark.asyncio
async def test_a_ticket_waits_for_a_sibling_its_pr_names_that_is_on_its_way(grouping, monkeypatch):
    """SK-1 and SK-2 share a PR; SK-1 reached the queue first. Planned now,
    SK-1 gets a plan of its own and SK-2 another on a later sweep."""
    monkeypatch.setattr(settings, "watch_group_wait_minutes", 60)
    with _Harness(payloads=_names_sibling()) as h, _Siblings() as s:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == [] and h.groups == []
    assert _reasons(result) == {"SK-1": queue_watcher.SKIP_AWAITING_RELATED}
    assert "SK-2 (In Progress)" in result.outcomes[0].detail
    assert s.status_reads == ["SK-2"]


@pytest.mark.asyncio
async def test_the_wait_ends_and_the_ticket_is_planned_alone(grouping, monkeypatch):
    monkeypatch.setattr(settings, "watch_group_wait_minutes", 60)
    with _Harness(payloads=_names_sibling()) as h, _Siblings(recent=()):
        await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == ["SK-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "siblings",
    [
        {"has_plan": True},  # already planned: nothing to plan it with
        {"status": ("Done", "done")},
        {"status": ("In Testing", "indeterminate")},  # past the queue already
        {"status_error": RuntimeError("jira down")},  # never wait on an error
    ],
)
async def test_no_wait_for_a_sibling_that_is_not_coming(grouping, monkeypatch, siblings):
    monkeypatch.setattr(settings, "watch_group_wait_minutes", 60)
    with _Harness(payloads=_names_sibling()) as h, _Siblings(**siblings):
        await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == ["SK-1"]


@pytest.mark.asyncio
async def test_a_sibling_already_in_the_queue_is_grouped_not_waited_for(grouping, monkeypatch):
    monkeypatch.setattr(settings, "watch_group_wait_minutes", 60)
    with _Harness(
        queue=("SK-1", "SK-2"),
        payloads={**_names_sibling(), "SK-2": _related_payload(PR42)},
    ) as h, _Siblings() as s:
        await queue_watcher.sweep_once(projects=["SK"])
    assert h.groups == [["SK-1", "SK-2"]]
    assert s.status_reads == []


@pytest.mark.asyncio
async def test_the_wait_switched_off_reads_nothing(grouping):
    with _Harness(payloads=_names_sibling()) as h, _Siblings() as s:
        await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == ["SK-1"]
    assert s.status_reads == []


# ---------------------------------------------------------------------------
# n50: Spikes are planned; Epics still are not
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_spike_with_no_pr_is_planned(monkeypatch):
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    with _Harness(payload=_payload(pull_requests=[], issue_type="Spike")) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == ["SK-1"]
    assert _reasons(result) == {"SK-1": None}


@pytest.mark.asyncio
async def test_a_spike_with_a_merged_pr_is_planned(monkeypatch):
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    with _Harness(payload=_payload(pull_requests=[_merged_pr()], issue_type="Spike")) as h:
        await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == ["SK-1"]


@pytest.mark.asyncio
async def test_a_spike_with_an_open_pr_waits_for_the_merge(monkeypatch):
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    with _Harness(payload=_payload(pull_requests=[{"url": "pr/1", "status": "OPEN"}],
                                   issue_type="Spike")) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == []
    assert _reasons(result) == {"SK-1": queue_watcher.SKIP_NO_MERGED_PR}


@pytest.mark.asyncio
async def test_a_spike_whose_pr_sources_could_not_be_read_waits(monkeypatch):
    """Comments unread = pasted PR links unknown: not "no PR"."""
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    payload = {**_payload(pull_requests=[], issue_type="Spike"), "comments_unavailable": True}
    with _Harness(payload=payload) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == []
    assert _reasons(result) == {"SK-1": queue_watcher.SKIP_NO_MERGED_PR}


@pytest.mark.asyncio
async def test_an_epic_is_still_not_planned(monkeypatch):
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    with _Harness(payload=_payload(pull_requests=[_merged_pr()], issue_type="Epic")) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == []
    assert _reasons(result) == {"SK-1": queue_watcher.SKIP_NON_TESTABLE}


def test_only_epic_is_non_testable():
    from src.app.config import NON_TESTABLE_ISSUE_TYPES

    assert NON_TESTABLE_ISSUE_TYPES == {"Epic"}


# ---------------------------------------------------------------------------
# n57: doc-only tickets (no PR anywhere, a doc deliverable named and linked)
# ---------------------------------------------------------------------------

GDOC = "https://docs.google.com/document/d/1Ko82ZH9KgDxmMSnblutg/edit"
WIKI = "https://skyslope.atlassian.net/wiki/spaces/ENG/pages/123/Embedding"


def _doc_payload(*, pull_requests=None, issue_type="Task",
                 summary="Mobile embedding doc: add a Forms onboarding section",
                 description="Add an onboarding section to the mobile embedding doc.",
                 comments=None, **extra):
    p = _payload(pull_requests=pull_requests or [], issue_type=issue_type)
    p.update(summary=summary, description=description,
             comments=comments if comments is not None
             else [{"author": "Dev", "body": f"Doc updated for review: {GDOC}"}],
             **extra)
    return p


@pytest.mark.asyncio
async def test_a_doc_only_ticket_is_planned_with_its_doc_links(monkeypatch):
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    with _Harness(payload=_doc_payload()) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == ["SK-1"]
    assert _reasons(result) == {"SK-1": None}
    assert h.requests[0].doc_links == [GDOC]


@pytest.mark.asyncio
async def test_a_doc_only_dry_run_says_doc_only(monkeypatch):
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    with _Harness(payload=_doc_payload()) as h:
        result = await queue_watcher.sweep_once(projects=["SK"], dry_run=True)
    assert h.generated == []
    (out,) = result.outcomes
    assert out.reason == "dry_run" and "doc-only: " + GDOC in out.detail


@pytest.mark.asyncio
async def test_a_doc_link_with_an_open_pr_still_waits(monkeypatch):
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    payload = _doc_payload(pull_requests=[{"url": "pr/1", "status": "OPEN"}])
    with _Harness(payload=payload) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == []
    assert _reasons(result) == {"SK-1": queue_watcher.SKIP_NO_MERGED_PR}


@pytest.mark.asyncio
async def test_a_doc_link_with_a_merged_pr_takes_the_code_path(monkeypatch):
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    with _Harness(payload=_doc_payload(pull_requests=[_merged_pr()])) as h:
        await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == ["SK-1"]
    assert h.requests[0].doc_links is None


@pytest.mark.asyncio
async def test_no_doc_link_and_no_pr_keeps_no_merged_pr(monkeypatch):
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    remote = AsyncMock(return_value=[])
    with _Harness(payload=_doc_payload(comments=[])) as h, \
            patch.object(queue_watcher.JiraClient, "get_remote_link_urls", remote):
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == []
    assert _reasons(result) == {"SK-1": queue_watcher.SKIP_NO_MERGED_PR}
    remote.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("override", [
    {"summary": "Add document upload to the transaction page"},  # product noun, not a doc
    {"issue_type": "Bug"},
    {"comments_unavailable": True},
    {"dev_status_unavailable": True},
])
async def test_doc_only_needs_every_signal(monkeypatch, override):
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    with _Harness(payload=_doc_payload(**override)) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == []
    assert _reasons(result) == {"SK-1": queue_watcher.SKIP_NO_MERGED_PR}


@pytest.mark.asyncio
async def test_a_confluence_remote_link_counts(monkeypatch):
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    remote = AsyncMock(return_value=[WIKI])
    with _Harness(payload=_doc_payload(comments=[], summary="Runbook for the Forms sync")) as h, \
            patch.object(queue_watcher.JiraClient, "get_remote_link_urls", remote):
        await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == ["SK-1"]
    assert h.requests[0].doc_links == [WIKI]


@pytest.mark.asyncio
async def test_an_unreadable_remote_link_list_keeps_the_skip(monkeypatch):
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    remote = AsyncMock(side_effect=RuntimeError("jira down"))
    with _Harness(payload=_doc_payload(comments=[])) as h, \
            patch.object(queue_watcher.JiraClient, "get_remote_link_urls", remote):
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == []
    assert _reasons(result) == {"SK-1": queue_watcher.SKIP_NO_MERGED_PR}


@pytest.mark.asyncio
async def test_a_doc_only_epic_is_still_not_planned(monkeypatch):
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    with _Harness(payload=_doc_payload(issue_type="Epic")) as h:
        result = await queue_watcher.sweep_once(projects=["SK"])
    assert h.generated == []
    assert _reasons(result)["SK-1"] in (queue_watcher.SKIP_NO_MERGED_PR,
                                        queue_watcher.SKIP_NON_TESTABLE)


@pytest.mark.asyncio
async def test_keys_replace_the_board_read(monkeypatch):
    monkeypatch.setattr(settings, "watch_require_merged_pr", True, raising=False)
    with _Harness(queue=("SK-2",)) as h:
        result = await queue_watcher.sweep_once(projects=["SK"], keys=["sk-7"], dry_run=True)
    assert [o.ticket_key for o in result.outcomes] == ["SK-7"]
    assert h.generated == []
