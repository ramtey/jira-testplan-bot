from __future__ import annotations

from datetime import datetime
from typing import Any, ClassVar, Literal

from pydantic import Field

from src.app.db.base import DocumentBase

# Where a run is. None of these means "done" without saying how it ended.
UatRunStatus = Literal[
    "queued",           # waiting for the dispatcher (not_before says when)
    "running",          # at least one leg may still record results
    "waiting_for_build",  # some cases wait for a deploy; rechecked at not_before
    "awaiting_review",  # every leg finished; a person decides next
    "cancelled",        # stopped on purpose (status_reason says by what)
    "failed",           # no leg could run at all (status_reason says why)
    "signing_off",      # reserved by pass-ticket, waiting for verification or checklist sync
    "approved",
    "rejected",
    "superseded",       # a newer run for the ticket replaced it before review
    "nothing_to_run",   # every case already had a counting pass: no runner, no review
]

ACTIVE_STATUSES = ("queued", "running", "waiting_for_build")

# Not Run codes a later round of the same run may clear: the build landed, or
# the runner died (infrastructure, retried once).
RERUNNABLE_CODES = frozenset({"waiting_for_build", "run_aborted"})

# Not Run reason codes. A Not Run without one of these is refused.
NOT_RUN_CODES = frozenset({
    "missing_fixture", "blocked_environment", "wrong_build", "needs_client_token",
    "deferred_to_ci", "not_independently_verified", "not_automatable",
    "dropped_time_cap", "permission_denied", "run_cancelled", "run_aborted",
    "plan_changed", "waiting_for_build", "no_runner_profile", "pr_not_merged",
    # A backend effect that could not be checked (no log access, Grafana down,
    # no stream in the window): never a pass, never a failure (backend_check.py).
    "backend_unchecked",
    # The leg's login reads Vault and the Vault login is expired or missing:
    # a person signs in to Vault, then re-runs (uat_run_cmd.vault_problem).
    "vault_expired",
})


class UatRun(DocumentBase):
    """One ticket's run of its live plan: one review, one tracker comment.

    Pinned at creation to the plan that was live (``plan_id``, ``plan_version``,
    ``progress_key``); a later regeneration does not move it. Split into legs,
    one per runner profile the cases need, because a runner only works from the
    directory where its app's tools are configured. Every case is routed to a
    leg or given a reason it will not run (``routing``).
    """

    __collection__: ClassVar[str] = "uat_runs"

    ticket_key: str
    plan_id: int
    plan_version: int
    progress_key: str
    # Every ticket the run's plan covers when it is a watcher group plan
    # (related tickets planned together); empty for a ticket's own plan. The
    # run, its review and its tracker comment live on `ticket_key`, the host.
    covered_keys: list[str] = Field(default_factory=list)
    issue_type: str | None = None
    trigger: str = "command"
    revision: int = 0
    # None distinguishes pre-migration runs from explicitly manual ones.
    dispatched: bool | None = None
    # The run this one repeats, when the watcher re-queued it after a wrong
    # build landed (trigger "auto_rebuild", services/auto_rebuild.py).
    requeued_from: int | None = None
    # Passes recorded before this time do not count on this run
    # (``uat_runs.already_passed``): set on a retest after the ticket came back
    # to testing (trigger "retest_reentry", services/retest_reentry.py), since
    # those passes were on the build that failed. Carried by a re-queue.
    passes_since: datetime | None = None
    status: UatRunStatus = "running"
    status_reason: str | None = None
    status_detail: str | None = None
    # Set to ticket_key while the run is active, unset otherwise: the partial
    # unique index on it is what allows one active run per ticket.
    active_ticket: str | None = None
    dry_run: bool = False
    # The environment this run tests (``staging``, ``staging-west``; a
    # comma-separated list like UAT_TEST_ENV) when it is not UAT_TEST_ENV.
    # None: UAT_TEST_ENV. It picks the build each case is checked against and
    # the runner profile's ``envs`` override (n43: SkySlope MCP on staging).
    test_env: str | None = None
    evidence_dir: str | None = None
    # {profile: {repos, surfaces, agent, cwd, status, case_ids, started_at,
    #  finished_at, exit_code, cost_usd, permission_denials, session_id, detail}}
    legs: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # [{repo, merge_commit, pr_numbers, status: included|not_included|unverifiable|
    #   pr_not_merged, source: deploy_state|unverified, env, deployed_commit, detail}]
    builds: list[dict[str, Any]] = Field(default_factory=list)
    # {case_id: {"leg": profile | None, "repos": [...], "not_run": {code, detail} | None,
    #  "skipped": {code: "already_passed", by, actor_kind, at, result_id, detail} | None}}
    # A skipped case already had a counting pass when it was routed: no leg,
    # no Not Run, never counted as Not Run (`uat_runs.already_passed`).
    routing: dict[str, dict[str, Any]] = Field(default_factory=dict)
    ticket_snapshot: dict[str, Any] = Field(default_factory=dict)
    budget_usd: float | None = None
    cost_usd: float = 0.0
    counts: dict[str, int] = Field(default_factory=dict)
    finished_at: datetime | None = None
    # The one human checkpoint: {decision: approved|rejected, actor, at,
    # next_step, notes}. Nothing reaches the tracker before it is "approved".
    review: dict[str, Any] | None = None
    # What reached the tracker after approval, step by step, so a partial post
    # is visible and a retry resumes it: {comment_id, comment_updated, posted_at,
    # attachments: [{name, id}], transition: {action, status, assigned_to},
    # outcome: posted|attachments_failed|comment_failed|transition_failed, error}.
    tracker: dict[str, Any] = Field(default_factory=dict)
    # The dispatcher: when a queued or waiting run may next be picked up, who
    # holds it ({holder, host, pid, expires_at}), and how many rounds ran. A
    # lease past expires_at means the dispatcher died; the run is recovered.
    not_before: datetime | None = None
    lease: dict[str, Any] | None = None
    rounds: int = 0
    waiting_since: datetime | None = None
    # {alert kind: iso time} so each alert fires once per run.
    alerts: dict[str, str] = Field(default_factory=dict)
