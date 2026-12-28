"""Who tests a ticket that enters testing: the local runner, Swarm, or both (goal N1).

The queue watcher already queues a UAT run when a ticket enters testing with
its own plan live (``queue_watcher._queue_uat_run``, UAT_AUTO_QUEUE). This
module sits in front of that queueing and decides, once per plan version,
where the plan's open cases go:

* **local**: the local runner (``uat_runs.queue_run``, exactly as before);
* **swarm**: an outside human test team ("Swarm") that has logins for some
  web products. Swarm gets a handoff the bot builds (``swarm_handoff``) and
  Ram approves; nothing is ever sent on its own;
* **both**: Swarm takes the web cases it can run and the local runner is
  queued too.

Rules decide, cheapest first, and the first that fires wins (``RULES``):

R0  nothing open (every case passed or unit-tested)    -> local
R1  no open case is a web case Swarm has a login for   -> local
R2  Swarm is busy with another ticket                  -> local
R3  the ticket is risky                                -> both
R4  every open case is one Swarm can run, <= max cases -> swarm
R5  Swarm can run some cases and the Mac is loaded     -> both, local run deferred
R6  Swarm can run some cases, the rest it cannot       -> both

**Risky** means any of: an open security negative test, an open case taken
from a product risk profile (its title carries a known
``[<product> risk profile · <id>]`` tag), at least TEST_ROUTE_RISKY_REPOS repos
changed, or at least TEST_ROUTE_RISKY_CASES open cases. Each is a signal the
bot already has; the route stores which ones fired.

**Swarm-eligible** case: an open case on the ``web_ui`` surface (or a
regression line whose repos are all web repos), whose repo one of the
SWARM_LOGINS covers, that names no product in SWARM_MISSING_LOGINS. More
than SWARM_MAX_CASES eligible cases also sends the full run to the local
runner (both).

**Swarm busy**: another ticket's handoff being sent or sent and awaiting
results, within SWARM_RESULT_WAIT_HOURS, or awaiting approval, within
SWARM_PENDING_HOLD_HOURS (pilot rule: one ticket at a time). A blocked or
build_failed handoff never holds the slot (`slot_windows`).

A small model (TEST_ROUTE_MODEL) is asked only about cases the rules cannot
place: a case with no surface, or a web case with no repo and no product named
when more than one login could apply. The route records ``decided_by`` (rules
or rules+haiku) and what the model said. When the model call fails, those
cases stay with the local runner and the route says so: a failed call is
never read as an answer.

The decision is stored in Mongo ``test_routes`` (one document per ticket and
plan, ``_id`` "<KEY>:<plan_id>", so two sweeps cannot both decide), shown in
the UI (``GET /tickets/{key}/test-route``) and printed by the watcher.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from motor.motor_asyncio import AsyncIOMotorDatabase

from ..build_targets import short_name, targets_for_case
from ..config import settings
from ..db.base import utcnow
from . import progress_key as progress_key_service

logger = logging.getLogger(__name__)

COLLECTION = "test_routes"

LOCAL, SWARM, BOTH = "local", "swarm", "both"
ROUTE_LABELS = {LOCAL: "Local runner", SWARM: "Swarm", BOTH: "Swarm + local runner"}


def slot_windows() -> dict[str, float]:
    """The one rule for what holds Swarm's one slot, in hours per handoff state
    (n23): a handoff sent and awaiting results holds it for
    ``SWARM_RESULT_WAIT_HOURS`` from that state; one awaiting approval for at
    most ``SWARM_PENDING_HOLD_HOURS`` from when it was built. One being sent
    holds it for its send lease (``SWARM_SEND_LEASE_MINUTES``, n16): a crash
    mid-send used to hold the slot for the full 48h. One whose send could not
    be confirmed (``needs_check``: the post may have landed) holds it like an
    unapproved one until a person or the next DM read settles it. A
    ``blocked`` or ``build_failed`` handoff was never sent and never holds it
    (SK-3325's blocked handoff routed SK-3261 local for a day). The router,
    the Send button and auto-send all ask `swarm_busy`, so they cannot
    disagree."""
    return {"pending_approval": settings.swarm_pending_hold_hours,
            "sending": settings.swarm_send_lease_minutes / 60,
            "needs_check": settings.swarm_pending_hold_hours,
            "sent": settings.swarm_result_wait_hours}


WEB, MOBILE, API, CLI, MANUAL, UNKNOWN = "web", "mobile", "api", "cli", "manual", "unknown"
_SURFACE_PLATFORM = {"web_ui": WEB, "mobile": MOBILE, "backend_http": API, "cli": CLI,
                     "manual_only": MANUAL}
_TARGET_PLATFORM = {"web": WEB, "ios": MOBILE, "android": MOBILE, "backend": API}
_PLATFORMS = (WEB, MOBILE, API, CLI, MANUAL, UNKNOWN)
_PLATFORM_WORDS = {MOBILE: "mobile", API: "API", CLI: "CLI", MANUAL: "manual-only", UNKNOWN: "unplaced"}

# Out-of-scope reasons, in the order the handoff lists them.
WHY_PASSED = "already passed"
WHY_UNIT = "covered by a unit test"
WHY_OVER_LIMIT = "over Swarm's case limit; the local run covers it"


def swarm_configured() -> bool:
    return bool(settings.swarm_logins)


def mac_load() -> float | None:
    """The 1-minute load average, or None where the OS cannot say."""
    try:
        return os.getloadavg()[0]
    except (OSError, AttributeError):
        return None


# ---------------------------------------------------------------------------
# Per case
# ---------------------------------------------------------------------------


def _case_text(item: Any) -> str:
    if isinstance(item, str):
        return item
    if not isinstance(item, dict):
        return ""
    parts = [item.get(k) for k in ("title", "preconditions", "expected", "test_data", "credentials",
                                     "environment", "trigger")]
    parts += [s for s in item.get("steps") or [] if isinstance(s, str)]
    return " ".join(p for p in parts if isinstance(p, str))


def _missing_login(text: str) -> str | None:
    for product, pattern in (settings.swarm_missing_logins or {}).items():
        try:
            if re.search(pattern, text):
                return product
        except re.error:
            logger.warning("SWARM_MISSING_LOGINS pattern for %s is not a regex: %r", product, pattern)
    return None


def _login_for_repo(repo: str | None) -> str | None:
    for label, conf in (settings.swarm_logins or {}).items():
        if repo and repo in (conf.get("repos") or []):
            return label
    return None


def _logins_mentioned(text: str) -> list[str]:
    out = []
    for label, conf in (settings.swarm_logins or {}).items():
        for pattern in conf.get("mentions") or []:
            try:
                if re.search(pattern, text):
                    out.append(label)
                    break
            except re.error:
                logger.warning("SWARM_LOGINS mention for %s is not a regex: %r", label, pattern)
    return out


def classify_case(c: dict, targets: list[dict]) -> dict:
    """Where one case can run: ``{"platform", "repos", "login", "why", "ambiguous"}``.

    ``login`` is set only for a Swarm-eligible case; ``why`` says why a web
    case is not; ``ambiguous`` marks a case the rules cannot place.
    """
    item = c.get("case")
    case = item if isinstance(item, dict) else {"title": item}
    repos = [t["repo"] for t in targets_for_case(case, targets)]
    out = {"platform": UNKNOWN, "repos": repos, "login": None, "why": None, "ambiguous": False}
    text = _case_text(item)
    if isinstance(item, dict):
        surface = (item.get("surface") or "").strip().lower()
        platform = _SURFACE_PLATFORM.get(surface)
        if platform is None:
            out["ambiguous"] = True
            return out
    else:
        plats = {_TARGET_PLATFORM.get(t.get("platform"), UNKNOWN) for t in targets
                 if t["repo"] in repos}
        if len(plats) != 1 or UNKNOWN in plats:
            out["ambiguous"] = True
            return out
        platform = plats.pop()
    out["platform"] = platform
    if platform != WEB:
        return out
    product = _missing_login(text)
    if product:
        out["why"] = f"needs a {product} login Swarm does not have"
        return out
    if repos:
        login = _login_for_repo(repos[0])
        if login is None:
            out["why"] = f"no Swarm login covers {short_name(repos[0])}"
        out["login"] = login
        return out
    named = _logins_mentioned(text)
    if len(named) == 1:
        out["login"] = named[0]
    elif len(settings.swarm_logins or {}) == 1 and not named:
        out["login"] = next(iter(settings.swarm_logins))
    else:
        out["ambiguous"] = True
    return out


# ---------------------------------------------------------------------------
# The small-model fallback
# ---------------------------------------------------------------------------

ROUTE_TOOL = {
    "name": "report_case_routes",
    "description": "Say where each test case runs and which named login it needs.",
    "input_schema": {
        "type": "object",
        "properties": {
            "cases": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "platform": {"type": "string",
                                     "enum": [WEB, MOBILE, API, CLI, MANUAL, UNKNOWN]},
                        "login": {"type": ["string", "null"],
                                  "description": "One of the given login labels, or null"},
                    },
                    "required": ["id", "platform"],
                },
            },
        },
        "required": ["cases"],
    },
}

ROUTE_SYSTEM = (
    "You place manual QA test cases. For each case say where a tester runs it: web (a browser), "
    "mobile (an iOS or Android app), api (HTTP requests), cli, manual (no screen or tool, e.g. an "
    "email or app store page) or unknown. For a web case, name the one login label it needs from "
    "the list given, or null when none fits or you cannot tell. Answer only with the tool."
)


async def ask_model(cases: list[dict], *, llm: Any = None) -> dict:
    """``{"model", "cases": {id: {"platform", "login"}}, "cost_usd"}`` for the
    ambiguous `cases`. Raises on any failure; the caller records it."""
    from ..llm_client import ClaudeClient
    from . import llm_usage

    client = llm or ClaudeClient()
    logins = {label: {"base_url": conf.get("base_url"), "repos": conf.get("repos") or []}
              for label, conf in (settings.swarm_logins or {}).items()}
    payload = {
        "logins": logins,
        "products_without_login": sorted(settings.swarm_missing_logins or {}),
        "cases": [{"id": c["id"], "text": _case_text(c.get("case"))[:1500]} for c in cases],
    }
    model = settings.test_route_model
    data = await client._post_messages(
        {"model": model, "max_tokens": 1024, "system": ROUTE_SYSTEM,
         "messages": [{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
         "tools": [ROUTE_TOOL], "tool_choice": {"type": "tool", "name": ROUTE_TOOL["name"]}},
        timeout=30.0,
    )
    block = next((b for b in data.get("content") or [] if b.get("type") == "tool_use"), None)
    if block is None:
        raise ValueError("the model answered without the routing tool")
    wanted = {c["id"] for c in cases}
    out = {}
    for row in (block.get("input") or {}).get("cases") or []:
        cid = row.get("id")
        if cid not in wanted:
            continue
        platform = row.get("platform") if row.get("platform") in _PLATFORMS else UNKNOWN
        login = row.get("login") if row.get("login") in (settings.swarm_logins or {}) else None
        out[cid] = {"platform": platform, "login": login if platform == WEB else None}
    usage = data.get("usage") or {}
    cost = llm_usage.cost_of(data.get("model") or model, usage) if usage else None
    return {"model": data.get("model") or model, "cases": out,
            "cost_usd": float(cost) if cost is not None else None}


# ---------------------------------------------------------------------------
# The decision
# ---------------------------------------------------------------------------


@dataclass
class Decision:
    route: str
    rule: str
    reason: str
    swarm: list[str] = field(default_factory=list)
    local: list[str] = field(default_factory=list)
    excluded: dict[str, str] = field(default_factory=dict)
    logins: list[str] = field(default_factory=list)
    risky: list[str] = field(default_factory=list)
    defer_local: bool = False
    decided_by: str = "rules"
    model: dict | None = None
    placement: dict[str, dict] = field(default_factory=dict)

    def as_doc(self) -> dict:
        return {"route": self.route, "rule": self.rule, "reason": self.reason,
                "decided_by": self.decided_by, "model": self.model,
                "cases": {"swarm": self.swarm, "local": self.local, "excluded": self.excluded},
                "logins": self.logins, "risky": self.risky, "defer_local": self.defer_local,
                "placement": self.placement}


def risk_signals(body: Any, open_ids: list[str], cases: dict[str, dict], n_repos: int) -> list[str]:
    """Why a ticket is risky, from what the plan already carries."""
    from ..risk_profiles import _TAG_RE, profile_tag_is_known

    out = []
    sec = [cid for cid in open_ids if cases[cid].get("section") == "security_negative_tests"]
    if sec:
        out.append(f"{len(sec)} open security case(s)")
    tagged = [cid for cid in open_ids
              if _TAG_RE.search(str(cases[cid].get("title") or ""))
              and profile_tag_is_known(str(cases[cid].get("title") or ""))]
    if tagged:
        out.append(f"{len(tagged)} case(s) from a product risk profile")
    if n_repos >= settings.test_route_risky_repos:
        out.append(f"{n_repos} repos changed")
    if len(open_ids) >= settings.test_route_risky_cases:
        out.append(f"{len(open_ids)} open cases")
    return out


def _count_words(ids: list[str], placement: dict[str, dict]) -> str:
    counts: dict[str, int] = {}
    for cid in ids:
        p = placement[cid]
        word = ("web, no Swarm login" if p["platform"] == WEB else _PLATFORM_WORDS.get(p["platform"], p["platform"]))
        counts[word] = counts.get(word, 0) + 1
    return ", ".join(f"{n} {w}" for w, n in sorted(counts.items(), key=lambda kv: -kv[1]))


def decide(placement: dict[str, dict], *, open_ids: list[str], excluded: dict[str, str],
           risky: list[str], busy_with: dict | None, load: float | None) -> Decision:
    """Apply R0-R6 to cases already placed (``classify_case``, plus the model's
    answers). ``open_ids`` are the cases still to test, in render order."""
    swarm = [cid for cid in open_ids if placement[cid].get("login")]
    local = [cid for cid in open_ids if not placement[cid].get("login")]
    logins = sorted({placement[cid]["login"] for cid in swarm})
    d = Decision(route=LOCAL, rule="", reason="", excluded=dict(excluded), risky=risky,
                 logins=logins, placement=placement)
    if not open_ids:
        d.rule, d.reason = "R0", "no open case: every case is passed or unit-tested"
        d.local = []
        return d
    if not swarm:
        d.rule = "R1"
        d.reason = f"no open case is a web case Swarm has a login for ({_count_words(local, placement)})"
        d.local = open_ids
        return d
    if busy_with:
        d.rule = "R2"
        d.reason = (f"Swarm is busy with {busy_with['ticket_key']} "
                    f"(handoff {busy_with['state_words']})")
        d.local = open_ids
        return d
    cap = settings.swarm_max_cases
    over = swarm[cap:]
    d.swarm = swarm[:cap]
    for cid in over:
        d.excluded[cid] = WHY_OVER_LIMIT
    d.local = local + over
    where = f"{len(d.swarm)} web case(s) on {', '.join(logins)}"
    if risky:
        d.route, d.rule = BOTH, "R3"
        d.reason = f"risky ({'; '.join(risky)}): Swarm takes {where}, the local runner runs the plan too"
        return d
    if not d.local:
        d.route, d.rule = SWARM, "R4"
        d.reason = f"every open case is a web case Swarm can run: {where}"
        return d
    rest = (f"{len(over)} over Swarm's {cap}-case limit" if over and not local
            else _count_words(local, placement) + (f", {len(over)} over the limit" if over else ""))
    if load is not None and load >= settings.test_route_busy_load:
        d.route, d.rule, d.defer_local = BOTH, "R5", True
        d.reason = (f"Mac load {load:.1f} >= {settings.test_route_busy_load:g}: Swarm takes {where} now; "
                    f"the local run ({rest}) is queued once the load drops")
        return d
    d.route, d.rule = BOTH, "R6"
    d.reason = f"Swarm takes {where}; the local runner takes the rest ({rest})"
    return d


# ---------------------------------------------------------------------------
# Reading the state the rules need
# ---------------------------------------------------------------------------


def _utc(at: datetime) -> datetime:
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _slot_start(h: dict) -> datetime:
    """When a handoff's hold began. An unapproved one counts from its build, so
    a failed send (sending -> pending_approval) does not restart the 4h; a
    rebuild (recheck) does, as it is a new handoff awaiting approval."""
    at = h.get("built_at") if h["state"] == "pending_approval" else None
    return _utc(at or h["state_at"])


FIX_BRIEFS = "swarm_fix_briefs"  # swarm_fix_brief.COLLECTION (c5); named here to keep imports one-way
FIX_BRIEF_WORDS = {"sending": "fix brief being sent", "needs_check": "fix brief send not confirmed, needs a check",
                   "sent": "fix brief sent, awaiting Swarm's PR"}


async def _fix_brief_hold(db: AsyncIOMotorDatabase, now: datetime, windows: dict[str, float], *,
                          except_key: str | None, except_brief: str | None):
    """The c5 fix brief holding Swarm's slot longest, as ``(until, since, row)``,
    or None. A fix brief is a send to the same one Swarm, so it holds the slot
    under the same windows as a handoff in that state: ``sending`` for its
    lease, ``needs_check`` like an unapproved handoff, ``sent`` until Swarm
    replies (the reply tracker moves it on) or the result wait runs out. A
    ``draft`` was never approved and never holds it."""
    query: dict[str, Any] = {"state": {"$in": list(FIX_BRIEF_WORDS)},
                             "state_at": {"$gte": now - timedelta(hours=max(windows.values()))}}
    if except_key:
        query["ticket_key"] = {"$ne": except_key.upper()}
    best = None
    async for row in db[FIX_BRIEFS].find(query):
        if except_brief is not None and row["_id"] == except_brief:
            continue
        since = _utc(row["state_at"])
        until = since + timedelta(hours=windows[row["state"]])
        if row["state"] == "sending":
            exp = (row.get("send_lease") or {}).get("expires_at")
            until = _utc(exp) if exp is not None else until
        if until <= now:
            continue
        if best is None or until > best[0]:
            best = (until, since, row)
    return best


async def swarm_busy(db: AsyncIOMotorDatabase, *, except_key: str | None = None,
                     own_built_at: datetime | None = None, except_brief: str | None = None) -> dict | None:
    """The other ticket holding Swarm's one slot under `slot_windows`, or None.

    ``own_built_at``: when the asking ticket's own unsent handoff was built (the
    Send button and auto-send pass it). Another unsent handoff built later does
    not hold the slot against it: the earlier one wins, so two unsent handoffs
    never block each other. A pending handoff the annotation guard blocks can
    never be sent, so like ``blocked`` it holds nothing.

    c5 fix briefs (``swarm_fix_briefs``) in flight hold the slot too
    (`_fix_brief_hold`); ``except_brief`` is the asking brief's own row id."""
    from .swarm_handoff import annotation_block_reason

    now = utcnow()
    windows = slot_windows()
    query: dict[str, Any] = {"handoff.state": {"$in": list(windows)},
                             "handoff.state_at": {"$gte": now - timedelta(hours=max(windows.values()))}}
    if except_key:
        query["ticket_key"] = {"$ne": except_key.upper()}
    best = None
    async for doc in db[COLLECTION].find(query):
        h = doc["handoff"]
        since = _slot_start(h)
        until = since + timedelta(hours=windows[h["state"]])
        if until <= now:
            continue
        if h["state"] == "pending_approval" and (
                annotation_block_reason(h) or (own_built_at is not None and since > _utc(own_built_at))):
            continue
        if best is None or until > best[0]:
            best = (until, since, doc)
    brief = await _fix_brief_hold(db, now, windows, except_key=except_key, except_brief=except_brief)
    if brief is not None and (best is None or brief[0] > best[0]):
        until, since, row = brief
        return {"ticket_key": row["ticket_key"], "state": row["state"], "until": until, "kind": "fix_brief",
                "brief_id": row["_id"],
                "state_words": f"{FIX_BRIEF_WORDS[row['state']]} ({row.get('case_id')}) since "
                               f"{since:%Y-%m-%d %H:%M} UTC; holds the slot until {until:%Y-%m-%d %H:%M} UTC"}
    if best is None:
        return None
    until, since, doc = best
    state = doc["handoff"]["state"]
    words = {"pending_approval": "awaiting Ram's approval", "sending": "being sent",
             "needs_check": "send not confirmed, needs a check", "sent": "sent, awaiting results"}[state]
    return {"ticket_key": doc["ticket_key"], "state": state, "until": until, "kind": "handoff",
            "state_words": f"{words} since {since:%Y-%m-%d %H:%M} UTC; holds the slot until {until:%Y-%m-%d %H:%M} UTC"}


async def open_cases(db, run_row, plan) -> tuple[list[dict], list[str], dict[str, str]]:
    """``(cases, open_ids, excluded)``: every case of the plan, the ids still to
    test in render order, and why each other case is out (unit-tested, or
    already passed under ``uat_runs.skip_for``, the one skip rule)."""
    from ..repositories import test_plan_progress_repository
    from . import uat_runs

    cases = progress_key_service.cases_by_id(plan.body)
    key = progress_key_service.build_progress_key(list(run_row.ticket_keys or []), plan.body)
    states = await test_plan_progress_repository.states_for_key(db, progress_key=key)
    remap = uat_runs._plan_remap(plan.body)
    open_ids, excluded = [], {}
    for c in cases:
        if c.get("optional"):
            excluded[c["id"]] = WHY_UNIT
        elif uat_runs.skip_for(states.get(c["id"]), run_plan_id=plan.id, remap=remap):
            excluded[c["id"]] = WHY_PASSED
        else:
            open_ids.append(c["id"])
    return cases, open_ids, excluded


@dataclass
class Routed:
    """What `route_ticket` did, for the watcher's log line."""

    ticket_key: str
    route: str | None
    reason: str | None
    new: bool = False
    rule: str | None = None
    queued_run_id: int | None = None
    handoff_state: str | None = None
    detail: str | None = None


async def plan_route(db, key: str, run_row, plan, *, ticket: dict | None, llm: Any = None,
                     load: float | None = None) -> tuple[Decision, list[dict]]:
    """Decide without writing anything. ``ticket`` is a ``read_ticket_builds``
    payload (None when Swarm is not configured: no reads are needed)."""
    cases, open_ids, excluded = await open_cases(db, run_row, plan)
    by_id = {c["id"]: c for c in cases}
    if not swarm_configured():
        placement = {cid: {"platform": UNKNOWN, "login": None, "repos": [], "why": None} for cid in open_ids}
        d = Decision(route=LOCAL, rule="R1", reason="no Swarm logins are configured (SWARM_LOGINS)",
                     local=open_ids, excluded=excluded, placement=placement)
        return d, cases
    targets = (ticket or {}).get("targets") or []
    placement = {cid: classify_case(by_id[cid], targets) for cid in open_ids}
    busy = await swarm_busy(db, except_key=key)
    risky = risk_signals(plan.body, open_ids, by_id, len(targets))
    ambiguous = [by_id[cid] for cid in open_ids if placement[cid]["ambiguous"]]
    model_info = None
    if ambiguous and not busy:
        try:
            answer = await ask_model(ambiguous, llm=llm)
        except Exception as e:  # noqa: BLE001 — a failed call is said, never read as an answer
            logger.warning("test route %s: the model could not place %d case(s): %s",
                           key, len(ambiguous), e)
            model_info = {"model": settings.test_route_model, "error": f"{type(e).__name__}: {e}"[:300],
                          "asked": [c["id"] for c in ambiguous]}
            for c in ambiguous:
                placement[c["id"]]["why"] = "the rules could not place it and the model call failed"
        else:
            model_info = {**answer, "asked": [c["id"] for c in ambiguous]}
            for c in ambiguous:
                got = answer["cases"].get(c["id"])
                p = placement[c["id"]]
                if got is None:
                    p["why"] = "the model did not place it"
                    continue
                p.update(platform=got["platform"], login=got["login"], by_model=True)
                if got["platform"] == WEB and not got["login"]:
                    p["why"] = "the model found no Swarm login for it"
    d = decide(placement, open_ids=open_ids, excluded=excluded, risky=risky, busy_with=busy,
               load=load if load is not None else mac_load())
    if model_info is not None:
        d.model = model_info
        d.decided_by = "rules+haiku" if "error" not in model_info else "rules (model call failed)"
    return d, cases


async def _prior_run(db, key: str, plan_id: int):
    from ..db.models.uat_run import UatRun

    return await db[UatRun.__collection__].find_one(
        {"ticket_key": key, "plan_id": plan_id, "status": {"$ne": "cancelled"}})


def _load_ok() -> bool:
    load = mac_load()
    return load is None or load < settings.test_route_busy_load


async def route_ticket(db: AsyncIOMotorDatabase, ticket_key: str, *, ticket_status: str | None = None,
                       jira=None, llm: Any = None, sender: Any = None) -> Routed:
    """Route `ticket_key`'s live plan once, then act on the route every sweep.

    Raises ``uat_runs.RunRefused`` exactly like ``queue_run`` when the ticket
    has no plan of its own live (the caller already handles those codes).
    A ticket whose plan already had a UAT run before routing existed keeps
    today's behaviour: no route, ``queue_run`` as before.
    """
    from . import swarm_handoff, uat_runs

    key = ticket_key.upper()
    found = await uat_runs._live_run_plan(db, key)
    if found is None:
        await uat_runs._refuse_without_live_plan(db, key)
    run_row, plan = found[:2]
    doc_id = f"{key}:{plan.id}"
    doc = await db[COLLECTION].find_one({"_id": doc_id})
    new = False
    if doc is None and await _prior_run(db, key, plan.id) is not None:
        run = await _queue_local(db, key, ticket_status)
        return Routed(key, None, "a UAT run already existed for this plan; not routed",
                      queued_run_id=run.id if run else None)
    if doc is None:
        ticket = None
        if swarm_configured():
            # One read serves the case repos and the handoff's build gate. A
            # failed read decides nothing: the next sweep tries again.
            ticket = await uat_runs._read_ticket(key, jira)
        decision, cases = await plan_route(db, key, run_row, plan, ticket=ticket, llm=llm)
        doc = {"_id": doc_id, "ticket_key": key, "plan_id": plan.id, "plan_version": plan.version,
               "progress_key": progress_key_service.build_progress_key(
                   list(run_row.ticket_keys or []), plan.body),
               **decision.as_doc(), "load": mac_load(), "ticket_status": ticket_status,
               "created_at": utcnow(), "local": {"wanted": decision.route in (LOCAL, BOTH),
                                                 "deferred": decision.defer_local, "run_id": None},
               "handoff": None}
        try:
            await db[COLLECTION].insert_one(doc)
        except Exception as e:
            if type(e).__name__ != "DuplicateKeyError":
                raise
            doc = await db[COLLECTION].find_one({"_id": doc_id})
        else:
            new = True
            logger.info("test route %s plan %s: %s (%s %s) via %s", key, plan.id, doc["route"],
                           doc["rule"], doc["reason"], doc["decided_by"])
            if doc["route"] in (SWARM, BOTH):
                handoff = await swarm_handoff.build_for_route(db, doc, plan=plan, cases=cases,
                                                              ticket=ticket)
                await db[COLLECTION].update_one({"_id": doc_id}, {"$set": {"handoff": handoff}})
                doc["handoff"] = handoff
    out = Routed(key, doc["route"], doc["reason"], new=new, rule=doc.get("rule"),
                 handoff_state=(doc.get("handoff") or {}).get("state"))
    local = doc.get("local") or {}
    if local.get("wanted"):
        if local.get("deferred"):
            if not _load_ok():
                out.detail = "local run deferred: the Mac is still loaded"
                return out
            await db[COLLECTION].update_one({"_id": doc_id}, {"$set": {
                "local.deferred": False, "local.undeferred_at": utcnow()}})
        run = await _queue_local(db, key, ticket_status)
        if run is not None:
            out.queued_run_id = run.id
            await db[COLLECTION].update_one({"_id": doc_id}, {"$set": {"local.run_id": run.id}})
    return out


async def _queue_local(db, key: str, ticket_status: str | None):
    from . import uat_runs

    return await uat_runs.queue_run(db, ticket_key=key, trigger="sweep", ticket_status=ticket_status,
                                    budget_usd=settings.uat_run_budget_usd)


async def latest_for_ticket(db, ticket_key: str) -> dict | None:
    return await db[COLLECTION].find_one({"ticket_key": ticket_key.upper()},
                                         sort=[("created_at", -1)])
