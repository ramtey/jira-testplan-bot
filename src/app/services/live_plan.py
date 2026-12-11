"""Which live plan counts for a ticket: one rule, read by every caller.

A ticket can have two plans live in Jira at once, its own and a group (batch)
plan covering it (``batch-plan-sits-beside-not-on-top``). Until 2026-12-11
each reader chose for itself: ``/live-plan`` returned both and the runner's
``fetch-plan.sh`` stopped to ask, while the UAT runs, the results counts and
the escaped-bug report took the own plan first and a group plan only on its
host. SK-3416/SK-3417 (plans 901, 902, 903) showed every one of those
choices at once, and a group member with no own plan counted zero results.

The rule, in order:

1. the ticket's own live plan;
2. else a live group plan the ticket hosts;
3. else a live group plan the ticket is a member of.

Live plans in the winning tier that sit in different comment slots (a
member of two groups hosted on different tickets) are ambiguous, and nothing
is counted; that is the only case a caller should ask a person which plan.
Two in one slot are a stale mark: the newer post counts, as it always did.

``pending`` answers the other half of SK-3416: 39 s before group plan 901
posted, ``fetch-plan.sh`` said "NO LIVE PLAN" and a lead ordered two needless
regenerations. A plan that is generated but not yet posted, or a generation
still running, is "pending, wait", never "no plan". So is a ticket the
watcher is holding back for a related ticket (SK-3261, 2026-12-11: held on
two sweeps, then reported "no plan posted, generated or generating").
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo import DESCENDING

from ..db import crud
from ..db.base import utcnow
from ..db.models.plan import GeneratedPlan
from ..db.models.run import Run, RunStatus
from ..repositories import plan_repository, related_hold_repository

logger = logging.getLogger(__name__)

OWN = "own"
GROUP_HOST = "group_host"
GROUP_MEMBER = "group_member"
_TIERS = (OWN, GROUP_HOST, GROUP_MEMBER)

# A run is created ``ok`` with ``latency_ms`` 0 before the model is called and
# completed with its plan after. One that has sat like that longer than this
# died mid-generation; it is not pending any more. Plans take 3-9 minutes.
GENERATION_WINDOW = timedelta(minutes=30)
# queue_watcher.PLAN_CLAIMS; named here to avoid importing the watcher.
WATCHER_PLAN_CLAIMS = "watcher_plan_claims"


class LivePlan(NamedTuple):
    """``(run, plan, role)``; unpacks and indexes like the old ``(run, plan)``."""

    run: Run
    plan: GeneratedPlan
    role: str

    @property
    def host_key(self) -> str | None:
        if self.role == OWN:
            return None
        return str(getattr(self.run, "batch_host_key", None) or "").upper() or None


@dataclass
class Resolution:
    ticket_key: str
    counted: LivePlan | None
    # Every live plan covering the ticket, counted one first.
    live: list[LivePlan] = field(default_factory=list)
    # Set when the winning tier holds plans in more than one comment slot.
    ambiguous: list[LivePlan] = field(default_factory=list)
    # What is on its way when nothing is counted yet (or an own plan that
    # would replace a counted group plan once posted). None: nothing found.
    pending: dict | None = None


def role_of(run: Run, ticket_key: str) -> str:
    """``own`` for a single-ticket run; else host or member of the group."""
    keys = [str(k).upper() for k in (run.ticket_keys or [])]
    if len(keys) <= 1:
        return OWN
    host = str(getattr(run, "batch_host_key", None) or "").upper()
    return GROUP_HOST if host and host == ticket_key.upper() else GROUP_MEMBER


def _slot(lp: LivePlan) -> object:
    """The Jira comment slot a live plan occupies, as far as this ticket goes.

    Posting keeps one live plan per slot (``mark_plan_posted_to_jira``): one
    own plan, one batch plan per host. Two live plans in one slot are a stale
    mark, and the newer post is the one in the comment. A batch recorded
    before hosts existed is identified by its tickets.
    """
    if lp.role == OWN:
        return OWN
    return lp.host_key or tuple(sorted(str(k).upper() for k in lp.run.ticket_keys or []))


def _pick(live: list[LivePlan]) -> tuple[LivePlan | None, list[LivePlan]]:
    """``live`` comes newest post first, so the first of a slot is its plan."""
    for tier in _TIERS:
        found = [lp for lp in live if lp.role == tier]
        if not found:
            continue
        slots = {}
        for lp in found:
            slots.setdefault(_slot(lp), lp)
        if len(slots) == 1:
            return found[0], []
        return None, list(slots.values())
    return None, []


async def resolve(db: AsyncIOMotorDatabase, ticket_key: str, *,
                  with_pending: bool = False) -> Resolution:
    """The full answer for ``ticket_key``: counted plan, the rest, pending."""
    key = ticket_key.upper()
    rows = await plan_repository.list_live_plans_for_ticket(db, ticket_key=key)
    live = [LivePlan(r, p, role_of(r, key)) for r, p in rows]
    counted, ambiguous = _pick(live)
    if ambiguous:
        logger.warning("live plan for %s is ambiguous: plans %s", key,
                       ", ".join(str(lp.plan.id) for lp in ambiguous))
    if counted is not None:
        live = [counted] + [lp for lp in live if lp is not counted]
    res = Resolution(ticket_key=key, counted=counted, live=live, ambiguous=ambiguous)
    if with_pending and (counted is None or counted.role != OWN) and not ambiguous:
        res.pending = await pending_plan(db, key, outranking=counted)
    return res


async def resolve_live_plan(db: AsyncIOMotorDatabase, ticket_key: str) -> LivePlan | None:
    """``(run, plan, role)`` of the plan that counts for ``ticket_key``, or None.

    Every reader of a ticket's results goes through this: the counts, the
    sign-off, the escaped-bug report, the UAT review, the Swarm handoff.
    A group member with no own plan reads the group plan's marks.
    """
    return (await resolve(db, ticket_key)).counted


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _age(then: datetime | None, now: datetime) -> str:
    then = _aware(then)
    if then is None:
        return "at an unknown time"
    secs = max(0, int((now - then).total_seconds()))
    if secs < 120:
        return f"{secs}s ago"
    if secs < 7200:
        return f"{secs // 60} min ago"
    if secs < 172800:
        return f"{secs // 3600} h ago"
    return f"{secs // 86400} days ago"


async def pending_plan(db: AsyncIOMotorDatabase, ticket_key: str, *,
                       outranking: LivePlan | None = None) -> dict | None:
    """What is on its way for ``ticket_key``, or None.

    With nothing counted: the newest plan generated for any run covering the
    ticket and not posted, else a generation in flight (a watcher lease held
    on the ticket, or a run started and not finished within
    ``GENERATION_WINDOW``), else a watcher hold for a related ticket that has
    not expired (``state: held``). With a group plan counted: only an own
    plan, generated after the group plan was posted, would change what counts.
    """
    key = ticket_key.upper()
    now = utcnow()
    run_ids = await plan_repository._run_ids_for_ticket(db, key)
    runs = {r.id: r for r in await crud.find_many(db, Run, {"_id": {"$in": run_ids}})} if run_ids else {}
    query: dict = {"run_id": {"$in": list(runs)}, "jira_comment_id": None}
    if outranking is not None:
        query["run_id"] = {"$in": [i for i, r in runs.items() if role_of(r, key) == OWN]}
        if outranking.plan.posted_at is not None:
            query["created_at"] = {"$gt": outranking.plan.posted_at}
    if query["run_id"]["$in"]:
        plan = await crud.find_one(db, GeneratedPlan, query, sort=[("created_at", DESCENDING)])
        if plan is not None:
            run = runs[plan.run_id]
            role = role_of(run, key)
            covers = ", ".join(run.ticket_keys or [])
            what = "its own plan" if role == OWN else f"group plan ({covers})"
            return {
                "state": "generated_not_posted",
                "plan_id": plan.id,
                "version": plan.version,
                "role": role,
                "ticket_keys": list(run.ticket_keys or []),
                "created_at": _aware(plan.created_at).isoformat() if plan.created_at else None,
                "message": (f"plan {plan.id}, {what}, was generated {_age(plan.created_at, now)} "
                            f"and is not posted to Jira yet"),
            }
    if outranking is not None:
        return None
    flight = await generation_in_flight(db, key, now=now)
    if flight is not None:
        return flight
    hold = await related_hold_repository.get_active(db, ticket_key=key, now=now)
    if hold is not None:
        waiting = ", ".join(hold.get("waiting_for") or []) or "a related ticket"
        until = _aware(hold.get("expires_at"))
        return {
            "state": "held",
            "waiting_for": list(hold.get("waiting_for") or []),
            "since": _aware(hold.get("since")).isoformat() if hold.get("since") else None,
            "until": until.isoformat() if until else None,
            "message": f"held for related ticket {waiting} until {_clock(until)}",
        }
    return None


def _clock(value: datetime | None) -> str:
    """A deadline as the people reading it would say it: server-local time."""
    value = _aware(value)
    if value is None:
        return "an unknown time"
    return value.astimezone().strftime("%Y-%m-%d %H:%M %Z").strip()


async def generation_in_flight(db: AsyncIOMotorDatabase, ticket_key: str, *,
                               now: datetime | None = None) -> dict | None:
    """A plan generation running for ``ticket_key`` right now, or None.

    A live watcher lease on the ticket, or a test-plan run started within
    ``GENERATION_WINDOW`` that has no plan yet. Read by ``pending_plan`` and
    by the watcher before it plans a ticket outside the queue.
    """
    key = ticket_key.upper()
    now = now or utcnow()
    claim = await db[WATCHER_PLAN_CLAIMS].find_one({"_id": key})
    if claim and claim.get("owner") and _aware(claim.get("expires_at")) and _aware(claim["expires_at"]) > now:
        return {
            "state": "generating",
            "since": _aware(claim.get("claimed_at")).isoformat() if claim.get("claimed_at") else None,
            "message": f"the watcher started generating a plan {_age(claim.get('claimed_at'), now)}",
        }
    started = await crud.find_one(
        db, Run,
        {"ticket_keys": key, "status": RunStatus.ok.value,
         "run_type": {"$in": [t.value for t in plan_repository._TEST_PLAN_RUN_TYPES]},
         "latency_ms": 0, "created_at": {"$gt": now - GENERATION_WINDOW}},
        sort=[("created_at", DESCENDING)],
    )
    if started is not None and started.id not in {p.run_id for p in await crud.find_many(
            db, GeneratedPlan, {"run_id": started.id})}:
        return {
            "state": "generating",
            "run_id": started.id,
            "since": _aware(started.created_at).isoformat() if started.created_at else None,
            "message": f"run {started.id} started generating a plan {_age(started.created_at, now)}",
        }
    return None


def describe(lp: LivePlan) -> dict:
    """The JSON a reader gets for one live plan."""
    return {
        "plan_id": lp.plan.id,
        "version": lp.plan.version,
        "role": lp.role,
        "ticket_keys": list(lp.run.ticket_keys or []),
        "batch": len(lp.run.ticket_keys or []) > 1,
        "host_key": lp.host_key,
        "posted_at": lp.plan.posted_at.isoformat() if lp.plan.posted_at else None,
    }
