"""Gap-ready (n51): tell the In Testing lead when an intaken ticket's run left cases for a gap worker.

Auto-intake (n31, ``auto_intake.py``) moves a ticket to In Testing and the
dispatcher queues its UAT run. For a backend, MCP, web or infra ticket that
run often ends ``awaiting_review`` with nothing tested: no leg could run any
case, or every leg reported every case Not Run. Until now nothing started a
gap worker for it until a person asked.

Each watcher sweep now finds such runs and announces them once, all in one
message, to a T3 thread (``WATCH_GAP_READY_THREAD_ID``, the In Testing lead)
through ``t3 thread send``, the same headless path the personal Slack bot
uses to reach T3. That lead starts read-only gap workers; nothing here
starts one, writes to Jira or Slack, or passes a ticket.

A run is announced when:

* a ticket it covers was moved by auto-intake (an ``auto_intake_events``
  row with action ``moved``) at or before the run was created;
* it is ``awaiting_review``, created within ``WATCH_GAP_READY_MAX_AGE_HOURS``;
* it has no gap marks yet (no result on leg ``gap``);
* ``uat_gap.gap`` lists at least one case a worker can try (or a manual-only
  one, which is then recorded ``not_runnable`` when nothing else is open);
* it has no ``gap_ready_dispatches`` row.

Two kinds, recorded on the dispatch row as ``kind``:

* ``zero``: nothing was tested; its counts and its recorded results have no
  pass and no failure, from any leg (n51 as first shipped);
* ``partial`` (p3, SK-3504): a dispatcher leg passed or failed at least one
  case and the gap still holds a case a worker can try. Until then nothing
  automatic filled the rest, so the only way to finish was a hand ask. Its
  line says "partial: X of Y covered, gap: ...". A run whose gap holds no case
  a worker can try (fully covered, or only cases nobody can fix by testing)
  is not announced.

Capabilities (n73): each run's line groups its open cases by what a runner
needs (``runner_capabilities``: needs-sim, needs-card-host, manual-only,
needs-vault-caps, needs-sentry). A run whose open cases ALL need a simulator,
a card host (an AI client) or a person (manual-only, SK-3371 run 292) has
nothing a read-only worker can do: it is not announced. Its dispatch row is
written with state ``not_runnable`` and the reason, so the next sweep does
not consider it again; ``--list`` shows it. A row that could not be written
is reported as such ("record failed ...; will retry next sweep"), never as
recorded.

Dedupe is that collection, keyed by run id (``_id``): a run is claimed
(insert, so two sweeps cannot both claim it) before the message is sent and
marked ``sent`` with the message and time after. A send that clearly failed
(t3 missing, non-zero exit) releases the claims, so the next sweep retries;
a send that timed out may have landed, so it is kept as ``send_unknown`` and
never resent (at most once beats twice). ``testplan gap-ready --list`` shows
the rows.

Off by default (``WATCH_GAP_READY_ENABLED``). ``WATCH_GAP_READY_DRY_RUN``
logs the message a sweep would send and writes nothing.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import subprocess
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from pymongo.errors import DuplicateKeyError

from ..config import settings
from ..db.base import utcnow
from ..db.models.uat_run import UatRun
from . import uat_gap
from .. import runner_capabilities

logger = logging.getLogger(__name__)

DISPATCHES = "gap_ready_dispatches"
INTAKE_EVENTS = "auto_intake_events"
CASE_RESULTS = "case_results"
JIRA_BROWSE = "https://skyslope.atlassian.net/browse/"

# What a dispatch announced: a run that tested nothing, or one a dispatcher
# leg covered in part (p3).
KIND_ZERO = "zero"
KIND_PARTIAL = "partial"
MAX_GAP_IDS_SHOWN = 12

STATE_CLAIMED = "claimed"
STATE_SENT = "sent"
STATE_SEND_UNKNOWN = "send_unknown"
# Recorded, never sent: every open case needs a simulator, a card host or a person (n73).
STATE_NOT_RUNNABLE = "not_runnable"
MAX_BUCKET_IDS_SHOWN = 6

SEND_TIMEOUT_SECONDS = 60

# Sweep-wide reasons nothing was sent.
SKIP_DISABLED = "disabled"
SKIP_NO_THREAD = "no_thread_configured"
SKIP_NONE_READY = "none_ready"

GUIDANCE = (
    "For each run: a read-only gap worker on its TEST cases only, and only the ones "
    "with no needs-sim, needs-card-host or manual-only label "
    "(`cd ~/jira-testplan-bot && .venv/bin/testplan uat-gap <KEY> --preflight`; record with "
    "mark-gap.sh, never mark-passed.sh).\n"
    "- 0 heavy slots: no builds, no full suites, no simulator or emulator.\n"
    "- Start a worker only while the 1-minute load (`sysctl -n vm.loadavg`, first "
    "number) is below 38.\n"
    "- Only 1 MCP-leg worker at a time (the MCP limit is 20 calls/min).\n"
    "- needs-sentry cases: run the `testplan sentry-check` command uat-gap prints (read-only); "
    "\"unknown, not checked\" is never a pass or \"none found\".\n"
    "- No Jira or Slack writes.\n"
    "- Never pass a ticket automatically; sign-off stays with Ram."
)

GapFn = Callable[[Any, UatRun], Awaitable[dict]]
SendFn = Callable[[str, str], Awaitable["SendResult"]]


@dataclass
class SendResult:
    ok: bool
    # True when the message may have landed although ok is False (a timeout).
    maybe_sent: bool = False
    detail: str | None = None


@dataclass
class ReadyRun:
    run_id: int
    ticket_key: str
    covered_keys: list[str]
    plan_id: int
    plan_version: int
    case_count: int
    worker_case_ids: list[str]
    why: str
    kind: str = KIND_ZERO
    covered: int = 0
    # {label: [case ids]} over worker_case_ids (runner_capabilities.buckets).
    buckets: dict[str, list[str]] = field(default_factory=dict)
    # The worker cases a read-only worker can run (no needs-sim / needs-card-host).
    read_only_ids: list[str] | None = None
    # Open cases a person runs (uat_gap manual_case_ids): never a worker's.
    manual_ids: list[str] = field(default_factory=list)

    @property
    def runnable(self) -> bool:
        """False when every open case needs a simulator, a card host or a person."""
        if not self.worker_case_ids:
            return False
        return self.read_only_ids is None or bool(self.read_only_ids)

    def not_runnable_reason(self) -> str:
        names = [k for k in self.buckets if k in runner_capabilities.NOT_READ_ONLY]
        return (f"all {len(self.worker_case_ids) + len(self.manual_ids)} open case(s) need "
                + " or ".join(names or ["a capability a read-only worker lacks"])
                + "; a read-only worker cannot run any")

    def capability_text(self) -> str:
        if not self.buckets:
            return ""
        parts = []
        for name, ids in self.buckets.items():
            shown = ids[:MAX_BUCKET_IDS_SHOWN]
            more = len(ids) - len(shown)
            parts.append(f"{name} {len(ids)} (" + ", ".join(f"`{c}`" for c in shown)
                         + (f", +{more} more" if more > 0 else "") + ")")
        ro = len(self.read_only_ids) if self.read_only_ids is not None else len(self.worker_case_ids)
        return f" By capability: {' · '.join(parts)}. A read-only worker can run {ro}."

    def try_text(self) -> str:
        return (f"{len(self.worker_case_ids)} a worker can try"
                + (f", {len(self.manual_ids)} manual-only for a person" if self.manual_ids else ""))

    def line(self) -> str:
        keys = [self.ticket_key] + [k for k in self.covered_keys if k != self.ticket_key]
        links = ", ".join(f"[{k}]({JIRA_BROWSE}{k})" for k in keys)
        head = f"- {links}: run {self.run_id}, plan {self.plan_id} v{self.plan_version}, "
        if self.kind == KIND_PARTIAL:
            shown = self.worker_case_ids[:MAX_GAP_IDS_SHOWN]
            more = len(self.worker_case_ids) - len(shown)
            gap = ", ".join(f"`{c}`" for c in shown) + (f" (+{more} more)" if more > 0 else "")
            return (head + f"partial: {self.covered} of {self.case_count} covered, gap: {gap} "
                    f"({self.try_text()}). {self.why}"
                    + self.capability_text())
        return (head + f"{self.case_count} cases ({self.try_text()}). "
                f"Why nothing ran: {self.why}" + self.capability_text())


@dataclass
class GapReadyResult:
    enabled: bool
    dry_run: bool
    ready: list[ReadyRun] = field(default_factory=list)
    sent: list[int] = field(default_factory=list)
    skipped: list[tuple[int, str]] = field(default_factory=list)
    # (run id, reason): not runnable by a read-only worker, not sent (n73).
    not_runnable: list[tuple[int, str]] = field(default_factory=list)
    # run id -> why its not_runnable row could not be written (retried next sweep).
    not_runnable_failed: dict[int, str] = field(default_factory=dict)
    reason: str | None = None
    message: str | None = None
    error: str | None = None

    def log_lines(self) -> list[str]:
        if self.reason == SKIP_DISABLED:
            return []
        out = []
        # Skips repeat every sweep, so only a dry run (a person asking) lists them.
        if self.dry_run:
            for run_id, why in self.skipped:
                out.append(f"gap-ready run {run_id}: skipped ({why})")
        # Each is recorded once, so this says it once.
        for run_id, why in self.not_runnable:
            failed = self.not_runnable_failed.get(run_id)
            if failed is not None:
                out.append(f"gap-ready run {run_id}: not announced, {STATE_NOT_RUNNABLE} "
                           f"(record failed: {failed}; will retry next sweep) ({why})")
            else:
                out.append(f"gap-ready run {run_id}: not announced, "
                           f"{'would be ' if self.dry_run else ''}recorded {STATE_NOT_RUNNABLE} ({why})")
        if self.reason and self.reason != SKIP_NONE_READY:
            out.append(f"gap-ready: nothing sent ({self.reason})")
        if self.dry_run and self.message:
            out.append(f"gap-ready (dry run) would send to {settings.watch_gap_ready_thread_id or '<unset>'}:")
            out.extend("  " + ln for ln in self.message.splitlines())
        elif self.sent:
            out.append(f"gap-ready: announced runs {', '.join(map(str, self.sent))} "
                       f"to {settings.watch_gap_ready_thread_id}")
        if self.error:
            out.append(f"gap-ready: {self.error}")
        return out


def _aware(dt: datetime | None) -> datetime | None:
    if isinstance(dt, datetime) and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


async def _intake_moves(db) -> dict[str, datetime]:
    """Ticket key -> earliest time auto-intake moved it."""
    out: dict[str, datetime] = {}
    async for e in db[INTAKE_EVENTS].find({"action": "moved"}, {"ticket_key": 1, "at": 1}):
        key, at = (e.get("ticket_key") or "").upper(), _aware(e.get("at"))
        if key and at and (key not in out or at < out[key]):
            out[key] = at
    return out


def _what_ran(run: UatRun, gap: dict) -> str:
    """Plain words for a partial run: what the legs decided, and why the rest is open."""
    c = run.counts if (run.counts or {}).get("passed") or (run.counts or {}).get("failed") else (
        gap.get("counts") or run.counts or {})
    open_codes = Counter(g.get("code") or "no_result" for g in gap.get("gap") or [] if g.get("worker_can_try"))
    code_text = ", ".join(f"{code} x{n}" for code, n in open_codes.most_common())
    legs = ", ".join(f"`{n}`" for n in sorted(run.legs or {})) or "none"
    return (f"Dispatcher legs {legs}: {c.get('passed', 0)} passed, {c.get('failed', 0)} failed. "
            f"Open for a worker: {code_text or 'none recorded'}")


def _why_nothing_ran(run: UatRun, gap: dict) -> str:
    """Plain words: no leg, or legs that reported every case Not Run, and the codes."""
    codes = Counter(g.get("code") or "no_result" for g in gap.get("gap") or [])
    code_text = ", ".join(f"{c} x{n}" for c, n in codes.most_common())
    legs = run.legs or {}
    if not legs:
        head = "no runner leg could take any case"
    else:
        names = ", ".join(f"`{n}` ({(l or {}).get('status') or '?'})" for n, l in sorted(legs.items()))
        head = f"{'legs' if len(legs) > 1 else 'leg'} {names} reported every case Not Run"
    if run.status_reason:
        head += f"; run status reason: {run.status_reason}"
    return f"{head}. Not Run codes: {code_text or 'none recorded'}"


async def find_ready(db, *, now: datetime | None = None, gap_fn: GapFn | None = None
                     ) -> tuple[list[ReadyRun], list[tuple[int, str]]]:
    """Runs to announce, and (run id, reason) for intaken runs left out.

    Reads only. Runs never touched by intake are not listed as skipped.
    """
    gap_fn = gap_fn or uat_gap.gap
    now = now or utcnow()
    moves = await _intake_moves(db)
    if not moves:
        return [], []
    since = now - timedelta(hours=max(1, settings.watch_gap_ready_max_age_hours))
    keys = list(moves)
    cursor = db[UatRun.__collection__].find({
        "status": "awaiting_review",
        "created_at": {"$gte": since},
        "$or": [{"ticket_key": {"$in": keys}}, {"covered_keys": {"$in": keys}}],
    }).sort("_id", 1)
    runs = [UatRun.from_doc(d) async for d in cursor]
    if not runs:
        return [], []
    ids = [r.id for r in runs]
    announced = {d["_id"] async for d in db[DISPATCHES].find({"_id": {"$in": ids}}, {"_id": 1})}
    tested = set()
    gap_marked = set()
    async for r in db[CASE_RESULTS].find(
            {"run_id": {"$in": ids}, "$or": [{"status": {"$in": ["passed", "failed"]}}, {"leg": uat_gap.GAP_LEG}]},
            {"run_id": 1, "status": 1, "leg": 1}):
        if r.get("leg") == uat_gap.GAP_LEG:
            gap_marked.add(r["run_id"])
        if r.get("status") in ("passed", "failed"):
            tested.add(r["run_id"])

    ready, skipped = [], []
    for run in runs:
        run_keys = [run.ticket_key.upper()] + [k.upper() for k in run.covered_keys or []]
        moved_at = min((moves[k] for k in run_keys if k in moves), default=None)
        created = _aware(run.created_at)
        if moved_at is None or (created and created < moved_at):
            continue  # a run from before intake moved the ticket
        if run.id in announced:
            continue  # already announced: silent, every sweep
        if run.id in gap_marked:
            skipped.append((run.id, "already has gap marks"))
            continue
        counts = run.counts or {}
        partial = bool(counts.get("passed") or counts.get("failed") or run.id in tested)
        try:
            gap = await gap_fn(db, run)
        except Exception as e:  # noqa: BLE001 — one unreadable run costs the others nothing
            logger.warning("gap-ready: gap for run %s raised: %s", run.id, e)
            skipped.append((run.id, f"gap list unreadable: {type(e).__name__}"))
            continue
        worker_ids = list(gap.get("worker_case_ids") or [])
        manual_ids = list(gap.get("manual_case_ids") or [])
        if not worker_ids and not manual_ids:
            # A partial run with nothing left a worker can try did its job: quiet.
            if not partial:
                skipped.append((run.id, "no case a gap worker can try"))
            continue
        total = int(gap.get("total_cases") or len(run.routing or {}))
        ready.append(ReadyRun(
            run_id=run.id, ticket_key=run.ticket_key.upper(),
            covered_keys=[k.upper() for k in run.covered_keys or []],
            plan_id=run.plan_id, plan_version=run.plan_version,
            case_count=total, worker_case_ids=worker_ids,
            why=_what_ran(run, gap) if partial else _why_nothing_ran(run, gap),
            kind=KIND_PARTIAL if partial else KIND_ZERO,
            covered=int(gap.get("covered") if gap.get("covered") is not None else total - len(gap.get("gap") or [])),
            buckets=dict(gap.get("capability_buckets") or {}),
            read_only_ids=(list(gap["read_only_case_ids"]) if gap.get("read_only_case_ids") is not None
                           else None),
            manual_ids=manual_ids))
    return ready, skipped


def compose(ready: list[ReadyRun]) -> str:
    """One message for every run of the sweep."""
    n = len(ready)
    partial = sum(1 for r in ready if r.kind == KIND_PARTIAL)
    if not partial:
        what = "with nothing tested by the automated runner"
    elif partial == n:
        what = "with part of the plan tested by the automated runner (partial) and a gap a worker can cover"
    else:
        what = (f"with cases left for a gap worker ({n - partial} tested nothing, "
                f"{partial} partial)")
    head = (f"[gap-ready] {n} intaken ticket run{'s' if n != 1 else ''} finished awaiting review "
            f"{what}. Please start read-only gap workers.")
    body = "\n".join(r.line() for r in ready)
    return f"{head}\n\n{body}\n\n{GUIDANCE}\n\n(Sent once per run by the Test Plan Bot watcher, n51.)"


def t3_bin() -> str:
    configured = settings.watch_gap_ready_t3_bin.strip()
    if configured:
        return configured
    home = os.path.expanduser("~/.t3/bin/t3")
    if os.path.exists(home):
        return home
    return shutil.which("t3") or "t3"


async def send_via_t3(thread_id: str, message: str) -> SendResult:
    """``t3 thread send <thread> -`` with the message on stdin. Never raises."""
    def _run() -> SendResult:
        try:
            p = subprocess.run([t3_bin(), "thread", "send", thread_id, "-"], input=message,
                               capture_output=True, text=True, timeout=SEND_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            return SendResult(ok=False, maybe_sent=True,
                              detail=f"t3 thread send timed out after {SEND_TIMEOUT_SECONDS}s")
        except OSError as e:
            return SendResult(ok=False, detail=f"t3 could not start: {e}")
        if p.returncode != 0:
            err = (p.stderr or p.stdout or "").strip()[:300]
            return SendResult(ok=False, detail=f"t3 thread send exited {p.returncode}: {err}")
        return SendResult(ok=True)

    return await asyncio.to_thread(_run)


async def sweep(db, *, dry_run: bool | None = None, force: bool = False,
                now: datetime | None = None, gap_fn: GapFn | None = None,
                send: SendFn | None = None) -> GapReadyResult:
    """One pass: find, claim, send one batch, record. Never raises.

    ``dry_run`` None follows ``WATCH_GAP_READY_DRY_RUN``. ``force`` runs it
    with the flag off (the CLI's ``--dry-run`` preview).
    """
    dry = settings.watch_gap_ready_dry_run if dry_run is None else dry_run
    result = GapReadyResult(enabled=settings.watch_gap_ready_enabled, dry_run=dry)
    if not settings.watch_gap_ready_enabled and not force:
        result.reason = SKIP_DISABLED
        return result
    thread_id = settings.watch_gap_ready_thread_id.strip()
    if not thread_id and not dry:
        result.reason = SKIP_NO_THREAD
        return result
    try:
        ready, skipped = await find_ready(db, now=now, gap_fn=gap_fn)
    except Exception as e:  # noqa: BLE001 — a bad read costs the sweep nothing
        logger.exception("gap-ready: finding runs raised")
        result.error = f"could not read runs ({type(e).__name__}: {e})"[:300]
        return result
    result.skipped = skipped
    blocked = [r for r in ready if not r.runnable]
    ready = [r for r in ready if r.runnable]
    result.not_runnable = [(r.run_id, r.not_runnable_reason()) for r in blocked]
    if not dry:
        result.not_runnable_failed = await _record_not_runnable(db, blocked, thread_id)
    if not ready:
        result.reason = SKIP_NONE_READY
        return result
    if dry:
        result.ready = ready
        result.message = compose(ready)
        return result

    batch_id = uuid.uuid4().hex
    claimed: list[ReadyRun] = []
    for r in ready:
        try:
            await db[DISPATCHES].insert_one({
                "_id": r.run_id, "run_id": r.run_id, "ticket_key": r.ticket_key,
                "covered_keys": r.covered_keys, "plan_id": r.plan_id, "plan_version": r.plan_version,
                "case_count": r.case_count, "worker_case_ids": r.worker_case_ids, "why": r.why,
                "kind": r.kind, "covered": r.covered,
                "thread_id": thread_id, "batch_id": batch_id, "state": STATE_CLAIMED,
                "claimed_at": utcnow()})
            claimed.append(r)
        except DuplicateKeyError:
            pass  # another sweep claimed it first
    if not claimed:
        result.reason = SKIP_NONE_READY
        return result
    result.ready = claimed
    result.message = compose(claimed)
    ids = [r.run_id for r in claimed]
    sent = await (send or send_via_t3)(thread_id, result.message)
    if sent.ok:
        await db[DISPATCHES].update_many(
            {"_id": {"$in": ids}},
            {"$set": {"state": STATE_SENT, "sent_at": utcnow(), "message": result.message}})
        result.sent = ids
    elif sent.maybe_sent:
        await db[DISPATCHES].update_many(
            {"_id": {"$in": ids}},
            {"$set": {"state": STATE_SEND_UNKNOWN, "error": sent.detail, "attempted_at": utcnow(),
                      "message": result.message}})
        result.error = (f"send may not have landed ({sent.detail}); runs {', '.join(map(str, ids))} "
                        f"kept as send_unknown and not resent")
    else:
        await db[DISPATCHES].delete_many({"_id": {"$in": ids}, "batch_id": batch_id})
        result.error = f"send failed ({sent.detail}); will retry next sweep"
    return result


async def _record_not_runnable(db, runs: list[ReadyRun], thread_id: str) -> dict[int, str]:
    """One ``not_runnable`` row per run, so later sweeps skip it. Never raises.

    Returns ``{run id: reason}`` for the rows that could not be written: those
    were not recorded, and the next sweep finds the run again."""
    failed: dict[int, str] = {}
    for r in runs:
        try:
            await db[DISPATCHES].insert_one({
                "_id": r.run_id, "run_id": r.run_id, "ticket_key": r.ticket_key,
                "covered_keys": r.covered_keys, "plan_id": r.plan_id, "plan_version": r.plan_version,
                "case_count": r.case_count, "worker_case_ids": r.worker_case_ids,
                "manual_case_ids": r.manual_ids, "why": r.why,
                "kind": r.kind, "covered": r.covered, "buckets": r.buckets,
                "not_runnable_reason": r.not_runnable_reason(),
                "thread_id": thread_id or None, "state": STATE_NOT_RUNNABLE, "recorded_at": utcnow()})
        except DuplicateKeyError:
            pass  # another sweep recorded it first
        except Exception as e:  # noqa: BLE001 — the next sweep tries again
            logger.warning("gap-ready: could not record run %s as not runnable: %s", r.run_id, e)
            failed[r.run_id] = f"{type(e).__name__}: {e}"[:200]
    return failed


async def list_dispatches(db, *, limit: int = 50) -> list[dict]:
    return [d async for d in db[DISPATCHES].find({}).sort("_id", -1).limit(limit)]
