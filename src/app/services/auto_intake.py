"""Auto-intake (n31): move ready tickets from the QA queue into testing.

Until now a person said "intake ready to test" and moved each ticket from
Ready to Test to In Testing by hand, assigning it to themselves. Everything
after that move was already automatic: the auto-post sweep posts the plan,
the UAT dispatcher queues a run. This makes the move itself automatic, on
each watcher sweep, for a ticket that is actually ready:

* it has a counted live plan: the same rule as ``fetch-plan.sh`` exit 0
  (``live_plan.resolve``). Pending (exit 5) waits, none (exit 3) waits, and
  two live plans of one kind (exit 2) wait for a person;
* every PR that is the ticket's change is merged. Once a PR is tagged with
  the key, only tagged PRs count (the ticket-scope own-PRs rule,
  ``source_grounding.scope_to_ticket``); a ticket whose PRs are all tagged
  with other keys keeps all of them. Declined PRs never ship and are ignored.
  An open PR (a draft included), or one whose state cannot be read, waits.
  A PR that names the key only in its commits while its title is tagged with
  another ticket (``AP-3913 fix: …``) is that ticket's, once the ticket has a
  tagged PR of its own (n60, ``build_targets._set_aside_foreign_titled``).

Pass/fail sign-off stays with a person; this only starts testing.

Writes to Jira unattended, so it is off by default
(``WATCH_AUTO_INTAKE_ENABLED``) and careful:

* Paused while the Mac is busy (1-minute load at or above
  ``watch_auto_intake_max_load``) or while the UAT backlog is full, since
  every move queues a run on this machine. At most
  ``watch_auto_intake_max_per_cycle`` moves per sweep.
* Each ticket is leased (``auto_intake_claims``) for the move, so two sweeps
  overlapping cannot both move it. Its status is read again right before the
  transition: a ticket already past Ready to Test is left alone, and so is
  one whose assignee someone changed to another person after it entered the
  queue (they took it). The developer assigning it to themselves at handoff
  is not a taker (n58).
* The transition is found by the target status's name, never by id.
* A Jira error is recorded as an error and the ticket is tried again after
  ``watch_auto_intake_retry_minutes``. It is never reported as a fact about
  the ticket.

Every move, failure and change of skip reason is an ``auto_intake_events``
row; the latest outcome per ticket is in ``auto_intake_outcomes``.
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field

from ..config import settings
from ..db.base import utcnow
from ..db.mongo import get_db
from ..jira_client import JiraClient
from ..repositories import ticket_hold_repository, ticket_lease_repository
from ..source_grounding import (
    PR_STATE_CLOSED_UNMERGED,
    PR_STATE_MERGED,
    PR_STATE_OPEN,
    classify_pr_state,
)
from . import live_plan

logger = logging.getLogger(__name__)

CLAIMS = "auto_intake_claims"
EVENTS = "auto_intake_events"
OUTCOMES = "auto_intake_outcomes"
CLAIM_LEASE_SECONDS = 300

MOVED = "moved"
WOULD_MOVE = "would_move"
SKIPPED = "skipped"
FAILED = "failed"

# Sweep-wide: nothing was looked at.
SKIP_DISABLED = "disabled"
SKIP_NO_ASSIGNEE = "no_assignee_configured"
SKIP_NO_STATUSES = "no_statuses_configured"
SKIP_MAC_BUSY = "mac_busy"
SKIP_UAT_BACKLOG = "uat_backlog"
# Per ticket.
SKIP_CAP_REACHED = "cycle_cap_reached"
SKIP_ON_HOLD = "on_hold"
SKIP_NO_PLAN = "no_plan"
SKIP_PLAN_PENDING = "plan_pending"
SKIP_PLAN_AMBIGUOUS = "plan_ambiguous"
SKIP_NO_PR = "no_pr"
SKIP_PR_OPEN = "pr_open"
SKIP_PR_UNKNOWN = "pr_state_unknown"
SKIP_PRS_UNREADABLE = "prs_unreadable"
SKIP_NOT_IN_QUEUE = "not_in_queue"
SKIP_TAKEN = "taken_by_someone_else"
SKIP_IN_PROGRESS = "intake_in_progress"
SKIP_RETRY_LATER = "retry_later"
FAIL_NO_TRANSITION = "no_transition"
FAIL_JIRA_ERROR = "jira_error"
FAIL_ASSIGN = "assign_failed"
FAIL_NOT_VERIFIED = "move_not_verified"
FAIL_CHECK = "check_failed"

# Reasons the watch log spells out for a person.
REASON_LABEL = {
    SKIP_DISABLED: "WATCH_AUTO_INTAKE_ENABLED is off",
    SKIP_NO_ASSIGNEE: "WATCH_AUTO_INTAKE_ASSIGNEE_ACCOUNT_ID is not set",
    SKIP_NO_STATUSES: "WATCH_STATUS or AUTO_POST_STATUS is empty",
    SKIP_MAC_BUSY: "the Mac is busy",
    SKIP_UAT_BACKLOG: "the UAT backlog is full",
    SKIP_CAP_REACHED: "per-sweep cap reached",
    SKIP_ON_HOLD: "on hold",
    SKIP_NO_PLAN: "no live plan",
    SKIP_PLAN_PENDING: "plan pending",
    SKIP_PLAN_AMBIGUOUS: "two live plans of one kind; a person picks",
    SKIP_NO_PR: "no merged PR",
    SKIP_PR_OPEN: "a PR is still open",
    SKIP_PR_UNKNOWN: "a PR's state could not be read",
    SKIP_PRS_UNREADABLE: "Jira's development panel did not answer",
    SKIP_NOT_IN_QUEUE: "no longer in the queue",
    SKIP_TAKEN: "someone else took it",
    SKIP_IN_PROGRESS: "another sweep is moving it",
    SKIP_RETRY_LATER: "last attempt failed; retrying later",
}


@dataclass
class IntakeOutcome:
    ticket_key: str
    action: str
    reason: str | None = None
    detail: str | None = None
    # Where the PRs the gate judged came from: dev_panel, comment (pasted in
    # the description or a comment) or none. None when the gate did not run.
    pr_source: str | None = None

    def log_line(self) -> str:
        """``auto-intake <KEY>: moved`` / ``skipped <reason>`` / ``failed <reason>``."""
        head = f"auto-intake {self.ticket_key}: {self.action}"
        if self.reason:
            head += f" {self.reason}"
        if self.detail:
            head += f" ({self.detail})"
        if self.pr_source and self.pr_source != PR_SOURCE_DEV_PANEL:
            head += f" [PRs: {self.pr_source}]"
        return head


@dataclass
class AutoIntakeResult:
    outcomes: list[IntakeOutcome] = field(default_factory=list)
    # Why nothing was looked at this sweep (disabled, busy, backlog), or None.
    paused: str | None = None
    paused_detail: str | None = None
    queue_error: str | None = None
    scanned: int = 0
    note: str | None = None

    @property
    def moved(self) -> list[IntakeOutcome]:
        return [o for o in self.outcomes if o.action in (MOVED, WOULD_MOVE)]

    def log_lines(self) -> list[str]:
        lines = [f"auto-intake note: {self.note}"] if self.note else []
        if self.paused:
            line = f"auto-intake skipped {self.paused}"
            if self.paused_detail:
                line += f" ({self.paused_detail})"
            lines.append(line)
        if self.queue_error:
            lines.append(f"auto-intake could not read the queue: {self.queue_error}")
        lines.extend(o.log_line() for o in self.outcomes)
        return lines


def mac_load() -> float | None:
    from .qa_router import mac_load as _load

    return _load()


async def _uat_backlog(db) -> int:
    from ..db.models.uat_run import UatRun

    return await db[UatRun.__collection__].count_documents(
        {"status": {"$in": ["queued", "waiting_for_build", "running"]}})


# ---------------------------------------------------------------------------
# Gates
# ---------------------------------------------------------------------------

async def _plan_gate(db, key: str) -> IntakeOutcome | None:
    """None when a plan counts for `key` (fetch-plan.sh exit 0), else the skip."""
    res = await live_plan.resolve(db, key, with_pending=True)
    if res.ambiguous:
        ids = ", ".join(str(lp.plan.id) for lp in res.ambiguous)
        return IntakeOutcome(key, SKIPPED, SKIP_PLAN_AMBIGUOUS, f"plans {ids}")
    if res.counted is not None:
        return None
    if res.pending:
        return IntakeOutcome(key, SKIPPED, SKIP_PLAN_PENDING, res.pending.get("message"))
    return IntakeOutcome(key, SKIPPED, SKIP_NO_PLAN)


def _counted_prs(prs: list[dict], key: str) -> list[dict]:
    """The PRs that are the ticket's change: those tagged with its key once
    one is, else every linked PR (other-key-only tickets keep theirs)."""
    from ..build_targets import IMPLEMENTS

    own = [p for p in prs if p.get("ticket_match") in IMPLEMENTS]
    return own or prs


def _open_or_draft(pr: dict) -> bool:
    return (classify_pr_state(pr) == PR_STATE_OPEN
            or ((pr.get("status") or "").upper() == "DRAFT" and not pr.get("merged_at")))


def _pr_label(pr: dict) -> str:
    from ..source_grounding import pr_number

    n = pr_number(pr)
    repo = pr.get("repository") or ""
    return f"{repo}#{n}" if n else (pr.get("url") or "a PR")


PR_SOURCE_DEV_PANEL = "dev_panel"
PR_SOURCE_COMMENT = "comment"  # the description or a comment (pr_links)
PR_SOURCE_NONE = "none"
# No PR anywhere, and the deliverable is a linked doc (n57, doc_deliverable).
PR_SOURCE_NONE_DOC_ONLY = "none_doc_only"


def _is_spike(issue_type: str | None) -> bool:
    return (issue_type or "").strip().lower() == "spike"


async def _comment_pr(github, url: str) -> dict:
    """A PR dict, in the dev panel's shape, for a PR pasted in the ticket.

    One metadata read. A read that fails is ``UNREADABLE`` (the gate then
    waits, fails closed), never a guess at merged or open.
    """
    from ..pr_links import PR_URL_RE

    m = PR_URL_RE.search(url)
    pr: dict = {"url": url, "repository": f"{m.group(1)}/{m.group(2)}" if m else None,
                "number": int(m.group(3)) if m else None, "source": PR_SOURCE_COMMENT}
    meta = await github.fetch_pr_metadata(url)
    if not isinstance(meta, dict):
        pr["status"] = "UNREADABLE"
        return pr
    pr["title"] = meta.get("title")
    pr["source_branch"] = (meta.get("head") or {}).get("ref")
    if meta.get("merged_at"):
        pr["merged_at"] = meta["merged_at"]
        pr["status"] = "MERGED"
    elif (meta.get("state") or "").lower() == "open":
        pr["status"] = "OPEN"
    elif (meta.get("state") or "").lower() == "closed":
        pr["status"] = "DECLINED"
    else:
        pr["status"] = "UNREADABLE"
    return pr


async def _pr_gate(jira: JiraClient, key: str, issue_id: str | None,
                   issue_type: str | None = None) -> tuple[IntakeOutcome | None, str]:
    """``(skip, pr_source)``: skip is None when every PR that is the ticket's
    change has merged; pr_source says where the PRs were read from
    (``dev_panel``, ``comment`` or ``none``).

    Reads Jira's development panel without GitHub enrichment, then asks
    GitHub (one metadata read) only about PRs Jira still calls open, since
    its mirror lags. A panel that did not answer is "could not tell", never
    "no PR". An empty panel falls back to PR links pasted in the description
    and comments (``pr_links``: the team's orgs only), each read from GitHub;
    a failed Jira read there raises (the sweep records check_failed). A Spike
    with no PR anywhere passes: its outcome is tested from its spec. A Spike
    with PRs is gated like any ticket. A doc-only ticket (n57: no PR anywhere,
    a doc deliverable named and a Confluence or Google doc linked) passes with
    ``pr_source`` ``none_doc_only``; any PR at all keeps the gates below.
    """
    from dataclasses import asdict

    from ..github_client import GitHubClient
    from . import plan_service

    if not issue_id:
        issue_id = await jira._get_issue_internal_id(key)
    pr_objs, unavailable = await jira.get_issue_pull_requests(issue_id, key)
    if unavailable:
        return IntakeOutcome(key, SKIPPED, SKIP_PRS_UNREADABLE), PR_SOURCE_DEV_PANEL
    prs = [asdict(p) for p in pr_objs]
    source = PR_SOURCE_DEV_PANEL
    github = None
    if not prs:
        urls = await jira.get_text_linked_pr_urls(key)
        if urls:
            github = GitHubClient()
            prs = [await _comment_pr(github, u) for u in urls]
            source = PR_SOURCE_COMMENT
    if not prs:
        if _is_spike(issue_type):
            return None, PR_SOURCE_NONE
        if await jira.get_doc_only_links(key):
            return None, PR_SOURCE_NONE_DOC_ONLY
        return (IntakeOutcome(key, SKIPPED, SKIP_NO_PR,
                              "no PR in the development panel, description or comments"),
                PR_SOURCE_NONE)
    await plan_service._annotate_ticket_match({"pull_requests": prs}, [key.upper()])
    counted = _counted_prs(prs, key)

    for pr in counted:
        if (source != PR_SOURCE_DEV_PANEL or not _open_or_draft(pr)
                or not pr.get("url")):
            continue  # comment PRs were read from GitHub already
        github = github or GitHubClient()
        meta = await github.fetch_pr_metadata(pr["url"])
        if meta is None:
            pr["status"] = "UNREADABLE"
        elif meta.get("merged_at"):
            pr["merged_at"] = meta["merged_at"]
        elif (meta.get("state") or "").lower() == "closed":
            pr["status"] = "DECLINED"
        elif (meta.get("state") or "").lower() == "open":
            pr["status"] = "DRAFT" if meta.get("draft") else "OPEN"

    def skip(reason: str, detail: str | None) -> tuple[IntakeOutcome, str]:
        return IntakeOutcome(key, SKIPPED, reason, detail), source

    # A draft is an open PR whose state was read (Jira's panel says DRAFT),
    # never "could not be read".
    states = {id(p): PR_STATE_OPEN if _open_or_draft(p) else classify_pr_state(p) for p in counted}
    live = [p for p in counted if states[id(p)] != PR_STATE_CLOSED_UNMERGED]
    open_ = [p for p in live if states[id(p)] == PR_STATE_OPEN]
    unknown = [p for p in live if states[id(p)] not in (PR_STATE_OPEN, PR_STATE_MERGED)]
    if open_:
        return skip(SKIP_PR_OPEN, ", ".join(map(_pr_label, open_)))
    if unknown:
        return skip(SKIP_PR_UNKNOWN, ", ".join(map(_pr_label, unknown)))
    if not live:
        return skip(SKIP_NO_PR, "every linked PR was declined")
    return None, source


def _developers(snap: dict) -> set[str]:
    """The ticket's developer, as the changelog shows them: whoever moved it
    into the queue and whoever was last assigned up to that move."""
    return {a for a in (snap.get("entered_by_account_id"),
                        snap.get("prior_assignee_account_id")) if a}


def _taken_by(snap: dict, assignee: str) -> str | None:
    """Who took the ticket, when its current assignee is someone other than
    `assignee` whom a person set after it entered the queue; else None.

    The assignee it arrived with (the developer handing it over) is not a
    taker: changing that is exactly what intake does.

    Nor is the developer re-assigning it to themselves at handoff (n58): many
    developers move a ticket to Ready to Test and then assign it to themselves
    in a separate changelog entry a second later (SK-3488, SK-3492). When every
    assignee change since the move was made by the person who moved it in, and
    the ticket now sits with the developer (that mover, or whoever was last
    assigned up to the move), it is a handoff. There is no time window: the
    mover assigning themselves five minutes later is still not a QA claim; a
    developer who wants it back moves it out of the queue. Anyone else
    touching the assignee (even the prior assignee, who may be a QA it bounced
    from), or the mover handing it to someone who is not the developer
    (another QA), is a claim.
    """
    current = snap.get("assignee_account_id")
    if not current or current == assignee:
        return None
    changes = snap.get("assignee_changes") or []
    if not changes or changes[-1].get("to_account_id") != current:
        return None
    mover = snap.get("entered_by_account_id")
    if (mover and current in _developers(snap)
            and all(c.get("by_account_id") == mover for c in changes)):
        return None
    last = changes[-1]
    by = last.get("by") or "someone"
    return f"{by} assigned it to {last.get('to_name') or current} at {last.get('at')}"


def _find_transition(transitions: list[dict], target: str) -> dict | None:
    want = target.strip().lower()
    for t in transitions:
        if ((t.get("to") or {}).get("name") or "").strip().lower() == want:
            return t
    for t in transitions:
        if (t.get("name") or "").strip().lower() == want:
            return t
    return None


def _error(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}"[:300]


# ---------------------------------------------------------------------------
# Recording
# ---------------------------------------------------------------------------

async def _record(db, outcome: IntakeOutcome, *, dry_run: bool) -> None:
    """Latest outcome per ticket; an event for every move or failure and for
    each change of skip reason (a skip repeats every five minutes, so one row
    per sweep would bury the week). Never raises; a dry run writes nothing."""
    if dry_run:
        return
    try:
        from pymongo import ReturnDocument

        row = {"action": outcome.action, "reason": outcome.reason, "detail": outcome.detail,
               "pr_source": outcome.pr_source}
        before = await db[OUTCOMES].find_one_and_update(
            {"_id": outcome.ticket_key.upper()},
            {"$set": {**row, "at": utcnow()}},
            upsert=True,
            return_document=ReturnDocument.BEFORE,
        )
        changed = (before is None or before.get("action") != outcome.action
                   or before.get("reason") != outcome.reason)
        if outcome.action in (MOVED, FAILED) or changed:
            await db[EVENTS].insert_one(
                {**row, "ticket_key": outcome.ticket_key.upper(), "at": utcnow()})
    except Exception:
        logger.exception("auto-intake: could not record %s for %s",
                         outcome.action, outcome.ticket_key)


# ---------------------------------------------------------------------------
# One ticket
# ---------------------------------------------------------------------------

async def _check(jira: JiraClient, db, key: str, *, queue: str,
                 assignee: str) -> tuple[IntakeOutcome | None, dict | None]:
    """Every gate short of the move: ``(skip, None)`` or ``(None, snapshot)``."""
    if await ticket_hold_repository.get_hold(db, ticket_key=key):
        return IntakeOutcome(key, SKIPPED, SKIP_ON_HOLD), None
    skip = await _plan_gate(db, key)
    if skip:
        return skip, None
    snap = await jira.intake_snapshot(key, queue)
    if (snap.get("status") or "").strip().lower() != queue.strip().lower():
        return IntakeOutcome(key, SKIPPED, SKIP_NOT_IN_QUEUE, f"now {snap.get('status')}"), None
    taken = _taken_by(snap, assignee)
    if taken:
        return IntakeOutcome(key, SKIPPED, SKIP_TAKEN, taken), None
    skip, source = await _pr_gate(jira, key, snap.get("issue_id"), snap.get("issue_type"))
    if skip:
        skip.pr_source = source
        return skip, None
    return None, {**snap, "pr_source": source}


async def _move(jira: JiraClient, key: str, *, queue: str, target: str,
                assignee: str) -> IntakeOutcome:
    """Re-read, transition by name, assign, verify. Raises on a Jira error."""
    # Read again right before writing: the gates above took seconds, and a
    # person may have moved or taken the ticket meanwhile.
    snap = await jira.intake_snapshot(key, queue)
    if (snap.get("status") or "").strip().lower() != queue.strip().lower():
        return IntakeOutcome(key, SKIPPED, SKIP_NOT_IN_QUEUE, f"now {snap.get('status')}")
    taken = _taken_by(snap, assignee)
    if taken:
        return IntakeOutcome(key, SKIPPED, SKIP_TAKEN, taken)
    transitions = await jira.list_transitions(key)
    t = _find_transition(transitions, target)
    if t is None:
        available = sorted({(x.get("to") or {}).get("name") for x in transitions
                            if (x.get("to") or {}).get("name")})
        return IntakeOutcome(key, FAILED, FAIL_NO_TRANSITION,
                             f"Jira offers no transition to {target} from {queue}; "
                             f"available: {', '.join(available) or 'none'}")
    await jira.transition_issue(key, str(t["id"]))
    try:
        if snap.get("assignee_account_id") != assignee:
            await jira.assign_issue(key, assignee)
    except Exception as e:
        logger.exception("auto-intake: %s moved but not assigned", key)
        return IntakeOutcome(key, FAILED, FAIL_ASSIGN,
                             f"moved to {target}; assigning it raised {_error(e)}")
    try:
        now = await jira.get_issue_status(key)
    except Exception as e:
        return IntakeOutcome(key, MOVED, None,
                             f"to {target}, assigned; the check read afterwards raised {_error(e)}")
    if (now or "").strip().lower() != target.strip().lower():
        return IntakeOutcome(key, FAILED, FAIL_NOT_VERIFIED,
                             f"Jira accepted the transition but the ticket reads {now}")
    return IntakeOutcome(key, MOVED, None, f"to {target}, assigned")


async def _intake_one(jira: JiraClient, db, key: str, *, queue: str, target: str,
                      assignee: str, dry_run: bool) -> IntakeOutcome:
    owner = f"auto-intake-{uuid.uuid4().hex[:12]}"
    if not dry_run:
        claimed = await ticket_lease_repository.claim(
            db[CLAIMS], ticket_key=key, owner=owner, lease_seconds=CLAIM_LEASE_SECONDS)
        if not claimed:
            held = await db[CLAIMS].find_one({"_id": key.upper()}) or {}
            if held.get("owner"):
                return IntakeOutcome(key, SKIPPED, SKIP_IN_PROGRESS)
            until = held.get("expires_at")
            return IntakeOutcome(key, SKIPPED, SKIP_RETRY_LATER,
                                 f"until {until.isoformat(timespec='minutes')}" if until else None)
    cooldown = 0.0
    try:
        try:
            skip, snap = await _check(jira, db, key, queue=queue, assignee=assignee)
        except Exception as e:
            # Could not ask (Jira, GitHub or the database): says nothing
            # about the ticket. Tried again next sweep.
            logger.warning("auto-intake: checks for %s raised", key, exc_info=True)
            return IntakeOutcome(key, FAILED, FAIL_CHECK, f"could not check: {_error(e)}")
        if skip:
            return skip
        pr_source = (snap or {}).get("pr_source")
        if dry_run:
            return IntakeOutcome(key, WOULD_MOVE, None, f"to {target}, assigned",
                                 pr_source=pr_source)
        try:
            out = await _move(jira, key, queue=queue, target=target, assignee=assignee)
            out.pr_source = pr_source
        except Exception as e:
            logger.warning("auto-intake: moving %s raised", key, exc_info=True)
            cooldown = settings.watch_auto_intake_retry_minutes / 60
            return IntakeOutcome(
                key, FAILED, FAIL_JIRA_ERROR,
                f"Jira call failed, retrying in {settings.watch_auto_intake_retry_minutes} min: "
                f"{_error(e)}")
        if out.action == FAILED:
            cooldown = settings.watch_auto_intake_retry_minutes / 60
        return out
    finally:
        if not dry_run:
            try:
                await ticket_lease_repository.release(
                    db[CLAIMS], ticket_key=key, owner=owner, cooldown_hours=cooldown)
            except Exception:
                logger.exception("auto-intake: could not release the lease on %s", key)


# ---------------------------------------------------------------------------
# The sweep
# ---------------------------------------------------------------------------

async def sweep(*, projects: list[str], dry_run: bool = False,
                max_moves: int | None = None, jira: JiraClient | None = None,
                keys: list[str] | None = None) -> AutoIntakeResult:
    """One intake pass over `projects`' queue. Never raises.

    ``keys`` replaces the queue read with exactly these tickets; each still
    passes every gate, including "still in the queue".

    A dry run checks every gate, writes nothing (no lease, no event, no Jira
    write) and runs whether or not intake is enabled, so it can be previewed
    before it is turned on.
    """
    result = AutoIntakeResult()
    if not settings.watch_auto_intake_enabled and not dry_run:
        result.paused = SKIP_DISABLED
        return result
    assignee = (settings.watch_auto_intake_assignee_account_id or "").strip()
    if not assignee and not dry_run:
        result.paused = SKIP_NO_ASSIGNEE
        return result
    jira = jira or JiraClient()
    if not assignee:
        # Preview only: judge "someone else took it" against the account the
        # bot's Jira token belongs to, and say so.
        try:
            assignee = await jira.get_my_account_id()
        except Exception as e:
            result.paused = SKIP_NO_ASSIGNEE
            result.paused_detail = f"and the token's own account could not be read: {_error(e)}"
            return result
        result.note = "dry run with no assignee set: judged against the Jira token's own account"
    queue = (settings.watch_status or "").strip()
    target = (settings.auto_post_status or "").strip()
    if not queue or not target:
        result.paused = SKIP_NO_STATUSES
        return result
    load = mac_load()
    if load is not None and load >= settings.watch_auto_intake_max_load:
        result.paused = SKIP_MAC_BUSY
        result.paused_detail = f"1-minute load {load:.1f} >= {settings.watch_auto_intake_max_load:g}"
        return result

    try:
        db = get_db()
        cap = settings.watch_auto_intake_max_uat_backlog
        if cap > 0:
            backlog = await _uat_backlog(db)
            if backlog >= cap:
                result.paused = SKIP_UAT_BACKLOG
                result.paused_detail = f"{backlog} UAT runs queued or running, limit {cap}"
                return result
    except Exception as e:
        logger.exception("auto-intake: could not read the UAT backlog")
        result.paused = FAIL_CHECK
        result.paused_detail = f"could not read the UAT backlog: {_error(e)}"
        return result

    wanted = [k.upper() for k in keys or []]
    keys = list(dict.fromkeys(wanted))
    errors = []
    for project in ([] if wanted else projects):
        try:
            rows = await jira.search_project_issues(project, queue)
        except Exception as e:
            errors.append(f"{project}: {_error(e)}")
            logger.error("auto-intake: could not read %s %r: %s", project, queue, e)
            continue
        keys.extend(r.key for r in rows if r.key not in keys)
    result.queue_error = "; ".join(errors) or None
    result.scanned = len(keys)

    budget = settings.watch_auto_intake_max_per_cycle if max_moves is None else max_moves
    for key in keys:
        if len(result.moved) >= budget:
            outcome = IntakeOutcome(key, SKIPPED, SKIP_CAP_REACHED)
        else:
            try:
                outcome = await _intake_one(jira, db, key, queue=queue, target=target,
                                            assignee=assignee, dry_run=dry_run)
            except Exception as e:  # the lease itself (the database): retried next sweep
                logger.exception("auto-intake: %s raised", key)
                outcome = IntakeOutcome(key, FAILED, FAIL_CHECK, f"could not check: {_error(e)}")
        result.outcomes.append(outcome)
        await _record(db, outcome, dry_run=dry_run)
    return result
