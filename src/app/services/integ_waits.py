"""How long a ticket waits for its fix to reach integ, measured from when a
person could start testing (h4: shared integ as a QA bottleneck).

The h4 report (2026-12-11) could count only 2 confirmed blocks: nothing
recorded when a person starts waiting, and 20 of 217 runs could not read
integ at all. This keeps both, per ticket and testing cycle, in
``integ_waits``:

* **entered**: when the ticket last moved into In Testing, read from its Jira
  changelog when the watcher first sees the move (``entered_source:
  "jira"``). When the changelog could not be read, the start is the first
  time the bot saw the ticket (``"first_seen"``), and a readout says so.
* **waits**: per repo, opened the first time a build check or the sign-off
  deploy check reads "fix not on integ", closed the first time one reads it
  there. A wait runs from ``entered`` (else from the first "missing" read,
  ``start_source: "first_missing"``, a lower bound).
* **blind**: per repo, each time integ could not be read (no integ source, or
  an unreadable one): the runs h4 had to leave out.
* **wrong_builds** (n30): per repo and image tag, each time integ ran a build
  from a branch line QA does not test on (``build_line``: a feature/* reskin
  build, not ``dev-…``), with whether that build held the fix. Such a read
  also opens (or keeps open) the repo's wait, with ``cause: "wrong_build"``:
  the ticket cannot be tested on the right build either way. The wait closes
  on the first read with the fix on an expected line.
* **left testing** (n59): a wait also ends when the ticket leaves In Testing
  before any read saw the fix (SK-3382 moved to Ready for Release 58 min in
  and read "open, 122 h" for five days). Each watcher pass reads the Jira
  status of every ticket with an open wait (``close_left_testing``) and
  closes the wait with ``closed_reason: "left_testing"`` at the move out of
  In Testing (``ended_source: "jira"``), else at the pass that noticed
  (``"noticed"``). The cycle is marked ended, so a later read does not reopen
  it. Such waits are reported apart: they never count as hours until the fix
  was seen. A wait still in testing records when that was last confirmed
  (``status_checked_at``); an unread status leaves it open and unconfirmed.

Recording never fails the read it rides on: a failed write is logged and the
check goes on. Old tickets are not backfilled.
"""

from __future__ import annotations

import logging
import statistics
from datetime import datetime, timedelta, timezone
from typing import Any

from ..config import settings
from ..db.base import utcnow

logger = logging.getLogger(__name__)

COLLECTION = "integ_waits"


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _parse(at: str | None) -> datetime | None:
    if not at:
        return None
    try:
        # Jira writes "2026-12-10T07:03:12.123-0800".
        text = at.replace("Z", "+00:00")
        if len(text) > 5 and text[-5] in "+-" and text[-3] != ":":
            text = text[:-2] + ":" + text[-2:]
        return _aware(datetime.fromisoformat(text)).astimezone(timezone.utc)
    except ValueError:
        return None


def testing_status() -> str:
    return (settings.auto_post_status or "In Testing").strip()


async def latest_cycle(db, key: str) -> dict | None:
    return await db[COLLECTION].find_one({"ticket_key": key.upper()}, sort=[("first_seen_at", -1)])


async def _read_entered(jira, key: str) -> tuple[datetime | None, str]:
    try:
        moved = await jira.last_entered_status(key, testing_status())
    except Exception as e:  # noqa: BLE001 — an unread start is said, not guessed
        logger.warning("integ waits: %s changelog unread (%s)", key, type(e).__name__)
        return None, "first_seen"
    at = _parse((moved or {}).get("at"))
    return (at, "jira") if at else (None, "first_seen")


async def _new_cycle(db, key: str, entered: datetime | None, source: str, now: datetime) -> dict:
    doc = {"ticket_key": key, "entered_at": entered, "entered_source": source,
           "first_seen_at": now, "created_at": now, "updated_at": now, "waits": [], "blind": [],
           "wrong_builds": []}
    res = await db[COLLECTION].insert_one(doc)
    return {**doc, "_id": res.inserted_id}


async def record_entered(db, key: str, *, jira, now: datetime | None = None,
                         lookback_hours: float | None = None) -> dict | None:
    """The watcher saw ``key`` enter In Testing: open a testing cycle, once
    per move. Reads the changelog only for a ticket not already recorded in
    the sweep's lookback window (one Jira call per new move)."""
    key, now = key.upper(), _aware(now or utcnow())
    lookback = lookback_hours if lookback_hours is not None else settings.auto_post_lookback_hours
    last = await latest_cycle(db, key)
    # An ended cycle (the ticket left testing) never absorbs a re-entry.
    if (last is not None and not last.get("ended_at")
            and _aware(last.get("first_seen_at")) >= now - timedelta(hours=lookback or 24)):
        return last
    entered, source = await _read_entered(jira, key)
    if last is not None and entered is not None and _aware(last.get("entered_at")) == entered:
        return last
    return await _new_cycle(db, key, entered, source, now)


def _is_integ(env: str | None) -> bool:
    from ..deploy_check import env_family

    labels = [e.strip() for e in str(env or "").split(",") if e.strip()]
    return bool(labels) and all(env_family(e) == "integ" for e in labels)


def _blind_reason(b: dict) -> str | None:
    status, detail = b.get("status"), b.get("detail") or ""
    if status == "unverified" and "UAT_TEST_ENV" in detail:
        return "no integ deploy source"
    if status == "unverifiable":
        return "integ build unreadable" if ("UAT_TEST_ENV" not in detail) else "no integ deploy source"
    return None


async def observe(db, key: str, builds: list[dict], *, source: str, jira=None,
                  run_id: int | None = None, now: datetime | None = None) -> dict | None:
    """Record what one build read said about integ, per repo (``builds`` is
    ``read_ticket_builds()["builds"]``)."""
    key, now = key.upper(), _aware(now or utcnow())
    relevant = [b for b in builds or [] if b.get("repo")]
    if not relevant:
        return None
    cycle = await latest_cycle(db, key)
    if cycle is None:
        if jira is not None:
            entered, src = await _read_entered(jira, key)
        else:
            entered, src = None, "first_seen"
        cycle = await _new_cycle(db, key, entered, src, now)
    waits: list[dict] = list(cycle.get("waits") or [])
    blind: list[dict] = list(cycle.get("blind") or [])
    wrong_builds: list[dict] = list(cycle.get("wrong_builds") or [])
    start = _aware(cycle.get("entered_at"))
    # n59: once the ticket left testing, this cycle's waits are over; a read
    # made after (a sign-off deploy check, say) opens none.
    ended = bool(cycle.get("ended_at"))
    for b in relevant:
        repo = b["repo"]
        open_wait = next((w for w in waits if w["repo"] == repo and _is_open(w)), None)
        wrong = list(b.get("wrong_build") or [])
        missing = b.get("status") == "not_included" and _is_integ(b.get("env"))
        for line in b.get("build_line") or []:
            if line.get("state") != "other":
                continue
            entry = next((x for x in wrong_builds if x["repo"] == repo and x["tag"] == line.get("tag")), None)
            if entry is None:
                wrong_builds.append({"repo": repo, "env": line.get("env"), "tag": line.get("tag"),
                                     "line": line.get("line"), "fix_included": b.get("status") == "included",
                                     "first_at": now, "last_at": now, "count": 1, "source": source,
                                     "run_id": run_id})
            else:
                entry.update(last_at=now, count=int(entry.get("count") or 0) + 1)
        if not ended and (missing or (wrong and b.get("status") == "included")):
            cause = "wrong_build" if wrong else "missing"
            if open_wait is None:
                waits.append({
                    "repo": repo, "env": b.get("env"),
                    "started_at": start if start and start <= now else now,
                    "start_source": "entered" if start and start <= now else "first_missing",
                    "missing_at": now, "last_missing_at": now, "missing_source": source,
                    "missing_detail": "; ".join([b.get("detail") or "", *wrong]).strip("; ") or None,
                    "cause": cause, "wrong_build": wrong[0] if wrong else None,
                    "run_id": run_id, "checks": 1,
                    "seen_at": None, "seen_source": None, "seen_detail": None})
            else:
                open_wait.update(last_missing_at=now, checks=int(open_wait.get("checks") or 0) + 1)
                if wrong:
                    open_wait.update(cause="wrong_build", wrong_build=open_wait.get("wrong_build") or wrong[0])
        elif b.get("status") == "included" and _is_integ(b.get("env")) and open_wait is not None:
            open_wait.update(seen_at=now, seen_source=source, seen_detail=b.get("detail"))
        reason = _blind_reason(b)
        if reason:
            entry = next((x for x in blind if x["repo"] == repo and x["reason"] == reason), None)
            if entry is None:
                blind.append({"repo": repo, "reason": reason, "detail": (b.get("detail") or "")[:300],
                              "first_at": now, "last_at": now, "count": 1, "source": source})
            else:
                entry.update(last_at=now, count=int(entry.get("count") or 0) + 1)
    await db[COLLECTION].update_one({"_id": cycle["_id"]},
                                    {"$set": {"waits": waits, "blind": blind, "wrong_builds": wrong_builds,
                                              "updated_at": now}})
    return {**cycle, "waits": waits, "blind": blind, "wrong_builds": wrong_builds}


def _is_open(w: dict) -> bool:
    return not w.get("seen_at") and not w.get("closed_reason")


def _exit_after(moves: list[dict], anchor: datetime | None, testing: str) -> tuple[datetime, str] | None:
    """The first move out of ``testing`` after the move into it that started
    this cycle (the latest move into it at or before ``anchor``), with the
    status it moved to."""
    parsed = sorted((x for x in ((_parse(m.get("at")), m) for m in moves) if x[0] is not None),
                    key=lambda x: x[0])
    entry = None
    for at, m in parsed:
        if m.get("to") == testing and (anchor is None or at <= anchor):
            entry = at
    after = entry or anchor
    for at, m in parsed:
        if m.get("from") == testing and m.get("to") != testing and (after is None or at > after):
            return at, m.get("to") or ""
    return None


async def close_left_testing(db, *, jira, now: datetime | None = None) -> list[dict]:
    """Close every open wait whose ticket left In Testing (n59).

    Reads each such ticket's status and changelog once. A wait ends at the
    first move out of In Testing after its cycle began (``ended_source:
    "jira"``); when the changelog shows none but the ticket is elsewhere now,
    at ``now`` (``"noticed"``). A ticket still in testing with no such move
    keeps its wait open and records ``status_checked_at``. A failed read
    changes nothing: an unread status is not a move. Returns one entry per
    closed wait."""
    now = _aware(now or utcnow())
    testing = testing_status()
    closed: list[dict] = []
    cycles = await db[COLLECTION].find(
        {"waits": {"$elemMatch": {"seen_at": None, "closed_reason": None}}}).to_list(500)
    for c in cycles:
        key = c["ticket_key"]
        try:
            got = await jira.status_moves(key)
        except Exception as e:  # noqa: BLE001 — left open, said unconfirmed
            logger.warning("integ waits: %s status unread (%s)", key, type(e).__name__)
            continue
        status, moves = (got or {}).get("status"), (got or {}).get("moves") or []
        if not status:
            continue
        waits = list(c.get("waits") or [])
        anchor = _aware(c.get("entered_at"))
        if anchor is None:
            starts = [_aware(w.get("started_at")) for w in waits if w.get("started_at")]
            anchor = min(starts) if starts else _aware(c.get("first_seen_at"))
        exit_ = _exit_after(moves, anchor, testing)
        if exit_ is None and status == testing:
            await db[COLLECTION].update_one({"_id": c["_id"]}, {"$set": {"status_checked_at": now}})
            continue
        ended_at, to, source = (*exit_, "jira") if exit_ else (now, status, "noticed")
        n = 0
        for w in waits:
            if not _is_open(w):
                continue
            started = _aware(w.get("started_at"))
            end = max(ended_at, started) if started else ended_at
            w.update(closed_reason="left_testing", closed_at=end, ended_source=source,
                     closed_status=to, noticed_at=now)
            closed.append({"ticket_key": key, "repo": w["repo"], "closed_at": end,
                           "ended_source": source, "status": to})
            n += 1
        await db[COLLECTION].update_one(
            {"_id": c["_id"]},
            {"$set": {"waits": waits, "ended_at": ended_at, "ended_reason": "left_testing",
                      "ended_source": source, "status_checked_at": now, "updated_at": now}})
        logger.warning("integ waits: %s left %s for %s at %s (%s); closed %d open wait(s)",
                       key, testing, to, ended_at.isoformat(), source, n)
    return closed


async def safely(coro_fn, *args, **kwargs) -> None:
    """Run a recorder; a failure is logged, never raised into the check."""
    try:
        await coro_fn(*args, **kwargs)
    except Exception:  # noqa: BLE001
        logger.exception("integ waits: could not record")


def current_db():
    """The app's database when it is already open; None otherwise (a script
    or a test that never opened one), so recording never opens a connection."""
    from ..db import mongo

    return mongo._db


# ---------------------------------------------------------------------------
# Readout
# ---------------------------------------------------------------------------


def _hours(a: datetime | None, b: datetime | None) -> float | None:
    if a is None or b is None:
        return None
    return round((_aware(b) - _aware(a)).total_seconds() / 3600, 2)


async def summary(db, *, since: datetime | None = None, until: datetime | None = None,
                  now: datetime | None = None) -> dict[str, Any]:
    """Waits, hours and tickets since ``since`` (by first seen), the h4
    numbers. An open wait counts up to ``now`` and is listed as open."""
    now = _aware(now or utcnow())
    q: dict[str, Any] = {}
    if since or until:
        q["first_seen_at"] = {k: v for k, v in (("$gte", since), ("$lt", until)) if v}
    cycles = await db[COLLECTION].find(q).sort([("first_seen_at", 1)]).to_list(5000)
    rows, blind_by_repo, wrong_rows = [], {}, []
    for c in cycles:
        for w in c.get("waits") or []:
            end = _aware(w.get("seen_at")) or _aware(w.get("closed_at")) or now
            rows.append({"ticket_key": c["ticket_key"], "repo": w["repo"], "env": w.get("env"),
                         "started_at": _aware(w.get("started_at")), "start_source": w.get("start_source"),
                         "missing_at": _aware(w.get("missing_at")), "seen_at": _aware(w.get("seen_at")),
                         "open": _is_open(w), "hours": _hours(w.get("started_at"), end),
                         "closed_reason": w.get("closed_reason"), "closed_at": _aware(w.get("closed_at")),
                         "ended_source": w.get("ended_source"), "closed_status": w.get("closed_status"),
                         "status_checked_at": _aware(c.get("status_checked_at")) if _is_open(w) else None,
                         "entered_source": c.get("entered_source"),
                         "cause": w.get("cause") or "missing", "wrong_build": w.get("wrong_build")})
        for x in c.get("wrong_builds") or []:
            wrong_rows.append({"ticket_key": c["ticket_key"], "repo": x["repo"], "tag": x.get("tag"),
                               "line": x.get("line"), "fix_included": x.get("fix_included"),
                               "first_at": _aware(x.get("first_at")), "last_at": _aware(x.get("last_at")),
                               "reads": int(x.get("count") or 0)})
        for b in c.get("blind") or []:
            r = blind_by_repo.setdefault(b["repo"], {"repo": b["repo"], "tickets": set(), "reads": 0,
                                                     "reasons": set()})
            r["tickets"].add(c["ticket_key"])
            r["reads"] += int(b.get("count") or 0)
            r["reasons"].add(b.get("reason"))
    # Hours "waited for the fix" are only waits that saw it or still wait;
    # a wait cut short by the ticket leaving testing is counted apart (n59).
    left = [r for r in rows if r["closed_reason"] == "left_testing"]
    closed = [r["hours"] for r in rows if r["seen_at"] and r["hours"] is not None]
    hours = [r["hours"] for r in rows if r["closed_reason"] != "left_testing" and r["hours"] is not None]
    return {
        "since": since, "until": until, "now": now,
        "cycles": len(cycles),
        "tickets_in_testing": len({c["ticket_key"] for c in cycles}),
        "starts_from_jira": sum(1 for c in cycles if c.get("entered_source") == "jira"),
        "waits": len(rows),
        "tickets_waited": len({r["ticket_key"] for r in rows}),
        "open_waits": sum(1 for r in rows if r["open"]),
        "open_waits_unconfirmed": sum(1 for r in rows if r["open"] and not r["status_checked_at"]),
        "waits_left_testing": len(left),
        "hours_left_testing": round(sum(r["hours"] for r in left if r["hours"] is not None), 2),
        "hours_total": round(sum(hours), 2),
        "hours_median_closed": round(statistics.median(closed), 2) if closed else None,
        "waits_wrong_build": sum(1 for r in rows if r["cause"] == "wrong_build"),
        "rows": rows,
        # n30: integ seen on another branch's build, per ticket, repo and tag.
        "wrong_builds": wrong_rows,
        "tickets_wrong_build": len({r["ticket_key"] for r in wrong_rows}),
        "blind": [{"repo": r["repo"], "tickets": sorted(r["tickets"]), "reads": r["reads"],
                   "reasons": sorted(x for x in r["reasons"] if x)}
                  for r in sorted(blind_by_repo.values(), key=lambda r: -len(r["tickets"]))],
    }


def render(s: dict) -> str:
    """Plain text for the CLI."""
    def t(dt):
        return dt.strftime("%Y-%m-%d %H:%M UTC") if dt else "-"
    lines = [
        f"Integ waits since {t(s['since']) if s['since'] else 'the start of recording'} (as of {t(s['now'])})",
        f"Tickets entering testing: {s['tickets_in_testing']} ({s['cycles']} cycle(s); "
        f"{s['starts_from_jira']} start time(s) read from Jira, the rest from first seen)",
        f"Waits for a fix to reach integ: {s['waits']} on {s['tickets_waited']} ticket(s), "
        f"{s['open_waits']} still open, {s.get('waits_left_testing', 0)} ended when the ticket left testing",
        f"Hours waited: {s['hours_total']} total; median of closed waits: "
        f"{s['hours_median_closed'] if s['hours_median_closed'] is not None else '-'}"
        + (f" ({s['hours_left_testing']} h more on waits that ended when the ticket left testing, not counted)"
           if s.get("waits_left_testing") else ""),
    ]
    for r in s["rows"]:
        if r["open"]:
            state = (f"open, still In Testing at {t(r['status_checked_at'])}" if r.get("status_checked_at")
                     else "open, In Testing not yet confirmed")
        elif r.get("closed_reason") == "left_testing":
            how = "" if r.get("ended_source") == "jira" else " (noticed by the watcher)"
            state = (f"left testing {t(r['closed_at'])}{how} to {r.get('closed_status') or '?'}, "
                     f"fix never seen on integ")
        else:
            state = f"seen {t(r['seen_at'])}"
        frm = "from In Testing" if r["start_source"] == "entered" else "from the first 'missing' read"
        why = f"; wrong build: {r['wrong_build']}" if r.get("cause") == "wrong_build" and r.get("wrong_build") else ""
        lines.append(f"  {r['ticket_key']} {r['repo']}: {r['hours']} h {frm} "
                     f"({t(r['started_at'])} → {state}){why}")
    if s.get("wrong_builds"):
        lines.append(f"Integ on a non-dev build: {len(s['wrong_builds'])} build(s) seen on "
                     f"{s['tickets_wrong_build']} ticket(s):")
        for w in s["wrong_builds"]:
            fix = "fix in it" if w["fix_included"] else "fix not in it"
            lines.append(f"  {w['ticket_key']} {w['repo']}: {w['tag']} (line {w['line']}, {fix}), "
                         f"{w['reads']} read(s) {t(w['first_at'])} → {t(w['last_at'])}")
    if s["blind"]:
        lines.append("Could not read integ:")
        for b in s["blind"]:
            lines.append(f"  {b['repo']}: {len(b['tickets'])} ticket(s), {b['reads']} read(s) "
                         f"({', '.join(b['reasons'])}): {', '.join(b['tickets'])}")
    return "\n".join(lines)
