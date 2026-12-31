"""Pre-generate test plans for tickets that land in the QA queue.

The problem this solves
-----------------------
Nothing in this system starts without a human clicking. The Pull-to-Testing
flow does auto-generate a plan, but only *after* the click — so the tester's
first act on a ticket is to sit through a multi-minute Opus run at the exact
moment they wanted to start testing. Multiply that by every ticket in a
sprint and it's the single biggest chunk of dead time in the loop.

So: sweep the QA queue on an interval, and generate the plan (plus Bug Lens
for bugs) while nobody is waiting. By the time the tester opens the ticket,
the plan, the four critics' verdicts and the analysis are already there.

Jira webhooks would be tighter than polling, but they need a publicly
reachable URL and this runs on a laptop. JQL polling costs one search per
project per interval and needs no inbound network.

Spending money unattended
-------------------------
Every generated plan is a real Opus call, so the sweep is deliberately
conservative and each guard is separately configurable:

* ``watch_require_merged_pr`` — no merged PR means either no diff to ground
  the plan in, or a diff that is still moving. Combined with
  never-regenerate, a plan written against an open PR would outlive the code
  it describes.
* **Not on hold** — a hold is a human parking the ticket, and ``code-review``
  means the PR is still in review. Deferring is free (the next sweep after
  the hold clears still beats the tester to it), so every hold reason skips.
* ``has_successful_test_plan`` — never regenerate. A ticket gets one
  unattended plan; regeneration stays a human decision.
* ``watch_retry_cooldown_hours`` — a ticket that fails every cycle (a
  timeout, a description the model chokes on) would otherwise burn a call
  every interval forever.
  A failure that was the database's rather than the ticket's (the plan was
  generated but not saved, Mongo unreachable) waits only
  ``watch_transient_retry_minutes``, up to ``watch_transient_max_retries``
  times per window.
* ``watch_max_per_cycle`` — bounds the damage when a sprint's worth of
  tickets moves to Ready to Test at once.

The checks run cheapest-first: the DB dedupe is free, the Jira fetch costs
a few hundred milliseconds, and only what survives both reaches the LLM.

Before generating, a watcher takes an expiring Mongo lease on each ticket
in the plan and repeats the DB checks under those leases. An overlapping
group waits for the next sweep. Failed attempts leave a retry deadline;
crashed workers are reclaimed after expiry. Posting and UAT queueing
take their own leases around their respective writes.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import watch_schedule
from ..config import NON_TESTABLE_ISSUE_TYPES, settings
from ..db.base import utcnow
from ..db.mongo import get_db
from ..jira_client import JiraAuthError, JiraClient, JiraConnectionError
from ..models import GenerateTestPlanRequest, TicketInput
from ..repositories import (
    plan_repository,
    ticket_hold_repository,
    related_hold_repository,
    ticket_lease_repository,
    watcher_heartbeat_repository,
)
from ..doc_deliverable import could_be_doc_only, doc_links_in, doc_only_links
from ..source_grounding import PR_STATE_MERGED, classify_pr_state
from . import auto_post, integ_waits, live_plan, plan_service, related_tickets

logger = logging.getLogger(__name__)


# Why a candidate was passed over. Surfaced in the sweep result so a
# --dry-run explains itself instead of just printing a shorter list.
SKIP_NON_TESTABLE = "non_testable_issue_type"
SKIP_ALREADY_PLANNED = "already_has_plan"
SKIP_COOLDOWN = "recent_attempt"
SKIP_PLAN_IN_PROGRESS = "plan_in_progress"
PLAN_CLAIMS = "watcher_plan_claims"
PLAN_LEASE_SECONDS = 65 * 60
# Bound the work below the lease so a slow worker stops before it can be
# replaced. The margin leaves time for cancellation and persistence cleanup.
PLAN_WORK_TIMEOUT_SECONDS = 60 * 60
SKIP_NO_MERGED_PR = "no_merged_pr"
# The generator itself refused: no merged or open PR to write cases against.
# Distinct from SKIP_NO_MERGED_PR, which is this module declining earlier and
# on a stricter rule (merged only).
SKIP_NO_SOURCE = "no_source"
SKIP_ON_HOLD = "on_hold"
SKIP_CAP_REACHED = "cycle_cap_reached"
# GitHub refuses the bot (IP allow list, revoked token): a plan written now
# would have no code. Nothing is recorded, so the next sweep retries it.
SKIP_GITHUB_UNREADABLE = "github_unreadable"
# Held for a sibling its merged PR names that has not reached the queue yet,
# so the two are planned together (`_hold_for_pending_siblings`). Bounded by
# WATCH_GROUP_WAIT_MINUTES. Recorded (`related_hold_repository`) since
# 2026-12-11: SK-3261 left the queue mid-hold for In Testing and, with nothing
# recorded, no sweep looked at it again. `_plan_stranded` plans such tickets.
SKIP_AWAITING_RELATED = "awaiting_related"
# Hold records outlive their hold as evidence for the In Testing sweep; this
# drops the ones nothing will act on (longer than any auto-post lookback).
RELATED_HOLD_PURGE_DAYS = 7


@dataclass
class TicketOutcome:
    """What the sweep did, or didn't do, with one ticket."""

    ticket_key: str
    action: str  # "generated" | "skipped" | "failed"
    reason: str | None = None
    detail: str | None = None


@dataclass
class SweepResult:
    outcomes: list[TicketOutcome] = field(default_factory=list)
    scanned: int = 0
    # Set when the queue itself couldn't be read, which is different from
    # "the queue was empty" and shouldn't be reported as a quiet success.
    queue_error: str | None = None

    @property
    def generated(self) -> list[TicketOutcome]:
        return [o for o in self.outcomes if o.action == "generated"]

    @property
    def failed(self) -> list[TicketOutcome]:
        return [o for o in self.outcomes if o.action == "failed"]

    @property
    def skipped(self) -> list[TicketOutcome]:
        return [o for o in self.outcomes if o.action == "skipped"]


def watched_projects() -> list[str]:
    """Projects to sweep — explicit setting, else the workflow prefixes.

    Reusing ``workflow_project_prefixes`` as the fallback means a team that
    already configured the QA workflow buttons doesn't have to name their
    projects a second time.
    """
    return [p.upper() for p in (settings.watch_projects or settings.workflow_project_prefixes)]


def _has_no_prs(payload: dict) -> bool:
    """No PR at all: none in the dev panel, none pasted in the description or
    comments (``get_issue`` merges both into ``development_info``). False
    when either source could not be read: that is "could not tell"."""
    if payload.get("dev_status_unavailable") or payload.get("comments_unavailable"):
        return False  # could not tell whether it has PRs (panel or pasted links)
    dev = payload.get("development_info") or {}
    return not [p for p in (dev.get("pull_requests") or []) if isinstance(p, dict)]


def _is_spike_without_prs(payload: dict) -> bool:
    """A Spike with no PR at all (dev panel, description or comments): its
    outcome is planned from its description and comments (n50). A Spike
    with an open PR still waits for the merge like any ticket."""
    if (payload.get("issue_type") or "").strip().lower() != "spike":
        return False
    return _has_no_prs(payload)


async def _doc_only_links(payload: dict, serialized: dict, *, jira: JiraClient) -> list[str]:
    """The doc links that make a PR-less ticket doc-only (n57,
    ``doc_deliverable``), or []. Any PR at all (open, merged or one whose
    state is unknown) keeps the ticket on the merged-PR rule. Remote links
    are read only when the description and comments link no doc; a failed
    read there counts as none, which keeps the ticket skipped."""
    if not _has_no_prs(payload):
        return []
    labels = serialized.get("labels") or []
    if not could_be_doc_only(payload.get("issue_type"), payload.get("summary"), labels):
        return []
    texts = [payload.get("description"), payload.get("comments") or []]
    remote: list[str] = []
    if not doc_links_in(*texts):
        try:
            remote = await jira.get_remote_link_urls(payload["ticket_key"])
        except Exception:
            logger.warning("watcher: could not read %s's remote links",
                           payload.get("ticket_key"), exc_info=True)
    return doc_only_links(issue_type=payload.get("issue_type"), summary=payload.get("summary"),
                          labels=labels, texts=texts, remote_urls=remote)


def _has_merged_pr(payload: dict) -> bool:
    """Whether the ticket has at least one PR that actually landed.

    Merge state, not mere existence. A plan generated against an open PR is
    written from code that is still changing, and the never-regenerate rule
    then makes that plan permanent — so the tester inherits a plan describing
    code that moved after it was written, with no signal that it did.
    A DECLINED PR is worse: it describes code that will never ship.

    Asks `classify_pr_state`, not `pr["status"]`: Jira's dev-status mirror
    lags GitHub, so a PR that has actually landed can still be reported as
    OPEN. Reading the status string alone made this skip such a ticket on
    every sweep, silently, for as long as the mirror stayed behind.
    """
    dev_info = payload.get("development_info") or {}
    return any(
        classify_pr_state(pr) == PR_STATE_MERGED
        for pr in dev_info.get("pull_requests") or []
        if isinstance(pr, dict)
    )


async def _find_queue(
    project_key: str, status_name: str, *, jira: JiraClient
) -> list[str]:
    """Ticket keys sitting in `status_name` for `project_key`, board order."""
    rows = await jira.search_project_issues(project_key, status_name, all_pages=True)
    return [row.key for row in rows]


async def _screen(ticket_key: str) -> str | None:
    """DB-only checks. Returns a skip reason, or None to keep going.

    Runs before the Jira fetch because it's free and rejects the common
    case — a ticket that already has a plan.
    """
    db = get_db()
    if await plan_repository.has_successful_test_plan(db, ticket_key=ticket_key):
        return SKIP_ALREADY_PLANNED
    # A hold is a human saying "this isn't ready to be worked on" —
    # `code-review` literally means the PR is still in review, so any plan
    # written now is written against code that will change, and
    # never-regenerate would make it permanent.
    #
    # Skipping every hold reason rather than only the code-churn ones,
    # because deferring costs nothing: the ticket stays in the watch
    # status, so the next sweep after the hold clears still gets the plan
    # written before the tester opens it. The worst case is falling back
    # to the pre-watcher behaviour of generating on Pull-to-Testing.
    if await ticket_hold_repository.get_hold(db, ticket_key=ticket_key):
        return SKIP_ON_HOLD
    last_attempt = await plan_repository.find_last_test_plan_attempt_at(
        db, ticket_key=ticket_key
    )
    if last_attempt is not None and settings.watch_retry_cooldown_hours > 0:
        # created_at may come back naive depending on the driver; treat a
        # naive timestamp as UTC rather than crashing the whole sweep.
        if last_attempt.tzinfo is None:
            last_attempt = last_attempt.replace(tzinfo=timezone.utc)
        cooldown = timedelta(hours=settings.watch_retry_cooldown_hours)
        now = datetime.now(timezone.utc)
        if now - last_attempt < cooldown:
            recent = await plan_repository.find_test_plan_attempts_since(
                db, ticket_key=ticket_key, since=now - cooldown,
                limit=settings.watch_transient_max_retries + 1,
            )
            if not _transient_retry_due(recent, now=now):
                return SKIP_COOLDOWN
    return None


# Failures that say nothing about the ticket: the database, not the plan.
# ``plan_not_persisted`` is run_tracker's code for a plan generated and paid
# for but refused at save (SK-3462's run 1504, an Atlas transaction aborted by
# a "cluster data placement change"). The rest are pymongo's connection-level
# errors as plan_service._error_code records them ("<Type>: <message>").
TRANSIENT_ERROR_CODES = frozenset({"plan_not_persisted"})
TRANSIENT_ERROR_PREFIXES = (
    "ServerSelectionTimeoutError", "AutoReconnect", "NetworkTimeout",
    "ConnectionFailure", "NotPrimaryError", "WaitQueueTimeoutError",
)
# The watcher's own outcome reasons for the same two cases.
TRANSIENT_FAIL_REASONS = frozenset({"persist_failed", "db_unavailable"})


def _is_transient_run(run) -> bool:
    status = getattr(run.status, "value", run.status)
    code = run.error_code or ""
    return status == "error" and (
        code in TRANSIENT_ERROR_CODES or code.startswith(TRANSIENT_ERROR_PREFIXES)
    )


def _is_transient_db_error(exc: BaseException) -> bool:
    """A pymongo error that is the cluster's fault, not the plan's."""
    from pymongo.errors import ConnectionFailure, PyMongoError

    if isinstance(exc, ConnectionFailure):
        return True
    return isinstance(exc, PyMongoError) and exc.has_error_label("TransientTransactionError")


def _transient_retry_due(recent: list, *, now: datetime) -> bool:
    """Whether every attempt inside the cooldown window failed for a transient
    reason, there are no more of them than the retry budget, and the newest is
    older than the short backoff. Anything else keeps the full cooldown: a real
    failure, a success, a run still going, or an empty read (the cooldown read
    and this one disagree, so stay conservative)."""
    backoff = settings.watch_transient_retry_minutes
    if not recent or backoff <= 0:
        return False
    if len(recent) > settings.watch_transient_max_retries:
        return False
    if not all(_is_transient_run(r) for r in recent):
        return False
    newest = recent[0].created_at
    if newest.tzinfo is None:
        newest = newest.replace(tzinfo=timezone.utc)
    return now - newest >= timedelta(minutes=backoff)


async def _dispatch_bug_lens(payload: dict, serialized: dict) -> None:
    """Kick off Bug Lens for a Bug ticket whose plan just landed.

    Calls the route handler directly, which is backwards layering and
    deliberate: Bug Lens's pipeline (GitHub context, code evidence, blame
    anchors, persistence) still lives inline in its route the way test-plan
    generation used to. Extracting a ``bug_lens_service`` the way
    ``plan_service`` was extracted is the right fix; until then, calling the
    handler is what keeps the watcher's analysis identical to the UI's
    rather than a second, thinner reimplementation.

    Best-effort — a failed analysis must not cost the plan we just made.
    """
    from ..bug_lens_routes import analyze_bug
    from ..models import BugAnalysisRequest
    from ..repositories import jira_ticket_repository

    # Claim the at-most-once flag the UI's own auto-dispatch checks. Without
    # this the watcher's analysis is invisible to that check, so the two
    # auto-fire paths disagree about whether a ticket has been analysed.
    try:
        db = get_db()
        _, first_time = await jira_ticket_repository.claim_auto_bug_analysis_dispatch(
            db, ticket_key=payload["ticket_key"]
        )
    except Exception:
        logger.exception("watcher: could not claim auto-bug-analysis for %s", payload["ticket_key"])
        return
    if not first_time:
        return

    try:
        await analyze_bug(
            BugAnalysisRequest(
                ticket_key=payload["ticket_key"],
                summary=payload["summary"],
                description=payload.get("description"),
                issue_type=payload["issue_type"],
                development_info=payload.get("development_info"),
                comments=payload.get("comments"),
                parent_info=payload.get("parent_info"),
                linked_info=payload.get("linked_info"),
                status=serialized.get("status"),
                status_category=serialized.get("status_category"),
            )
        )
        logger.info("watcher: bug lens analysed %s", payload["ticket_key"])
    except Exception:
        logger.exception(
            "watcher: bug lens failed for %s; plan is unaffected",
            payload["ticket_key"],
        )


@dataclass
class _Candidate:
    """A queued ticket that passed every per-ticket guard and may be planned."""

    key: str
    payload: dict
    serialized: dict

    @property
    def view(self) -> dict:
        """What `related_tickets` reads: the generate payload plus link keys."""
        return {**self.payload, "link_keys": self.serialized.get("link_keys") or []}


def _case_count(plan: dict) -> int:
    return sum(
        len(plan.get(section) or [])
        for section in (
            "happy_path",
            "edge_cases",
            "integration_tests",
            "security_negative_tests",
        )
    )


async def sweep_once(
    *,
    projects: list[str] | None = None,
    status_name: str | None = None,
    dry_run: bool = False,
    max_per_cycle: int | None = None,
    keys: list[str] | None = None,
) -> SweepResult:
    """One pass over the QA queue.

    ``keys`` replaces the board read with exactly these tickets, whatever
    their status (a targeted check, usually with ``dry_run``).

    With ``dry_run`` every guard still runs — the sweep just stops short of
    the LLM call, so the reported skips and the would-be generations are the
    same ones a real run would produce.

    Three phases. Every ticket is screened and fetched first; then related
    tickets are grouped (``related_tickets``), so tickets that are one piece
    of work get one multi-ticket plan whatever epic each sits under; then each
    group is generated. A group counts once against the per-sweep cap.
    """
    projects = projects or watched_projects()
    status_name = status_name or settings.watch_status
    cap = settings.watch_max_per_cycle if max_per_cycle is None else max_per_cycle
    result = SweepResult()

    jira = JiraClient()
    jira_refused = False
    queue: list[str] = list(keys or [])
    for project_key in ([] if keys else projects):
        try:
            queue.extend(await _find_queue(project_key, status_name, jira=jira))
        except JiraAuthError as e:
            # Can't read the board — say so rather than reporting an empty
            # queue as "nothing to do".
            result.queue_error = f"{type(e).__name__}: {e}"
            logger.error("watcher: could not read %s queue: %s", project_key, e)
            jira_refused = True
        except JiraConnectionError as e:
            result.queue_error = f"{type(e).__name__}: {e}"
            logger.error("watcher: could not read %s queue: %s", project_key, e)
        except Exception as e:
            result.queue_error = f"{type(e).__name__}: {e}"
            logger.exception("watcher: unexpected error reading %s queue", project_key)

    if jira_refused:
        await _alert_jira_refused()

    queue = list(dict.fromkeys(key.upper() for key in queue))
    result.scanned = len(queue)

    # One probe per sweep, before any ticket: a plan written while GitHub
    # refuses the bot reads no code and is worse than a plan written five
    # minutes later. On 2026-10-07 and 2026-10-12 the sweep kept posting such
    # plans for hours, each flagged only by a gap line inside it.
    hold = await _github_hold_reason() if queue else None
    if hold:
        for ticket_key in queue:
            result.outcomes.append(
                TicketOutcome(ticket_key, "skipped", SKIP_GITHUB_UNREADABLE, hold)
            )
        return result

    grouping = settings.watch_group_related
    signals = related_tickets.parse_signals(settings.watch_group_signals) if grouping else ()
    max_group = max(1, settings.watch_group_max_tickets)
    # Grouping needs the related tickets fetched before anything is planned,
    # so more than `cap` tickets are fetched — but not the whole board: a
    # group is at most `max_group` tickets, so this many fill the cap.
    fetch_budget = cap * max_group if grouping else cap
    candidates: list[_Candidate] = []

    for ticket_key in queue:
        if len(candidates) >= fetch_budget:
            result.outcomes.append(
                TicketOutcome(ticket_key, "skipped", SKIP_CAP_REACHED)
            )
            continue

        got = await _candidate_for(ticket_key, jira=jira)
        if isinstance(got, TicketOutcome):
            result.outcomes.append(got)
        else:
            candidates.append(got)

    by_key = {c.key.upper(): c for c in candidates}
    if grouping:
        groups = related_tickets.group_related(
            [c.key for c in candidates],
            {k: c.view for k, c in by_key.items()},
            signals=signals,
            max_size=max_group,
        )
        groups = await _hold_for_pending_siblings(
            groups, by_key, queue=queue, projects=projects,
            status_name=status_name, jira=jira, result=result, dry_run=dry_run,
        )
    else:
        groups = [related_tickets.TicketGroup([c.key.upper()]) for c in candidates]

    generated = 0
    for group in groups:
        members = [by_key[k] for k in group.keys]
        if generated >= cap:
            for c in members:
                result.outcomes.append(
                    TicketOutcome(c.key, "skipped", SKIP_CAP_REACHED)
                )
            continue
        generated += int(await _plan_group(group, members, result, dry_run=dry_run))

    # A dry run shows what a sweep would do and has no side effects, so it
    # neither alerts nor touches the alert state a real sweep dedupes on.
    if not dry_run:
        alert_no_pr_tickets(result)
    return result


async def _candidate_for(ticket_key: str, *, jira: JiraClient) -> _Candidate | TicketOutcome:
    """Every per-ticket guard, cheapest first: the ticket to plan, or why not.

    Shared by the queue sweep and the In Testing sweep's stranded tickets
    (`_plan_stranded`), so a ticket planned from either passed the same checks.
    """
    # Screening reads the database, so it fails when the database is
    # briefly unreachable. Catching it per ticket rather than letting it
    # escape is the difference between losing one ticket and losing the
    # sweep: on 2026-09-15 four consecutive sweeps died here on an Atlas
    # ServerSelectionTimeoutError raised for SK-2342, and SK-2246 — queued
    # behind it and perfectly healthy — was never even looked at.
    try:
        skip = await _screen(ticket_key)
    except Exception as e:
        logger.exception("watcher: screening failed for %s", ticket_key)
        return TicketOutcome(ticket_key, "failed", "screen_failed", str(e))
    if skip:
        return TicketOutcome(ticket_key, "skipped", skip)

    try:
        issue = await jira.get_issue(ticket_key)
    except Exception as e:
        logger.exception("watcher: fetch failed for %s", ticket_key)
        return TicketOutcome(ticket_key, "failed", "fetch_failed", str(e))

    serialized = plan_service.serialize_issue(issue)
    payload = plan_service.prompt_payload(serialized)

    if (settings.watch_require_merged_pr and not _has_merged_pr(payload)
            and not _is_spike_without_prs(payload)):
        # n57: a doc-only ticket (no PR anywhere, a doc deliverable named and
        # linked) is planned from its description, comments and the doc link.
        try:
            doc_links = await _doc_only_links(payload, serialized, jira=jira)
        except Exception:
            logger.exception("watcher: doc-only check failed for %s", ticket_key)
            doc_links = []
        if not doc_links:
            return TicketOutcome(ticket_key, "skipped", SKIP_NO_MERGED_PR)
        payload["doc_links"] = doc_links

    # Checked here, not left to the generator, so an epic sitting in the
    # queue is never pulled into a group and fails the whole group's run.
    if payload.get("issue_type") in NON_TESTABLE_ISSUE_TYPES:
        return TicketOutcome(ticket_key, "skipped", SKIP_NON_TESTABLE)

    return _Candidate(ticket_key, payload, serialized)


async def _plan_group(
    group: related_tickets.TicketGroup, members: list[_Candidate], result: SweepResult,
    *, dry_run: bool,
) -> bool:
    """Claim every member before generating a single or grouped plan."""
    claims = None
    owner = uuid.uuid4().hex
    keys = sorted(c.key for c in members)
    held: list[str] = []
    keep_lease = False
    timed_out = False
    outcome_start = len(result.outcomes)
    started = False
    try:
        async with asyncio.timeout(PLAN_WORK_TIMEOUT_SECONDS):
            claims = get_db()[PLAN_CLAIMS]
            for key in keys:
                if not dry_run and await ticket_lease_repository.claim(
                    claims, ticket_key=key, owner=owner, lease_seconds=PLAN_LEASE_SECONDS
                ):
                    held.append(key)
                    continue
                lease = await claims.find_one({"_id": key, "expires_at": {"$gt": utcnow()}})
                if lease and not lease.get("owner"):
                    reason = SKIP_COOLDOWN
                    break
                if not dry_run or lease:
                    reason = SKIP_PLAN_IN_PROGRESS
                    break
            else:
                key = None
                reason = None
                # Plans and attempt history are separate documents. A watcher
                # may have finished between the cheap screen and this claim.
                if not dry_run:
                    for key in keys:
                        reason = await _screen(key)
                        if reason:
                            break
            if reason:
                for c in members:
                    result.outcomes.append(TicketOutcome(c.key, "skipped", reason, key))
                return False

            started = not dry_run
            if group.is_group:
                made = await _generate_group(group, members, result, dry_run=dry_run)
            else:
                made = await _generate_one(members[0], result, dry_run=dry_run, group=group)
            if made and not dry_run:
                await _release_holds(keys)
            return made
    except asyncio.CancelledError:
        # A request may still be in flight. Leave recovery to expiry.
        keep_lease = started
        raise
    except Exception as exc:
        timed_out = isinstance(exc, TimeoutError)
        # A timeout after saving a plan can interrupt a follow-up; keep the
        # generation outcome that was already recorded.
        if len(result.outcomes) > outcome_start:
            logger.exception("watcher: follow-up failed for %s", keys)
            return any(o.action == "generated" for o in result.outcomes[outcome_start:])
        logger.exception("watcher: could not %s plan for %s",
                         "generate" if started else "claim", keys)
        reason = "generate_failed" if started else "claim_failed"
        if started and _is_transient_db_error(exc):
            reason = "db_unavailable"
        detail = f"{type(exc).__name__}: {exc}"
        for c in members:
            result.outcomes.append(TicketOutcome(c.key, "failed", reason, detail))
        return False
    finally:
        cooldown = 0.0
        failed = [o for o in result.outcomes[outcome_start:] if o.action == "failed"]
        if started and failed:
            cooldown = settings.watch_retry_cooldown_hours
            # A save the database refused, or a database that wasn't there,
            # says nothing about the ticket. The screen's run history still
            # caps how often this can happen per window.
            if settings.watch_transient_retry_minutes > 0 and all(
                o.reason in TRANSIENT_FAIL_REASONS for o in failed
            ):
                cooldown = settings.watch_transient_retry_minutes / 60
        if timed_out and started:
            cooldown = max(cooldown, (PLAN_LEASE_SECONDS - PLAN_WORK_TIMEOUT_SECONDS) / 3600)
        for key in () if keep_lease else held:
            try:
                await ticket_lease_repository.release(
                    claims, ticket_key=key, owner=owner, cooldown_hours=cooldown
                )
            except Exception:
                logger.exception("watcher: could not release plan claim for %s", key)


async def _generate_one(
    c: _Candidate, result: SweepResult, *, dry_run: bool,
    group: related_tickets.TicketGroup | None = None,
) -> bool:
    """Plan one ticket on its own. True when a plan was (or would be) made."""
    ticket_key, payload, serialized = c.key, c.payload, c.serialized
    # A ticket left alone only because its related component was too big to
    # merge says so, rather than looking like nothing was related to it.
    note = None
    if group is not None and group.oversized_component:
        note = (
            f"related to {group.oversized_component - 1} other queued tickets, more than "
            f"WATCH_GROUP_MAX_TICKETS={settings.watch_group_max_tickets}; planned alone"
        )

    if payload.get("doc_links"):
        doc_note = f"doc-only: {', '.join(payload['doc_links'][:2])}"
        note = f"{note}; {doc_note}" if note else doc_note
    if dry_run:
        detail = payload["summary"] + (f" ({note})" if note else "")
        result.outcomes.append(TicketOutcome(ticket_key, "generated", "dry_run", detail))
        return True

    try:
        plan = await plan_service.generate_single(
            GenerateTestPlanRequest(**payload), trigger=related_tickets.WATCHER_TRIGGER
        )
    except plan_service.NonTestableIssueError:
        result.outcomes.append(
            TicketOutcome(ticket_key, "skipped", SKIP_NON_TESTABLE)
        )
        return False
    except Exception as e:
        reason = "db_unavailable" if _is_transient_db_error(e) else "generate_failed"
        result.outcomes.append(TicketOutcome(ticket_key, "failed", reason, str(e)))
        logger.exception("watcher: generation failed for %s", ticket_key)
        return False

    # The generator found no merged or open PR and declined to write a
    # plan. Reporting that as "generated, 0 cases" would read as a
    # degraded plan; it is a deliberate refusal, and the sweep summary
    # should say so.
    if plan.get("no_source"):
        result.outcomes.append(
            TicketOutcome(ticket_key, "skipped", SKIP_NO_SOURCE)
        )
        return False

    if plan.get("not_persisted"):
        result.outcomes.append(TicketOutcome(
            ticket_key, "failed", "persist_failed", plan.get("persistence_error"),
        ))
        return False

    case_count = _case_count(plan)
    detail = f"{case_count} cases, plan {plan.get('plan_id', '?')}"
    result.outcomes.append(
        TicketOutcome(ticket_key, "generated", detail=detail + (f"; {note}" if note else ""))
    )
    logger.info("watcher: generated plan for %s (%d cases)", ticket_key, case_count)
    await auto_post.note_watcher_plan(ticket_key, plan)

    # Bugs get their analysis queued up too, so the tester finds both
    # waiting rather than kicking off Bug Lens by hand after reading.
    if (payload.get("issue_type") or "").lower() == "bug":
        await _dispatch_bug_lens(payload, serialized)
    return True


async def _generate_group(
    group: related_tickets.TicketGroup, members: list[_Candidate], result: SweepResult,
    *, dry_run: bool,
) -> bool:
    """One plan for a group of related tickets. True when it was (or would be) made.

    The plan is a multi-ticket plan (`generate_multi`): one host ticket
    carries it, the others get a pointer when it is posted, and the UAT run is
    queued on the host only. Recorded with the watcher's trigger, which is
    what marks it as a group the bot formed (`related_tickets.is_watcher_group`)
    and so lets auto-post and UAT pick it up unattended.
    """
    keys = [c.key for c in members]
    why = group.why()
    together = f"one plan for {', '.join(keys)} ({why})"
    if dry_run:
        for c in members:
            result.outcomes.append(TicketOutcome(
                c.key, "generated", "dry_run", f"{c.payload['summary']} — {together}",
            ))
        return True

    try:
        plan = await plan_service.generate_multi(
            [TicketInput(**c.payload) for c in members],
            trigger=related_tickets.WATCHER_TRIGGER,
        )
    except plan_service.NonTestableIssueError as e:
        for c in members:
            result.outcomes.append(TicketOutcome(c.key, "skipped", SKIP_NON_TESTABLE, str(e)))
        return False
    except Exception as e:
        reason = "db_unavailable" if _is_transient_db_error(e) else "generate_failed"
        for c in members:
            result.outcomes.append(
                TicketOutcome(c.key, "failed", reason, f"{together}: {e}")
            )
        logger.exception("watcher: group generation failed for %s", keys)
        return False

    if plan.get("no_source"):
        for c in members:
            result.outcomes.append(TicketOutcome(c.key, "skipped", SKIP_NO_SOURCE, together))
        return False

    if plan.get("not_persisted"):
        for c in members:
            result.outcomes.append(TicketOutcome(
                c.key, "failed", "persist_failed", plan.get("persistence_error"),
            ))
        return False

    case_count = _case_count(plan)
    host = (plan.get("batch_host_key") or keys[0]).upper()
    detail = f"{case_count} cases, plan {plan.get('plan_id', '?')}, {together}; hosted on {host}"
    for c in members:
        result.outcomes.append(TicketOutcome(c.key, "generated", detail=detail))
    logger.info("watcher: generated %s (%d cases)", together, case_count)
    # Posted (with AUTO_POST_ON_QUEUE) through the host: auto-post resolves a
    # group plan to its host from any member, and one call is one post.
    await auto_post.note_watcher_plan(host, plan)

    for c in members:
        if (c.payload.get("issue_type") or "").lower() == "bug":
            await _dispatch_bug_lens(c.payload, c.serialized)
    return True


async def _hold_for_pending_siblings(
    groups: list[related_tickets.TicketGroup],
    by_key: dict[str, _Candidate],
    *,
    queue: list[str],
    projects: list[str],
    status_name: str,
    jira: JiraClient,
    result: SweepResult,
    dry_run: bool = False,
) -> list[related_tickets.TicketGroup]:
    """Hold back groups whose merged PR names a ticket that is still on its way.

    The case same-sweep grouping cannot see: one PR fixes SK-1 and SK-2, SK-1
    reaches the queue at 10:00 and SK-2 at 10:20. Planned on the 10:05 sweep,
    SK-1 gets a plan of its own, and SK-2 one of its own after it — the
    duplicate this module exists to stop. So a group waits while a ticket its
    PRs name (``related_tickets.mentioned_keys``) has no plan and has not
    reached the queue, for at most WATCH_GROUP_WAIT_MINUTES after the group's
    tickets entered the queue. After that it is planned without the sibling.

    Never waits on an error: a sibling whose status cannot be read, or a
    queue-entry time that cannot be read, plans now, as before this existed.

    Each hold is recorded (`related_hold_repository`) and the record cleared
    when the group is planned or stops waiting, so a ticket that leaves the
    queue mid-hold is still known to be held: `live_plan` reports it as
    pending, and the In Testing sweep plans it (`_plan_stranded`). A sibling
    that did exactly that (held, then moved to testing unplanned) is waited
    for too: the In Testing sweep later in this same cycle plans the two
    together, where planning this group now would leave it a plan of its own.
    """
    wait = settings.watch_group_wait_minutes
    if wait <= 0:
        return groups
    if not dry_run:
        await _purge_stale_holds()
    in_queue = {k.upper() for k in queue}
    recent: set[str] | None = None
    kept: list[related_tickets.TicketGroup] = []
    for group in groups:
        siblings: set[str] = set()
        for k in group.keys:
            siblings |= related_tickets.mentioned_keys(k, by_key[k].view, projects)
        siblings -= in_queue
        pending: list[str] = []
        waiting_for: list[str] = []
        for sib in sorted(siblings):
            try:
                if await plan_repository.has_successful_test_plan(get_db(), ticket_key=sib):
                    continue
                name, category = await jira.get_issue_status_detail(sib)
            except Exception:
                logger.warning("watcher: could not read %s, a ticket named by %s's PR",
                               sib, group.keys, exc_info=True)
                continue
            if _is_on_its_way(name, category, status_name):
                pending.append(f"{sib} ({name})")
                waiting_for.append(sib)
            elif await _is_stranded_hold(sib, name):
                pending.append(f"{sib} ({name}; held, then moved on before it was planned: "
                               f"the {name} sweep plans the two together)")
                waiting_for.append(sib)
        if not pending:
            kept.append(group)
            if not dry_run:
                await _release_holds(group.keys)
            continue
        if recent is None:
            recent = await _recently_queued(projects, status_name, wait, jira=jira, result=result)
        if not any(k in recent for k in group.keys):
            kept.append(group)
            if not dry_run:
                await _release_holds(group.keys)
            continue
        detail = (
            f"waiting for {', '.join(pending)}, named by the same merged PR, so they are "
            f"planned together; planned without it once {wait} min in the queue have passed"
        )
        for k in group.keys:
            result.outcomes.append(TicketOutcome(by_key[k].key, "skipped", SKIP_AWAITING_RELATED, detail))
        if not dry_run:
            await _record_hold(group.keys, waiting_for, wait)
    return kept


async def _record_hold(keys: list[str], waiting_for: list[str], wait: int) -> None:
    """Record a hold on every member. Never raises: the hold itself stands,
    and an unrecorded one is the pre-2026-12-11 behaviour, logged."""
    for key in keys:
        try:
            await related_hold_repository.record(
                get_db(), ticket_key=key, waiting_for=waiting_for, group_keys=list(keys),
                wait_minutes=wait,
            )
        except Exception:
            logger.warning("watcher: could not record the hold on %s; if it leaves the queue "
                           "before it is planned, only the In Testing sweep's own check finds it",
                           key, exc_info=True)


async def _release_holds(keys) -> None:
    """Clear the hold records of `keys` (planned, or no longer waiting). Never raises."""
    try:
        await related_hold_repository.clear(get_db(), ticket_keys=list(keys))
    except Exception:
        logger.warning("watcher: could not clear the hold records of %s", list(keys), exc_info=True)


async def _purge_stale_holds() -> None:
    try:
        await related_hold_repository.purge_older_than(get_db(), days=RELATED_HOLD_PURGE_DAYS)
    except Exception:
        logger.warning("watcher: could not purge old hold records", exc_info=True)


async def _is_stranded_hold(key: str, status: str | None) -> bool:
    """A ticket the watcher held that has since moved into testing without a
    plan: `_plan_stranded` plans it on this cycle's In Testing sweep."""
    testing = (settings.auto_post_status or "").strip().lower()
    if not testing or (status or "").strip().lower() != testing:
        return False
    try:
        return await related_hold_repository.get(get_db(), ticket_key=key) is not None
    except Exception:
        logger.warning("watcher: could not read the hold record of %s", key, exc_info=True)
        return False


def _is_on_its_way(name: str | None, category: str | None, queue_status: str) -> bool:
    """Whether a ticket is still before the QA queue: not done, not in the
    queue, not already past it into a posting status."""
    if not name or (category or "").lower() == "done":
        return False
    past = {queue_status.lower(), *(s.lower() for s in auto_post.posting_statuses())}
    return name.strip().lower() not in past


async def _recently_queued(
    projects: list[str], status_name: str, minutes: int, *, jira: JiraClient, result: SweepResult
) -> set[str]:
    """Keys that entered the queue within `minutes`. Empty when Jira cannot
    say, which makes nothing wait."""
    keys: set[str] = set()
    for project_key in projects:
        try:
            found = await jira.search_keys_entered_status(
                project_key, status_name, within_hours=1, within_minutes=minutes
            )
        except Exception as exc:
            result.queue_error = result.queue_error or f"{type(exc).__name__}: {exc}"
            logger.warning("watcher: could not read recent %s queue entries", project_key,
                           exc_info=True)
            continue
        keys.update(k.upper() for k in found)
    return keys


# No-PR alerts. A ticket the watcher refuses for want of a PR is skipped on
# every sweep, and before this nothing said so anywhere: SK-3210 and SK-3211
# sat unplanned for most of a day (2026-11-24/25) because their fix PR was
# titled under a different ticket. The fix is a human linking the PR, so the
# alert names the ticket and that fix — it never guesses a PR from a parent
# or linked ticket, which could ground a plan in the wrong code.
#
# Dedupe rule: one alert per ticket per NO_PR_REALERT_HOURS while it stays
# refused. A ticket's entry is dropped once it gets a plan or leaves the
# queue, so a ticket that comes back alerts again straight away. State is on
# disk for the same reason as the token state: launchd runs a fresh
# `watch --once` process every sweep.
NO_PR_ALERT_STATE_PATH = Path(
    os.environ.get("WATCH_NO_PR_STATE",
                   Path.home() / ".jira-testplan-bot" / "no-pr-alerts.json")
)
NO_PR_REALERT_HOURS = 24
NO_PR_REASONS = (SKIP_NO_MERGED_PR, SKIP_NO_SOURCE)


def _read_no_pr_state() -> dict:
    try:
        state = json.loads(NO_PR_ALERT_STATE_PATH.read_text())
        return state if isinstance(state, dict) else {}
    except Exception:
        # Missing or unreadable means "never alerted": erring toward one
        # extra alert beats erring toward silence.
        return {}


def _write_no_pr_state(state: dict) -> None:
    try:
        NO_PR_ALERT_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        NO_PR_ALERT_STATE_PATH.write_text(json.dumps(state, indent=2, sort_keys=True))
    except Exception:
        logger.warning("watcher: could not persist no-PR alert state to %s",
                       NO_PR_ALERT_STATE_PATH, exc_info=True)


def alert_no_pr_tickets(result: SweepResult, *, now: float | None = None) -> list[str]:
    """Notify about tickets refused for having no PR; return the keys alerted.

    Never raises — an alert that cannot be sent or recorded must not cost
    the sweep.
    """
    try:
        now = time.time() if now is None else now
        state = _read_no_pr_state()
        before = dict(state)

        no_pr = [o for o in result.outcomes if o.reason in NO_PR_REASONS]
        resolved = {
            o.ticket_key for o in result.outcomes
            if o.action == "generated" or o.reason == SKIP_ALREADY_PLANNED
        }
        for key in resolved:
            state.pop(key, None)
        # Only a fully read queue says what has left it; a partial read would
        # forget tickets that are still waiting and alert on them again.
        if result.queue_error is None:
            in_queue = {o.ticket_key for o in result.outcomes}
            for key in list(state):
                if key not in in_queue:
                    state.pop(key)

        due = []
        for o in no_pr:
            last = (state.get(o.ticket_key) or {}).get("alerted_epoch")
            if isinstance(last, (int, float)) and now - last < NO_PR_REALERT_HOURS * 3600:
                continue
            due.append(o.ticket_key)
            state[o.ticket_key] = {"alerted_epoch": now, "reason": o.reason}

        if due:
            keys = ", ".join(due)
            logger.warning("watcher: no PR linked, no plan written for %s", keys)
            notify(
                "Test Plan Bot: no PR linked",
                f"{keys} {'is' if len(due) == 1 else 'are'} in "
                f"{settings.watch_status} with no merged PR, so no plan was "
                "written. Link the PR on the ticket (Development panel) or "
                "paste its URL in a comment.",
            )
        if state != before:
            _write_no_pr_state(state)
        return due
    except Exception:
        logger.exception("watcher: no-PR alert failed; the sweep is unaffected")
        return []


# Pull to testing posts within seconds of its own transition. A sweep that
# reached the same ticket inside that window would find nothing live yet and
# post a second comment beside the first, so it leaves fresh moves alone; a
# board drag is picked up one sweep later.
AUTO_POST_SETTLE_MINUTES = 2


@dataclass
class AutoPostSweepResult:
    outcomes: list[auto_post.AutoPostOutcome] = field(default_factory=list)
    scanned: int = 0
    queue_error: str | None = None
    # UAT runs queued for tickets now in testing with their plan live
    # (UAT_AUTO_QUEUE), and why any could not be.
    uat_queued: list[str] = field(default_factory=list)
    uat_errors: dict[str, str] = field(default_factory=dict)
    # Routes decided this sweep (qa_router): key -> "route (rule: reason)".
    routes: dict[str, str] = field(default_factory=dict)
    # Tickets that reached testing with no plan and that the watcher should
    # have planned (`_plan_stranded`): what generating them did, or why not.
    planned: list[TicketOutcome] = field(default_factory=list)


async def sweep_auto_post(
    *, projects: list[str] | None = None, dry_run: bool = False
) -> AutoPostSweepResult:
    """Post plans for tickets dragged into a posting status on the board.

    Pull to testing posts on its own; this catches the moves it never sees,
    and the ones where the plan was still generating when the ticket moved.
    The posting statuses are `auto_post_status`, plus the QA queue with
    AUTO_POST_ON_QUEUE (`auto_post.posting_statuses`). Only tickets that
    entered one within `auto_post_lookback_hours` are considered — see
    `JiraClient.search_keys_entered_status`. UAT runs queue only for
    `auto_post_status`: a ticket still in the queue is not being tested yet.

    A ticket in `auto_post_status` with no plan to post, that the watcher
    held for a related ticket or that went through the queue without a plan
    ever being attempted, gets one here (`_plan_stranded`), then posted.
    """
    result = AutoPostSweepResult()
    statuses = auto_post.posting_statuses()
    if not statuses:
        return result
    projects = projects or watched_projects()
    testing = statuses[0]

    jira = JiraClient()
    found: list[tuple[str, str]] = []
    errors: list[str] = []
    for status_name in statuses:
        for project_key in projects:
            try:
                keys = await jira.search_keys_entered_status(
                    project_key,
                    status_name,
                    # Reaches back across the schedule's off period, so a
                    # weekend drag is seen on Monday morning.
                    within_hours=watch_schedule.lookback_hours(
                        settings.auto_post_lookback_hours
                    ),
                    settle_minutes=AUTO_POST_SETTLE_MINUTES,
                )
            except Exception as e:
                errors.append(f"{type(e).__name__}: {e}")
                logger.error("auto-post: could not read %s %r: %s", project_key, status_name, e)
                continue
            found.extend((key, status_name) for key in keys)
    result.queue_error = "; ".join(errors) or None

    # A ticket is in one status at a time; the guard is for a status that
    # changed between the two searches.
    seen: set[str] = set()
    result.scanned = len(found)
    stranded_budget = settings.watch_max_per_cycle
    for key, status_name in found:
        if key in seen:
            continue
        seen.add(key)
        outcome = await auto_post.auto_post_own_plan(
            jira, key, dry_run=dry_run, trigger=auto_post.TRIGGER_SWEEP
        )
        if (outcome.action == auto_post.SKIPPED and outcome.reason == auto_post.SKIP_NO_OWN_PLAN
                and status_name == testing):
            if stranded_budget > 0:
                planned, posted = await _plan_stranded(
                    jira, key, projects=projects, dry_run=dry_run
                )
                result.planned.extend(planned)
                if any(o.action == "generated" for o in planned):
                    stranded_budget -= 1
                outcome = posted or outcome
            else:
                result.planned.append(TicketOutcome(key, "skipped", SKIP_CAP_REACHED))
        result.outcomes.append(outcome)
        db = integ_waits.current_db()
        if not dry_run and status_name == testing and db is not None:
            # When a person can start testing: the start of any integ wait.
            await integ_waits.safely(
                integ_waits.record_entered, db, key, jira=jira,
                lookback_hours=watch_schedule.lookback_hours(settings.auto_post_lookback_hours))
        if settings.uat_auto_queue and not dry_run and status_name == testing:
            await _queue_uat_run(key, status_name, result)
    db = integ_waits.current_db()
    if not dry_run and db is not None:
        # n59: a wait ends when its ticket leaves testing, not only when a
        # read sees the fix; open waits whose ticket moved on are closed here.
        await integ_waits.safely(integ_waits.close_left_testing, db, jira=jira)
    return result


async def _plan_stranded(
    jira: JiraClient, key: str, *, projects: list[str], dry_run: bool
) -> tuple[list[TicketOutcome], auto_post.AutoPostOutcome | None]:
    """Plan a ticket that reached testing with no plan, if the watcher owed it one.

    Owed means either the watcher held it for a related ticket (a hold record,
    expired or not: SK-3261 was held at 12:19 and 12:26 and moved to In
    Testing at 12:31, leaving the queue and every later sweep behind), or it
    left the queue within the auto-post lookback with no generation of any
    kind ever attempted. Anything else with no plan (a person chose not to
    plan it, a failed attempt still cooling down) is left alone: this spends
    an Opus call with nobody watching, so it needs positive evidence.

    The plan is made the way the queue sweep makes one: the same guards
    (`_candidate_for`), the same lease and re-screen (`_plan_group`, so a
    concurrent watcher or a second sweep cannot generate it twice), and a
    generation already in flight anywhere (`live_plan.generation_in_flight`)
    is waited for. A sibling named by its PR that has since reached the queue
    or testing unplanned is planned with it, by `related_tickets`' rules; one
    still on its way is not waited for, because a tester is waiting now. The
    new plan is then posted through `auto_post_own_plan`, with its refusals.

    Returns the generation outcomes and the post's outcome (None when nothing
    was generated). Never raises.
    """
    try:
        why = await _stranded_reason(jira, key)
    except Exception as e:
        logger.warning("watcher: could not tell whether %s was owed a plan", key, exc_info=True)
        return [TicketOutcome(key, "failed", "stranded_check_failed", f"{type(e).__name__}: {e}")], None
    if why is None:
        return [], None
    try:
        flight = await live_plan.generation_in_flight(get_db(), key)
    except Exception as e:
        logger.warning("watcher: could not check %s for a generation in flight", key, exc_info=True)
        return [TicketOutcome(key, "failed", "stranded_check_failed", f"{type(e).__name__}: {e}")], None
    if flight is not None:
        return [TicketOutcome(key, "skipped", SKIP_PLAN_IN_PROGRESS, flight["message"])], None

    got = await _candidate_for(key, jira=jira)
    if isinstance(got, TicketOutcome):
        if got.reason == SKIP_ALREADY_PLANNED and not dry_run:
            await _release_holds([key])
        got.detail = "; ".join(x for x in (got.detail, why) if x)
        return [got], None
    members = {key: got}
    if settings.watch_group_related:
        members.update(await _stranded_siblings(got, jira=jira, projects=projects))
    group = related_tickets.TicketGroup([key])
    if len(members) > 1:
        groups = related_tickets.group_related(
            list(members),
            {k: c.view for k, c in members.items()},
            signals=related_tickets.parse_signals(settings.watch_group_signals),
            max_size=max(1, settings.watch_group_max_tickets),
        )
        group = next(g for g in groups if key in g.keys)

    sweep = SweepResult()
    made = await _plan_group(group, [members[k] for k in group.keys], sweep, dry_run=dry_run)
    for o in sweep.outcomes:
        o.detail = "; ".join(x for x in (o.detail, why) if x)
    if not made or dry_run:
        return sweep.outcomes, None
    return sweep.outcomes, await auto_post.auto_post_own_plan(
        jira, key, trigger=auto_post.TRIGGER_SWEEP
    )


async def _stranded_reason(jira: JiraClient, key: str) -> str | None:
    """Why the watcher owes `key` a plan, or None. Raises when it cannot tell."""
    db = get_db()
    hold = await related_hold_repository.get(db, ticket_key=key)
    if hold is not None:
        waiting = ", ".join(hold.get("waiting_for") or []) or "a related ticket"
        return (f"the watcher held it for {waiting} and it moved to "
                f"{settings.auto_post_status} before it was planned")
    queue = (settings.watch_status or "").strip()
    if not queue:
        return None
    if await plan_repository.find_last_test_plan_attempt_at(db, ticket_key=key) is not None:
        return None
    hours = watch_schedule.lookback_hours(settings.auto_post_lookback_hours)
    if await jira.left_status_recently(key, queue, within_hours=hours):
        return f"it left {queue} within {hours} h with no plan ever attempted"
    return None


async def _stranded_siblings(
    c: _Candidate, *, jira: JiraClient, projects: list[str]
) -> dict[str, _Candidate]:
    """Tickets its PR names (or its hold waited for) that are in the queue or
    testing with no plan and pass every guard: planned with it. Never raises."""
    keys = related_tickets.mentioned_keys(c.key, c.view, projects)
    try:
        hold = await related_hold_repository.get(get_db(), ticket_key=c.key)
    except Exception:
        hold = None
    if hold:
        keys |= {str(k).upper() for k in (hold.get("waiting_for") or []) + (hold.get("group_keys") or [])}
    keys.discard(c.key.upper())
    here = {s.lower() for s in (settings.watch_status, *auto_post.posting_statuses()) if s}
    found: dict[str, _Candidate] = {}
    for sib in sorted(keys):
        try:
            if await plan_repository.has_successful_test_plan(get_db(), ticket_key=sib):
                continue
            name, category = await jira.get_issue_status_detail(sib)
        except Exception:
            logger.warning("watcher: could not read %s, related to %s", sib, c.key, exc_info=True)
            continue
        if (category or "").lower() == "done" or (name or "").strip().lower() not in here:
            continue
        got = await _candidate_for(sib, jira=jira)
        if isinstance(got, _Candidate):
            found[sib] = got
    return found


async def _queue_uat_run(key: str, status_name: str, result: AutoPostSweepResult) -> None:
    """Route `key`'s live plan (``qa_router``) and queue its UAT run when the
    route includes the local runner.

    DB writes only; the dispatcher runs the run, and a Swarm handoff waits for
    a person to send it. "No plan live yet" is not an error (the post may land
    on a later sweep); anything else is recorded.
    """
    from . import qa_router, uat_runs

    try:
        routed = await qa_router.route_ticket(get_db(), key, ticket_status=status_name)
        run_id = routed.queued_run_id
        if routed.new:
            result.routes[key] = f"{routed.route} ({routed.rule}: {routed.reason})" + (
                f"; Swarm handoff {routed.handoff_state}" if routed.handoff_state else "")
    except uat_runs.RunRefused as e:
        # covered_by_group: a member of a watcher group whose plan is hosted
        # elsewhere — the host's run tests it, queued when the host is swept.
        if e.code not in ("waiting_for_plan_post", "run_active", "covered_by_group"):
            result.uat_errors[key] = f"{e.code}: {e.message}"
        return
    except Exception as e:
        logger.exception("uat: could not route or queue a run for %s", key)
        result.uat_errors[key] = f"{type(e).__name__}: {e}"
        return
    if run_id is not None:
        result.uat_queued.append(key)


async def record_heartbeat(
    result: SweepResult, posted: AutoPostSweepResult, *, interval_seconds: int
) -> None:
    """Say the sweep ran, for `/health/watcher`. Never raises.

    Written after both sweeps finish, whatever they found: an empty queue is a
    healthy sweep. An unreadable queue is recorded as an error rather than
    left out, so "ran but cannot see Jira" is not mistaken for "ran fine".
    """
    errors = [e for e in (result.queue_error, posted.queue_error) if e]
    try:
        await watcher_heartbeat_repository.record(
            get_db(),
            interval_seconds=interval_seconds,
            queue_error="; ".join(errors) or None,
            generated=len(result.generated)
            + sum(1 for o in posted.planned if o.action == "generated"),
            posted=sum(1 for o in posted.outcomes if o.action == auto_post.POSTED),
            failed=len(result.failed)
            + sum(1 for o in posted.planned if o.action == "failed")
            + sum(1 for o in posted.outcomes if o.action == auto_post.FAILED),
        )
    except Exception:
        logger.exception("watcher: could not record the heartbeat")


# Token-health state lives on disk, not in memory. In production the watcher
# is a LaunchAgent running `testplan watch --once` — a fresh process every
# five minutes — so an in-process timer would either never fire or fire on
# every sweep. The file is what makes "every six hours" mean anything.
TOKEN_STATE_PATH = Path(
    os.environ.get("WATCH_TOKEN_STATE",
                   Path.home() / ".jira-testplan-bot" / "token-health.json")
)

# Kept for the long-running loop; the file is the source of truth across runs.
_token_health: dict[str, bool] = {}


def _read_token_state() -> dict:
    try:
        return json.loads(TOKEN_STATE_PATH.read_text())
    except Exception:
        # Missing or unreadable means "never checked", which makes the next
        # check happen. Erring toward checking is the safe direction.
        return {}


def _write_token_state(state: dict) -> None:
    try:
        TOKEN_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        TOKEN_STATE_PATH.write_text(json.dumps(state, indent=2))
    except Exception:
        logger.warning("watcher: could not persist token state to %s; the next "
                       "sweep will re-check", TOKEN_STATE_PATH, exc_info=True)


async def _github_hold_reason() -> str | None:
    """Why this sweep must not generate, or None to go ahead.

    Holds only on a fact about access (allow list, revoked or missing repo
    access). An unreachable GitHub — laptop offline — says nothing about
    access, and Jira is unreachable then too, so nothing would generate anyway.
    Alerts once when a hold starts and once when it ends, not every sweep.
    """
    if not settings.github_token or not settings.watch_hold_without_github:
        return None
    from ..token_service import TokenHealthService
    try:
        status = await TokenHealthService().validate_github_token()
    except Exception:
        logger.exception("watcher: GitHub probe raised; not holding on a guess")
        return None
    state = _read_token_state()
    was_holding = bool(state.get("github_hold"))
    if _is_token_problem(status):
        logger.error("watcher: holding generation — %s", status.error_message)
        if not was_holding:
            notify("Test Plan Bot: plans on hold", status.error_message or "GitHub refuses the bot.")
            state["github_hold"] = True
            _write_token_state(state)
        return status.error_message or "GitHub refuses the bot"
    if was_holding and status.is_valid:
        logger.info("watcher: GitHub readable again; releasing the hold")
        notify("Test Plan Bot", "GitHub is readable again; held tickets plan on this sweep.",
               sound=False)
        state["github_hold"] = False
        _write_token_state(state)
    return None


def notify(title: str, message: str, *, sound: bool = True) -> None:
    """Put a message where a person will actually see it.

    The watcher's log goes to ~/Library/Logs and nobody reads it — that is how
    an expired Figma token cost every plan its design context unnoticed. This
    is a local tool on someone's Mac, so the OS notification centre is the
    right surface: no secret, no service, and it cannot be useful to alert
    somewhere remote about a laptop that is asleep, because the watcher is not
    running then either.

    Best-effort and silent on failure: a notification that cannot be delivered
    must never break a sweep.
    """
    if os.environ.get("WATCH_NOTIFY", "").lower() in ("0", "false", "off"):
        return
    if sys.platform != "darwin":
        return

    # Neither of these can confirm delivery — both exit 0 whether or not the
    # notification is shown, because macOS drops them silently when the
    # sending app has no notification permission. terminal-notifier is tried
    # first because it ships its own bundle, so it appears in Notification
    # Centre settings as a grantable app; osascript is attributed to whatever
    # happens to be running it, which under launchd is nothing at all.
    # A silent banner in the corner is easy to miss on a busy screen, and the
    # whole point is that this must not be missed. Both tools stay silent
    # unless asked — the system-wide "play sound" setting only permits it.
    notifier = shutil.which("terminal-notifier")
    if notifier:
        cmd = [notifier, "-title", title, "-message", message]
        if sound:
            cmd += ["-sound", "default"]
    else:
        script = (f"display notification {json.dumps(message)} "
                  f"with title {json.dumps(title)}")
        if sound:
            script += ' sound name "default"'
        cmd = ["osascript", "-e", script]
    try:
        subprocess.run(cmd, capture_output=True, timeout=10, check=False)
    except Exception:
        logger.debug("watcher: notification failed", exc_info=True)


async def check_tokens_if_due(*, force: bool = False) -> list:
    """Run the token check when it is due, reading the clock from disk.

    Called from both entry points — the `--once` sweep launchd actually runs,
    and the long-running loop — because the check belongs to the watcher, not
    to one of its two shapes.
    """
    every_hours = settings.watch_token_check_hours or 0
    if not every_hours and not force:
        return []

    state = _read_token_state()
    last = state.get("last_checked_epoch")
    if not force and isinstance(last, (int, float)):
        if (time.time() - last) < every_hours * 3600:
            return []
    return await check_tokens_once()


async def _alert_jira_refused() -> None:
    """The sweep was refused by Jira: run the token check now, not at the
    next six-hourly slot, so the desktop alert says "token expired" within
    one sweep. Once per outage — the check records Jira as broken, and a
    Jira already recorded broken is not re-checked from here every sweep.
    Never raises."""
    try:
        if (_read_token_state().get("health") or {}).get("Jira") is False:
            return
        await check_tokens_if_due(force=True)
    except Exception:
        logger.exception("watcher: token check after a Jira refusal raised")


def _is_token_problem(status) -> bool:
    """Is this a fact about the token, or a fact about the network?

    Offline, every check comes back is_valid=False with SERVICE_UNAVAILABLE —
    we could not reach Jira, GitHub, Figma or Anthropic to ask. That says
    nothing about the tokens, and alerting on it is the same "failed lookup
    reported as an answer" this monitor exists to catch. A token nobody
    configured and nothing requires is not a problem either.
    """
    if status.is_valid:
        return False
    kind = getattr(status.error_type, "value", status.error_type)
    if kind == "service_unavailable":
        return False
    if kind == "missing" and not getattr(status, "is_required", False):
        return False
    return True


async def check_tokens_once() -> list:
    """Check every configured token and log what is wrong, loudly.

    The health check has always existed and nothing ever ran it. That is worth
    more than it sounds: an expired Figma token cost every plan its design
    context for an unknown stretch, and nothing anywhere said so, because each
    downstream failure degraded to the same empty value a ticket with no
    designs produces. A check nobody runs is not a check.

    Never raises — a token check failing must not cost the sweep that follows.
    """
    from ..token_service import TokenHealthService

    try:
        statuses = await TokenHealthService().validate_all_tokens()
    except Exception:
        logger.exception("watcher: token health check raised; skipping this round")
        return []

    state = _read_token_state()
    previous = state.get("health") or {}
    previous_checked = state.get("last_checked_epoch") or 0

    problems, unreachable = [], []
    for st in statuses:
        was_ok = _token_health.get(st.service_name, previous.get(st.service_name))
        if _is_token_problem(st):
            problems.append(st)
            # ERROR every round it stays broken. Mentioning it once is how it
            # gets scrolled past for a month.
            logger.error(
                "watcher: %s token is NOT usable (%s) — %s%s",
                st.service_name,
                getattr(st.error_type, "value", st.error_type),
                st.error_message,
                f" See {st.help_url}" if getattr(st, "help_url", None) else "",
            )
            _token_health[st.service_name] = False
        elif not st.is_valid:
            # Could not reach the service. We learned nothing about this token,
            # so leave its last known state alone rather than recording a
            # verdict we do not have.
            unreachable.append(st)
            logger.info("watcher: could not check %s (%s) — leaving its last "
                        "known state alone", st.service_name, st.error_message)
        else:
            if was_ok is False:
                logger.info("watcher: %s token is working again", st.service_name)
            _token_health[st.service_name] = True

    if problems:
        names = ", ".join(st.service_name for st in problems)
        jira = next((st for st in problems if st.service_name == "Jira"), None)
        if jira is not None:
            # Without Jira nothing is generated at all; "plans are being
            # generated without it" would be false, and "Jira down" wrong too.
            notify(
                "Test Plan Bot: Jira token problem",
                f"{jira.error_message or 'Jira token not usable.'} "
                "The watcher reads no tickets until it is fixed.",
            )
        else:
            notify(
                "Test Plan Bot: token problem",
                f"{names} not usable. Plans are being generated without it. "
                f"{problems[0].error_message or ''}".strip(),
            )
    elif statuses and not unreachable:
        logger.info("watcher: all %d tokens healthy", len(statuses))
        if previous and not all(previous.get(st.service_name, True) for st in statuses):
            notify("Test Plan Bot", "All tokens are working again.", sound=False)

    # A round where nothing could be reached is not a round that happened.
    # Leaving the clock alone means the next sweep retries in five minutes
    # instead of accepting six hours of silence bought by being offline.
    learned_something = bool(problems) or any(st.is_valid for st in statuses)
    state = {"health": {**previous, **_token_health}}
    state["last_checked_epoch"] = (
        time.time() if learned_something else previous_checked
    )
    _write_token_state(state)
    return statuses


async def sweep_swarm(*, dry_run: bool = False) -> list[str]:
    """n16: settle expired Swarm send leases, follow up sent handoffs' threads,
    auto-send a pending one that passes every gate (``swarm_followup.sweep``).
    Returns log lines for what changed; never raises."""
    import os

    from ..db.mongo import get_db
    from . import swarm_followup

    if not settings.swarm_slack_channel:
        return []
    repo = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    try:
        return await swarm_followup.sweep(get_db(), cwd=repo, dry_run=dry_run)
    except Exception as e:  # noqa: BLE001 — one bad Swarm sweep costs the plan sweep nothing
        logger.exception("watcher: swarm sweep raised")
        return [f"swarm sweep raised {type(e).__name__}: {e}"[:300]]


async def sweep_gap_ready(*, dry_run: bool = False) -> list[str]:
    """n51: announce intaken runs that tested nothing to the In Testing lead's
    T3 thread, once each (``gap_ready.sweep``). A watcher ``--dry-run`` makes
    it a dry run too. Returns log lines; never raises."""
    from ..db.mongo import get_db
    from . import gap_ready

    try:
        result = await gap_ready.sweep(get_db(), dry_run=True if dry_run else None)
        return result.log_lines()
    except Exception as e:  # noqa: BLE001 — never costs the plan sweep anything
        logger.exception("watcher: gap-ready sweep raised")
        return [f"gap-ready sweep raised {type(e).__name__}: {e}"[:300]]


async def sweep_retest_reentry(*, dry_run: bool = False) -> list[str]:
    """p3: queue one fresh run for a ticket whose watcher run closed as a fail
    and that came back to testing since (``retest_reentry.sweep``). A watcher
    ``--dry-run`` reads and writes nothing. Returns log lines; never raises."""
    from ..db.mongo import get_db
    from . import retest_reentry

    try:
        return (await retest_reentry.sweep(get_db(), dry_run=dry_run)).log_lines()
    except Exception as e:  # noqa: BLE001 — never costs the plan sweep anything
        logger.exception("watcher: retest sweep raised")
        return [f"retest sweep raised {type(e).__name__}: {e}"[:300]]


async def sweep_auto_rebuild(*, dry_run: bool = False) -> list[str]:
    """p3: re-queue a sweep run that closed on a wrong build once the build
    landed (``auto_rebuild.sweep``). A watcher ``--dry-run`` checks and writes
    nothing. Returns log lines; never raises."""
    from ..db.mongo import get_db
    from . import auto_rebuild

    try:
        return (await auto_rebuild.sweep(get_db(), dry_run=dry_run)).log_lines()
    except Exception as e:  # noqa: BLE001 — never costs the plan sweep anything
        logger.exception("watcher: auto-rebuild sweep raised")
        return [f"auto-rebuild sweep raised {type(e).__name__}: {e}"[:300]]


async def watch(
    *,
    projects: list[str] | None = None,
    status_name: str | None = None,
    interval_seconds: int | None = None,
    dry_run: bool = False,
    on_result=None,
    on_auto_post=None,
) -> None:
    """Sweep forever. ``on_result`` is called with each ``SweepResult``.

    A sweep that raises never kills the loop — the queue being unreadable
    for one cycle (laptop asleep, Jira blip, expired token) should cost the
    next cycle nothing.
    """
    interval = interval_seconds or settings.watch_interval_seconds
    while True:
        if not watch_schedule.is_active():
            await asyncio.sleep(interval)
            continue
        await check_tokens_if_due()
        result = posted = None
        try:
            result = await sweep_once(
                projects=projects, status_name=status_name, dry_run=dry_run
            )
            if on_result:
                on_result(result)
        except Exception:
            logger.exception("watcher: sweep raised; retrying next cycle")
        from . import auto_intake

        for line in (await auto_intake.sweep(
                projects=projects or watched_projects(), dry_run=dry_run)).log_lines():
            if line != f"auto-intake skipped {auto_intake.SKIP_DISABLED}":
                logger.warning("watcher: %s", line)
        try:
            posted = await sweep_auto_post(projects=projects, dry_run=dry_run)
            if on_auto_post:
                on_auto_post(posted)
        except Exception:
            logger.exception("watcher: auto-post sweep raised; retrying next cycle")
        for line in await sweep_swarm(dry_run=dry_run):
            logger.warning("watcher: %s", line)
        for line in await sweep_gap_ready(dry_run=dry_run):
            logger.warning("watcher: %s", line)
        for line in await sweep_retest_reentry(dry_run=dry_run):
            logger.warning("watcher: %s", line)
        for line in await sweep_auto_rebuild(dry_run=dry_run):
            logger.warning("watcher: %s", line)
        # A sweep that raised is not a heartbeat: leaving it out lets the
        # header say the watcher stopped working, which it has.
        if result is not None and posted is not None and not dry_run:
            await record_heartbeat(result, posted, interval_seconds=interval)
        await asyncio.sleep(interval)
