"""Monthly quality scorecard (n69): the pure part.

Four sections, each bucketed by calendar month in Pacific time so trends show:

1. Escaped defects (the saved N4 escaped-bugs run, plus Jira bug counts)
2. QA bounce / fail-back rate (Jira status moves, run sign-offs, run outcomes)
3. UAT automation and shared-env friction (plans, runs, case pass vs Not Run,
   the SK-3503 shared-env share of Not Run, hands-off runs, cycle time)
4. CI / smoke stability (GitHub Actions workflow runs)

Everything here takes plain records (dicts) and returns plain data, so the
numbers can be tested without Mongo, Jira or GitHub. The readers live in
``services/quality_scorecard.py``.

Data honesty rules, enforced here:
* a percentage always carries its numerator and denominator;
* a zero denominator is ``n/a``, never 0%;
* a month the source cannot speak for (before its records start, after the
  saved run was taken, source skipped or unreachable) is ``n/a`` with a
  footnote saying why. A real zero is printed as 0.
"""

from __future__ import annotations

import re
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable
from zoneinfo import ZoneInfo

PT = ZoneInfo("America/Los_Angeles")
UTC = timezone.utc

# Triggers a run gets without anyone starting it by hand (p3's definition;
# the same set auto_rebuild / retest_reentry accept as a source run).
AUTO_TRIGGERS = ("sweep", "auto_rebuild", "retest_reentry")
# Hand marks beside a run: qa-runner's mark-passed.sh writes these with no run_id.
HAND_MARK_SOURCE = "runner_mark"
HAND_MARK_LEAD = timedelta(hours=2)
# Statuses a QA/UAT send-back lands in. Backlog joined when Skunks turned the
# Backlog status on (2026-12-22, n64); a "not now" rejection goes there.
DEFAULT_BOUNCE_FROM = ("In Testing", "Ready for UAT")
DEFAULT_BOUNCE_TO = ("In Progress", "To Do", "Backlog")
# A GitHub run that ended in one of these counts against the pass rate.
CI_FAILED = ("failure", "timed_out", "startup_failure")
CI_NEUTRAL = ("cancelled", "skipped", "neutral", "stale", "action_required")


# ---------------------------------------------------------------------------
# Months and windows
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Month:
    key: str            # "2026-10"
    label: str          # "Oct 2026"
    start: datetime     # aware UTC, inclusive (window-clipped)
    end: datetime       # aware UTC, exclusive (window-clipped)
    partial: bool       # the window cuts this calendar month

    def contains(self, when: datetime | None) -> bool:
        return when is not None and self.start <= when < self.end


@dataclass(frozen=True)
class Window:
    start: datetime     # aware UTC, inclusive
    end: datetime       # aware UTC, exclusive
    months: tuple[Month, ...]

    @property
    def first_day(self) -> date:
        return self.start.astimezone(PT).date()

    @property
    def last_day(self) -> date:
        """Last PT calendar day inside the window."""
        return (self.end - timedelta(microseconds=1)).astimezone(PT).date()

    def month_of(self, when: datetime | None) -> str | None:
        when = aware(when)
        for m in self.months:
            if m.contains(when):
                return m.key
        return None


def _pt_midnight(d: date) -> datetime:
    return datetime.combine(d, time(0), tzinfo=PT).astimezone(UTC)


def _next_month(d: date) -> date:
    return date(d.year + (d.month == 12), d.month % 12 + 1, 1)


def build_window(start: datetime, end: datetime) -> Window:
    """Calendar months (PT) touched by [start, end), each clipped to the window."""
    if end <= start:
        raise ValueError("the window must end after it starts")
    months = []
    first = start.astimezone(PT).date().replace(day=1)
    while _pt_midnight(first) < end:
        nxt = _next_month(first)
        m_start, m_end = _pt_midnight(first), _pt_midnight(nxt)
        months.append(Month(key=f"{first:%Y-%m}", label=f"{first:%b %Y}",
                            start=max(m_start, start), end=min(m_end, end),
                            partial=start > m_start or end < m_end))
        first = nxt
    return Window(start=start, end=end, months=tuple(months))


def window_for_months(n: int, now: datetime) -> Window:
    """``n`` calendar months ending with the current PT month, up to ``now``."""
    if n < 1:
        raise ValueError("--months must be 1 or more")
    first = aware(now).astimezone(PT).date().replace(day=1)
    for _ in range(n - 1):
        first = (first - timedelta(days=1)).replace(day=1)
    return build_window(_pt_midnight(first), aware(now))


def window_for_dates(since: date, until: date) -> Window:
    """Whole PT days ``since`` .. ``until``, both inclusive."""
    if until < since:
        raise ValueError("--until is before --since")
    return build_window(_pt_midnight(since), _pt_midnight(until + timedelta(days=1)))


def aware(when: Any) -> datetime | None:
    """Mongo (tz_aware), mongomock (naive UTC) and ISO strings, as aware UTC."""
    if when is None or when == "":
        return None
    if isinstance(when, str):
        try:
            when = datetime.fromisoformat(when.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(when, datetime):
        return None
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)


# ---------------------------------------------------------------------------
# Cells and footnotes
# ---------------------------------------------------------------------------


class Notes:
    """Numbered footnotes, deduplicated by text."""

    def __init__(self) -> None:
        self.items: list[str] = []

    def add(self, text: str) -> int:
        if text not in self.items:
            self.items.append(text)
        return self.items.index(text) + 1


def count(value: int, note: int | None = None) -> dict:
    return {"value": value, "note": note}


def pct(num: int, den: int, note: int | None = None, *, na_note: int | None = None) -> dict:
    """``num/den`` as a percentage; ``n/a`` when ``den`` is 0."""
    if not den:
        return {"value": None, "num": num, "den": den, "note": na_note if na_note is not None else note,
                "na": "no denominator"}
    return {"value": round(100.0 * num / den, 1), "num": num, "den": den, "note": note}


def med(values: list[float], note: int | None = None, *, na_note: int | None = None) -> dict:
    vals = [v for v in values if v is not None]
    if not vals:
        return {"value": None, "n": 0, "note": na_note if na_note is not None else note, "na": "no samples"}
    return {"value": round(statistics.median(vals), 1), "n": len(vals), "note": note}


def na(note: int, reason: str = "unavailable") -> dict:
    return {"value": None, "note": note, "na": reason}


def row(metric: str, unit: str, cells: dict[str, dict], window: Window) -> dict:
    return {"metric": metric, "unit": unit, "months": {m.key: cells.get(m.key) or na(0) for m in window.months}}


def render_cell(cell: dict, unit: str) -> str:
    mark = f"[{cell['note']}]" if cell.get("note") else ""
    if cell.get("value") is None:
        if "den" in cell and cell.get("den") == 0 and "na" in cell:
            return f"n/a (0/0){mark}"
        if "n" in cell and cell.get("n") == 0:
            return f"n/a (n=0){mark}"
        return f"n/a{mark}"
    v = cell["value"]
    if unit == "pct":
        return f"{v:.1f}% ({cell['num']}/{cell['den']}){mark}"
    if unit in ("minutes", "hours"):
        return f"{v:g} (n={cell['n']}){mark}"
    return f"{v}{mark}"


# ---------------------------------------------------------------------------
# SK-3503 shared-env classifier (ported from the h4 analysis, 2026-12-21)
# ---------------------------------------------------------------------------


def _rx(*parts: str) -> re.Pattern:
    return re.compile("|".join(parts), re.I)


_COLLISION = _rx(r"by another actor", r"another tester", r"someone else (changed|edited)", r"shared office",
                 r"shared agent")
_INTEG_STATE = _rx(r"On integ the", r"integ the (Pilot|linked)", r"not available on this SkySlope environment",
                   r"no suggestions", r"signups? (are |is )?(off|disabled)")
_VIS = _rx(r"build unverifiable", r"no source for UAT_TEST_ENV", r"comparison failed",
           r"Build check for \w+ not possible", r"build check is inconclusive", r"build containing \w+ unverifiable",
           r"no deploy-state source")
_TOOL = _rx(r"not booted", r"Shutdown", r"\bidb\b", r"MCP", r"CONNECT_TIMEOUT", r"companion", r"Bitrise",
            r"allowlist", r"denied", r"not installed", r"app is installed", r"app installed", r"iPhone Duo",
            r"Duo simulator", r"fold", r"Android", r"\biPad\b", r"http_allowed_hosts", r"host_not_allowed",
            r"kubectl", r"did not finish booting", r"no simulator driver", r"emulator", r"does not boot", r"Charles",
            r"app data could not be reset", r"Face ID", r"biometrics", r"TestFlight", r"physical device",
            r"real device", r"rotate", r"Airplane", r"mongosh", r"Mongo access", r"SQL access", r"log access",
            r"server-side trace", r"outbound trace", r"not available headless", r"DB writes", r"read-only")
_ACCT = _rx(r"signed out", r"sign-in", r"sign in", r"test account", r"test-agent", r"test agent", r"credentials",
            r"storageState", r"Okta", r"bearer", r"\btoken", r"session", r"login")
_SETTING = _rx(r"Remote Config", r"\bflag", r"LaunchDarkly", r"in_app_alerts")
_DEVICE_ONLY = _rx(r"Duo", r"fold", r"iPad", r"Android", r"not booted", r"Shutdown", r"idb", r"MCP",
                   r"app is installed", r"not installed")
_NOT_ENV = {"no_runner_profile", "not_automatable", "pr_not_merged", "deferred_to_ci", "not_independently_verified",
            "run_aborted", "backend_unchecked", "swarm_not_run", "dropped_time_cap", "run_cancelled", "plan_changed"}
SHARED_ENV_GROUPS = ("build", "vis", "acct", "setting", "fixture", "shared", "env")


def not_run_category(code: str | None, detail: str | None) -> str:
    """``group:name`` for one Not Run case, exactly as SK-3503 classified it.

    Groups in SHARED_ENV_GROUPS are the shared env / test-data causes (build
    not on integ, integ build unreadable, test account or token, shared flag,
    missing fixture, data disturbed by another tester, integ feature off).
    """
    det = detail or ""
    if code in _NOT_ENV:
        return f"other:{code}"
    if code == "waiting_for_build":
        return "build:fix_not_on_integ_yet"
    if code == "wrong_build":
        if re.search(r"simulator|Pilot \(Dev\)|PilotDev|installed", det, re.I):
            return "tool:stale_app_on_test_device"
        return "other:fix_not_in_build_pr_unmerged"
    if _COLLISION.search(det):
        return "shared:shared_login_or_data_disturbed"
    if _INTEG_STATE.search(det):
        return "env:integ_feature_off_or_broken"
    if code == "needs_client_token":
        return "acct:no_test_account_or_token"
    if _VIS.search(det):
        return "vis:cannot_read_integ_build"
    # Runner/device limits win (conservative) unless the only blocker named is the account.
    if _TOOL.search(det) and not (_ACCT.search(det) and not _DEVICE_ONLY.search(det)):
        return "tool:runner_access_or_device"
    if _ACCT.search(det):
        return "acct:no_test_account_or_token"
    if _SETTING.search(det):
        return "setting:shared_flag_or_remote_config"
    if code == "missing_fixture":
        return "fixture:missing_test_data"
    if code in ("permission_denied", "blocked_environment"):
        return "tool:runner_access_or_device"
    return f"unclassified:{code}"


def is_shared_env(category: str) -> bool:
    return category.split(":", 1)[0] in SHARED_ENV_GROUPS


# ---------------------------------------------------------------------------
# Shared record helpers
# ---------------------------------------------------------------------------


def final_cases(case_rows: Iterable[dict]) -> dict[int, dict[str, dict]]:
    """run_id -> case_id -> the latest row (highest _id) recorded on that run."""
    out: dict[int, dict[str, dict]] = defaultdict(dict)
    for c in sorted((c for c in case_rows if c.get("run_id") is not None), key=lambda c: c["_id"]):
        out[c["run_id"]][c["case_id"]] = c
    return out


def progress_base(run: dict) -> str:
    pk = run.get("progress_key")
    return pk.split(":")[0] if pk else run.get("ticket_key") or ""


def run_repos(run: dict) -> list[str]:
    repos: list[str] = []
    for name, leg in (run.get("legs") or {}).items():
        for r in (leg or {}).get("repos") or [name]:
            if r not in repos:
                repos.append(r)
    return repos


def case_repo(run: dict, case_id: str) -> str:
    for name, leg in (run.get("legs") or {}).items():
        if case_id in ((leg or {}).get("case_ids") or []):
            return ((leg or {}).get("repos") or [name])[0]
    return "(no runner leg)"


def _first_signoff_at(runs: Iterable[dict]) -> datetime | None:
    times = [aware((r.get("review") or {}).get("at")) for r in runs
             if ((r.get("review") or {}).get("signoff") or {}).get("outcome")]
    times = [t for t in times if t]
    return min(times) if times else None


def _fmt_day(when: datetime) -> str:
    return f"{when.astimezone(PT):%Y-%m-%d}"


def _before(window: Window, first: datetime | None, notes: Notes, what: str) -> dict[str, int]:
    """Footnote for months that start before a source's first record."""
    out: dict[str, int] = {}
    for m in window.months:
        if first is None:
            out[m.key] = notes.add(f"No {what} are stored at all.")
        elif m.end <= first:
            out[m.key] = notes.add(f"No {what} before {_fmt_day(first)} (the first stored one); "
                                   "this month predates the source.")
        elif m.start < first:
            out[m.key] = notes.add(f"{what[0].upper() + what[1:]} start on {_fmt_day(first)} (the first stored one); "
                                   "this month is only partly covered.")
    return out


# ---------------------------------------------------------------------------
# Section 1: escaped defects
# ---------------------------------------------------------------------------


def escaped_section(window: Window, notes: Notes, *, n4_run: dict | None, n4_links: list[dict],
                    jira: dict | None, jira_reason: str | None, project: str) -> dict:
    """``n4_links`` are the run's primary links (one per escaped bug).
    ``jira`` is ``{"filed": {month: n}, "resolved": {month: n}}`` or None."""
    rows = []
    if n4_run is None:
        n = notes.add(f"No saved escaped-bugs (N4) run for {project}; run `testplan escaped-bugs --since <date>` "
                      "first.")
        for metric, unit in (("Tickets signed off", "count"), ("Escaped bugs traced to them", "count"),
                             ("Escape rate (tickets with an escape / signed off)", "pct"),
                             ("Escaped bugs filed in the month", "count")):
            rows.append(row(metric, unit, {m.key: na(n) for m in window.months}, window))
        source = None
    else:
        since = _pt_midnight(date.fromisoformat(n4_run["since"]))
        until = (_pt_midnight(date.fromisoformat(n4_run["until"]) + timedelta(days=1))
                 if n4_run.get("until") else None)
        taken = aware(n4_run.get("created_at"))
        excluded = len(n4_run.get("excluded_tickets") or [])
        base_note = notes.add(
            f"From saved N4 run {n4_run['_id']} (sign-offs from {n4_run['since']}"
            + (f" to {n4_run['until']}" if n4_run.get("until") else "")
            + f", saved {_fmt_day(taken) if taken else '?'}): high/medium-confidence links only, one per bug; "
            f"{excluded} handoff ticket(s) excluded as N4 does. A ticket buckets by its first sign-off on or after the "
            "run's start date.")
        days = [lk.get("days_to_escape") for lk in n4_links if lk.get("days_to_escape") is not None]
        lag_note = notes.add(
            "Recent sign-offs have had less time for bugs to surface"
            + (f" (median {statistics.median(days):.1f} days from sign-off to bug in this run)" if days else "")
            + "; the latest month will rise as bugs are filed.")
        month_na: dict[str, int] = {}
        month_note: dict[str, int] = {}
        for m in window.months:
            if m.end <= since or (until and m.start >= until) or (taken and m.start >= taken):
                month_na[m.key] = notes.add(
                    f"N4 run {n4_run['_id']} does not cover this month (it covers sign-offs from "
                    f"{n4_run['since']}" + (f" to {n4_run['until']}" if n4_run.get("until") else "")
                    + f", saved {_fmt_day(taken) if taken else '?'}).")
            elif m.start < since or (until and m.end > until) or (taken and m.end > taken):
                month_note[m.key] = notes.add(
                    f"N4 run {n4_run['_id']} covers only part of this month (sign-offs from {n4_run['since']}, "
                    f"saved {_fmt_day(taken) if taken else '?'}).")
        # A ticket signed off before the run's start and again inside it is
        # counted by N4 for the later sign-off: bucket it there too.
        tickets = {}
        for t in n4_run.get("tickets") or []:
            times = sorted(a for a in (aware(s.get("at")) for s in t.get("signoffs") or []) if a)
            inside = [a for a in times if a >= since]
            tickets[t["key"]] = inside[0] if inside else aware(t.get("first_signoff"))
        signed = Counter(window.month_of(at) for at in tickets.values())
        hit_tickets: dict[str, set] = defaultdict(set)
        traced = Counter()
        for lk in n4_links:
            mk = window.month_of(tickets.get(lk["ticket_key"]) or aware(lk.get("signoff_at")))
            traced[mk] += 1
            hit_tickets[mk].add(lk["ticket_key"])
        filed = Counter(window.month_of(aware(lk.get("bug_created"))) for lk in n4_links)

        def cells(fn):
            return {m.key: (na(month_na[m.key], "not covered") if m.key in month_na else fn(m.key))
                    for m in window.months}

        rows.append(row("Tickets signed off", "count",
                        cells(lambda k: count(signed[k], month_note.get(k, base_note))), window))
        covered = [m.key for m in window.months if m.key not in month_na]
        last = covered[-1] if covered else None
        rows.append(row("Escaped bugs traced to them", "count",
                        cells(lambda k: count(traced[k], month_note.get(k) or (lag_note if k == last else None))),
                        window))
        rows.append(row("Escape rate (tickets with an escape / signed off)", "pct",
                        cells(lambda k: pct(len(hit_tickets[k]), signed[k], month_note.get(k))), window))
        rows.append(row("Escaped bugs filed in the month", "count",
                        cells(lambda k: count(filed[k], month_note.get(k))), window))
        source = {"run_id": n4_run["_id"], "since": n4_run["since"], "until": n4_run.get("until"),
                  "saved": taken.isoformat() if taken else None, "excluded_handoff_tickets": excluded,
                  "summary": {k: (n4_run.get("summary") or {}).get(k) for k in
                              ("signed_off_tickets", "escaped_bugs", "escape_rate_pct", "median_days_to_escape")}}
    if jira is None:
        n = notes.add(f"Jira not read: {jira_reason or 'skipped'}.")
        rows.append(row(f"{project} bugs filed (Jira)", "count", {m.key: na(n) for m in window.months}, window))
        rows.append(row(f"{project} bugs resolved (Jira)", "count", {m.key: na(n) for m in window.months}, window))
    else:
        jn = jira.get("note")
        fn = {k: notes.add(t) for k, t in (jira.get("filed_notes") or {}).items()}
        rows.append(row(f"{project} bugs filed (Jira)", "count",
                        {m.key: count(jira["filed"].get(m.key, 0), fn.get(m.key, jn)) for m in window.months}, window))
        rows.append(row(f"{project} bugs resolved (Jira)", "count",
                        {m.key: count(jira["resolved"].get(m.key, 0), jn) for m in window.months}, window))
    return {"title": "Escaped defects", "rows": rows, "n4_run": source}


# ---------------------------------------------------------------------------
# Section 2: QA bounce / fail-back
# ---------------------------------------------------------------------------


def bounce_section(window: Window, notes: Notes, *, runs: list[dict], finals: dict[int, dict[str, dict]],
                   all_runs: list[dict], jira: dict | None, jira_reason: str | None,
                   testing_status: str, bounce_from: list[str], bounce_to: list[str]) -> dict:
    """``jira``: ``{"entered": {month: n}, "bounced": {month: n}, "bounces": {key: [aware datetimes]},
    "repeat_note": str|None}``. ``runs``: non-dry runs created in the window."""
    rows = []
    moves = f"{' / '.join(bounce_from)} → {' / '.join(bounce_to)}"
    if jira is None:
        n = notes.add(f"Jira not read: {jira_reason or 'skipped'}.")
        for metric, unit in ((f"Tickets entering {testing_status} (Jira)", "count"),
                             (f"Tickets bounced back, {moves} (Jira)", "count"),
                             ("Bounce rate (bounced / entered)", "pct"),
                             ("Repeat-bounce tickets (2nd+ bounce in the window)", "count")):
            rows.append(row(metric, unit, {m.key: na(n) for m in window.months}, window))
        repeat = []
    else:
        jn = jira.get("note")
        rate_note = notes.add("Bounce rate = distinct tickets bounced in the month / distinct tickets that entered "
                              "testing in the month; a bounce can follow an entry from an earlier month.")
        rows.append(row(f"Tickets entering {testing_status} (Jira)", "count",
                        {m.key: count(jira["entered"].get(m.key, 0), jn) for m in window.months}, window))
        rows.append(row(f"Tickets bounced back, {moves} (Jira)", "count",
                        {m.key: count(jira["bounced"].get(m.key, 0), jn) for m in window.months}, window))
        rows.append(row("Bounce rate (bounced / entered)", "pct",
                        {m.key: pct(jira["bounced"].get(m.key, 0), jira["entered"].get(m.key, 0), rate_note)
                         for m in window.months}, window))
        repeat = sorted(((k, sorted(v)) for k, v in (jira.get("bounces") or {}).items() if len(v) >= 2),
                        key=lambda kv: (-len(kv[1]), kv[0]))
        if jira.get("repeat_note"):
            rn = notes.add(jira["repeat_note"])
            rows.append(row("Repeat-bounce tickets (2nd+ bounce in the window)", "count",
                            {m.key: na(rn) for m in window.months}, window))
        else:
            per = defaultdict(set)
            for key, times in repeat:
                for t in times[1:]:
                    per[window.month_of(t)].add(key)
            rn = notes.add("A ticket counts in the month of its 2nd (or later) bounce inside the window, "
                           "read from each bounced ticket's Jira changelog.")
            rows.append(row("Repeat-bounce tickets (2nd+ bounce in the window)", "count",
                            {m.key: count(len(per[m.key]), rn) for m in window.months}, window))

    # Sign-offs recorded on UAT runs (pass-ticket closes the run review).
    first = _first_signoff_at(all_runs)
    pre = _before(window, first, notes, "sign-offs recorded on UAT runs")
    passes, fails = Counter(), Counter()
    signed_runs = []
    for r in all_runs:
        so = (r.get("review") or {}).get("signoff") or {}
        if so.get("outcome") in ("pass", "fail"):
            mk = window.month_of(aware(r["review"].get("at")))
            if mk:
                (passes if so["outcome"] == "pass" else fails)[mk] += 1
                signed_runs.append(r)

    def so_cell(k, fn):
        m = next(m for m in window.months if m.key == k)
        if first is None or m.end <= first:
            return na(pre[k], "predates source")
        return fn(k, pre.get(k))

    rows.append(row("Sign-offs recorded on runs: pass", "count",
                    {m.key: so_cell(m.key, lambda k, n: count(passes[k], n)) for m in window.months}, window))
    rows.append(row("Sign-offs recorded on runs: fail", "count",
                    {m.key: so_cell(m.key, lambda k, n: count(fails[k], n)) for m in window.months}, window))
    rows.append(row("Fail-back rate (fail / sign-offs)", "pct",
                    {m.key: so_cell(m.key, lambda k, n: pct(fails[k], passes[k] + fails[k], n))
                     for m in window.months}, window))

    # Run outcomes from each run's final case results.
    any_fail, zero_pf, with_cases = Counter(), Counter(), Counter()
    for r in runs:
        if r.get("status") == "cancelled" or not finals.get(r["_id"]):
            continue
        mk = window.month_of(aware(r.get("created_at")))
        st = Counter(c["status"] for c in finals[r["_id"]].values())
        with_cases[mk] += 1
        any_fail[mk] += st["failed"] > 0
        zero_pf[mk] += st["passed"] + st["failed"] == 0
    first_run = min((aware(r["created_at"]) for r in all_runs), default=None)
    pre_runs = _before(window, first_run, notes, "UAT runs")
    out_note = notes.add("Non-cancelled UAT runs created in the month that have case results recorded on the run; "
                         "each case's latest result on that run counts.")
    rows.append(row("UAT runs with ≥1 failed case", "pct",
                    {m.key: pct(any_fail[m.key], with_cases[m.key], pre_runs.get(m.key, out_note))
                     for m in window.months}, window))
    rows.append(row("UAT runs with 0 pass/fail (all Not Run / blocked)", "pct",
                    {m.key: pct(zero_pf[m.key], with_cases[m.key], pre_runs.get(m.key, out_note))
                     for m in window.months}, window))

    # Top repos (window-wide).
    by_ticket_repos: dict[str, list[str]] = defaultdict(list)
    for r in sorted(all_runs, key=lambda r: r["_id"]):
        for repo in run_repos(r):
            if repo not in by_ticket_repos[r.get("ticket_key")]:
                by_ticket_repos[r.get("ticket_key")].append(repo)
    bounced_repos = Counter()
    bounced_keys = sorted((jira or {}).get("bounces") or {})
    for key in bounced_keys:
        for repo in by_ticket_repos.get(key) or ["(no UAT run)"]:
            bounced_repos[repo] += 1
    failed_signoff_repos = Counter()
    for r in signed_runs:
        if r["review"]["signoff"]["outcome"] == "fail":
            for repo in run_repos(r) or ["(no runner leg)"]:
                failed_signoff_repos[repo] += 1
    failed_case_repos = Counter()
    run_by_id = {r["_id"]: r for r in runs}
    for rid, cases in finals.items():
        r = run_by_id.get(rid)
        if r is None or r.get("status") == "cancelled":
            continue
        for cid, c in cases.items():
            if c["status"] == "failed":
                failed_case_repos[case_repo(r, cid)] += 1
    return {
        "title": "QA bounce / fail-back rate", "rows": rows,
        "repeat_bounce_tickets": [{"key": k, "bounces": len(v), "repos": by_ticket_repos.get(k) or [],
                                   "at": [t.isoformat() for t in v]} for k, v in repeat],
        "top_repos": {
            "bounced_tickets": bounced_repos.most_common(8) if jira is not None else None,
            "failed_signoffs": failed_signoff_repos.most_common(8),
            "failed_cases": failed_case_repos.most_common(8),
        },
    }


# ---------------------------------------------------------------------------
# Section 3: UAT automation and shared-env friction
# ---------------------------------------------------------------------------


def hands_off(run: dict, next_run_at: datetime | None, hand_marks: list[dict]) -> bool:
    """p3's stored-data test: queued by an automatic trigger and no hand
    ``runner_mark`` on the same progress key from 2 h before the run until
    the ticket's next run."""
    if run.get("trigger") not in AUTO_TRIGGERS:
        return False
    start = aware(run.get("created_at")) - HAND_MARK_LEAD
    for c in hand_marks:
        at = aware(c.get("created_at"))
        if at and at >= start and (next_run_at is None or at < next_run_at):
            return False
    return True


def uat_section(window: Window, notes: Notes, *, plans: list[dict], all_plans_first: datetime | None,
                runs: list[dict], all_runs: list[dict], finals: dict[int, dict[str, dict]],
                hand_marks: list[dict]) -> dict:
    rows = []
    pre_plans = _before(window, all_plans_first, notes, "test-plan runs")
    ok, err, tickets = Counter(), Counter(), defaultdict(set)
    for p in plans:
        mk = window.month_of(aware(p.get("created_at")))
        if p.get("status") == "ok":
            ok[mk] += 1
            tickets[mk].update(p.get("ticket_keys") or [])
        elif p.get("status") == "error":
            err[mk] += 1
    rows.append(row("Test plans generated", "count",
                    {m.key: count(ok[m.key], pre_plans.get(m.key)) for m in window.months}, window))
    rows.append(row("Distinct tickets planned", "count",
                    {m.key: count(len(tickets[m.key]), pre_plans.get(m.key)) for m in window.months}, window))
    rows.append(row("Plan runs that errored", "count",
                    {m.key: count(err[m.key], pre_plans.get(m.key)) for m in window.months}, window))

    first_run = min((aware(r["created_at"]) for r in all_runs), default=None)
    pre = _before(window, first_run, notes, "UAT runs")
    created, cancelled = Counter(), Counter()
    for r in runs:
        mk = window.month_of(aware(r.get("created_at")))
        created[mk] += 1
        cancelled[mk] += r.get("status") == "cancelled"
    rows.append(row("UAT runs created", "count",
                    {m.key: count(created[m.key], pre.get(m.key)) for m in window.months}, window))
    rows.append(row("UAT runs cancelled", "count",
                    {m.key: count(cancelled[m.key], pre.get(m.key)) for m in window.months}, window))

    # SK-3503 sample, per month: per ticket, its latest non-cancelled run
    # created that month that has case results; each case's latest result.
    sample: dict[str, dict[str, dict]] = defaultdict(dict)
    for r in runs:
        if r.get("status") == "cancelled" or not finals.get(r["_id"]):
            continue
        mk = window.month_of(aware(r.get("created_at")))
        cur = sample[mk].get(r.get("ticket_key"))
        if cur is None or r["_id"] > cur["_id"]:
            sample[mk][r.get("ticket_key")] = r
    st: dict[str, Counter] = defaultdict(Counter)
    env: Counter = Counter()
    cats: dict[str, Counter] = defaultdict(Counter)
    for mk, by_ticket in sample.items():
        for r in by_ticket.values():
            for c in finals[r["_id"]].values():
                st[mk][c["status"]] += 1
                st[mk]["_total"] += 1
                if c["status"] == "not_run":
                    nr = c.get("not_run") or {}
                    cat = not_run_category(nr.get("code"), nr.get("detail"))
                    cats[mk][cat] += 1
                    env[mk] += is_shared_env(cat)
    sample_note = notes.add("Case sample as in SK-3503: per ticket, its latest non-cancelled run created in the "
                            "month that has case results; each case's latest result on that run. Hand marks "
                            "outside a run are not in it.")
    env_note = notes.add("Shared-env share = Not Run cases whose cause SK-3503's classifier puts under a shared "
                         "env / test-data group (build not on integ, integ build unreadable, test account or "
                         "token, shared flag, missing fixture, data disturbed by another tester, integ feature "
                         "off) / all Not Run cases. SK-3503 read 27.1% (1,085/4,000) for Oct 29 – Dec 21.")
    for metric, status in (("Case pass %", "passed"), ("Case fail %", "failed"), ("Case Not Run %", "not_run")):
        rows.append(row(metric, "pct", {m.key: pct(st[m.key][status], st[m.key]["_total"],
                                                   pre.get(m.key, sample_note)) for m in window.months}, window))
    rows.append(row("Shared-env share of Not Run (SK-3503)", "pct",
                    {m.key: pct(env[m.key], st[m.key]["not_run"], pre.get(m.key, env_note))
                     for m in window.months}, window))

    # Hands-off runs.
    marks_by_base: dict[str, list[dict]] = defaultdict(list)
    for c in hand_marks:
        pk = c.get("progress_key") or ""
        marks_by_base[pk.split(":")[0]].append(c)
    next_at: dict[int, datetime | None] = {}
    by_ticket: dict[str, list[dict]] = defaultdict(list)
    for r in all_runs:
        by_ticket[r.get("ticket_key")].append(r)
    for rs in by_ticket.values():
        rs.sort(key=lambda r: (aware(r["created_at"]), r["_id"]))
        for a, b in zip(rs, rs[1:] + [None]):
            next_at[a["_id"]] = aware(b["created_at"]) if b else None
    hands, eligible = Counter(), Counter()
    for r in runs:
        if r.get("status") == "cancelled":
            continue
        mk = window.month_of(aware(r.get("created_at")))
        eligible[mk] += 1
        hands[mk] += hands_off(r, next_at.get(r["_id"]), marks_by_base.get(progress_base(r), []))
    ho_note = notes.add("Hands-off (p3, stored data only) = trigger sweep / auto_rebuild / retest_reentry and no "
                        "hand runner_mark on the ticket's progress key from 2 h before the run until its next run. "
                        "Not checked here: dispatcher-log leg starts and who asked for gap workers.")
    rows.append(row("Hands-off runs (of non-cancelled runs)", "pct",
                    {m.key: pct(hands[m.key], eligible[m.key], pre.get(m.key, ho_note)) for m in window.months},
                    window))

    # Cycle time.
    to_review, to_signoff = defaultdict(list), defaultdict(list)
    for r in runs:
        if r.get("status") == "cancelled":
            continue
        mk = window.month_of(aware(r.get("created_at")))
        c_at, f_at = aware(r.get("created_at")), aware(r.get("finished_at"))
        if f_at:
            to_review[mk].append((f_at - c_at).total_seconds() / 60)
        rv = aware((r.get("review") or {}).get("at"))
        if rv:
            to_signoff[mk].append((rv - c_at).total_seconds() / 3600)
    ct_note = notes.add("Cycle time runs from the run's creation (queued), bucketed by creation month; "
                        "'awaiting review' is the run's finished_at, 'reviewed' is run.review.at.")
    rows.append(row("Median run queued → awaiting review (min)", "minutes",
                    {m.key: med(to_review[m.key], pre.get(m.key, ct_note)) for m in window.months}, window))
    rows.append(row("Median run queued → reviewed / signed off (h)", "hours",
                    {m.key: med(to_signoff[m.key], pre.get(m.key, ct_note)) for m in window.months}, window))
    return {"title": "UAT automation and shared-env friction", "rows": rows,
            "not_run_causes": {mk: dict(c.most_common()) for mk, c in sorted(cats.items()) if mk}}


# ---------------------------------------------------------------------------
# Section 4: CI / smoke stability
# ---------------------------------------------------------------------------


def parse_workflow(spec: str) -> dict:
    """``owner/repo:path/to/file.yml`` with an optional ``|note``."""
    body, _, note = spec.partition("|")
    repo, _, path = body.strip().partition(":")
    if repo.count("/") != 1 or not path:
        raise ValueError(f"{spec!r} is not owner/repo:workflow.yml")
    return {"repo": repo, "file": path.strip().rsplit("/", 1)[-1], "note": note.strip() or None}


def ci_section(window: Window, notes: Notes, *, workflows: list[dict], results: dict[str, dict],
               reason: str | None) -> dict:
    """``results[repo:file]`` = ``{"runs": [...]} `` or ``{"error": str}`` or ``{"truncated": int}``."""
    tables = []
    if not workflows:
        n = notes.add("No smoke workflows configured (QUALITY_SCORECARD_WORKFLOWS or --workflow).")
        return {"title": "CI / smoke stability", "workflows": [], "note": n}
    general = notes.add("GitHub Actions workflow runs created in the month (PT), latest attempt per run. Pass rate = "
                        "success / (success + failure + timed_out + startup_failure); cancelled and skipped runs are "
                        "left out. 'Passed on re-run' = success with run_attempt > 1.")
    for wf in workflows:
        key = f"{wf['repo']}:{wf['file']}"
        res = results.get(key) or {}
        why = reason or res.get("error")
        rows = []
        metrics = (("Completed runs", "count"), ("Pass rate", "pct"), ("Failed runs", "count"),
                   ("Passed on re-run (flake)", "count"), ("Cancelled / skipped", "count"))
        if why:
            n = notes.add(f"{key}: {why}.")
            rows = [row(mt, u, {m.key: na(n) for m in window.months}, window) for mt, u in metrics]
        else:
            wn = notes.add(f"{key}: {wf['note']}.") if wf.get("note") else None
            done, ok, bad, rerun, neutral = Counter(), Counter(), Counter(), Counter(), Counter()
            for run in res.get("runs") or []:
                if run.get("status") != "completed":
                    continue
                mk = window.month_of(aware(run.get("created_at")))
                if not mk:
                    continue
                c = run.get("conclusion")
                done[mk] += 1
                ok[mk] += c == "success"
                bad[mk] += c in CI_FAILED
                neutral[mk] += c in CI_NEUTRAL
                rerun[mk] += c == "success" and (run.get("run_attempt") or 1) > 1
            rows = [
                row("Completed runs", "count", {m.key: count(done[m.key], wn) for m in window.months}, window),
                row("Pass rate", "pct", {m.key: pct(ok[m.key], ok[m.key] + bad[m.key], general)
                                         for m in window.months}, window),
                row("Failed runs", "count", {m.key: count(bad[m.key]) for m in window.months}, window),
                row("Passed on re-run (flake)", "count", {m.key: count(rerun[m.key]) for m in window.months}, window),
                row("Cancelled / skipped", "count", {m.key: count(neutral[m.key]) for m in window.months}, window),
            ]
        tables.append({"workflow": key, "repo": wf["repo"], "file": wf["file"], "note": wf.get("note"),
                       "rows": rows, "available": not why})
    return {"title": "CI / smoke stability", "workflows": tables}


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def _table(rows: list[dict], window: Window) -> list[str]:
    head = "| Metric | " + " | ".join(m.label + (" (partial)" if m.partial else "") for m in window.months) + " |"
    out = [head, "|---|" + "---|" * len(window.months)]
    for r in rows:
        out.append(f"| {r['metric']} | " + " | ".join(render_cell(r["months"][m.key], r["unit"])
                                                      for m in window.months) + " |")
    return out


def to_markdown(card: dict, window: Window) -> str:
    meta = card["meta"]
    lines = [f"# Quality scorecard: {meta['project']}, {meta['window']['first_day']} to {meta['window']['last_day']}",
             "",
             f"Generated {meta['generated_at']} by `testplan quality-scorecard`. Months are Pacific-time calendar "
             "months. Every number comes from stored or queried records; `n/a` cells carry a footnote. "
             "Percentages show (numerator/denominator).",
             "",
             "Sources: " + "; ".join(f"{k}: {v}" for k, v in meta["sources"].items()),
             ""]
    s = card["sections"]
    lines += ["## 1. Escaped defects", ""] + _table(s["escaped"]["rows"], window) + [""]
    lines += ["## 2. QA bounce / fail-back rate", ""] + _table(s["bounce"]["rows"], window) + [""]
    rep = s["bounce"]["repeat_bounce_tickets"]
    if rep:
        lines.append("Repeat-bounce tickets in the window: " + ", ".join(
            f"{t['key']} ({t['bounces']}×{', ' + '/'.join(t['repos']) if t['repos'] else ''})" for t in rep))
        lines.append("")
    tr = s["bounce"]["top_repos"]
    for label, k in (("bounced tickets (Jira)", "bounced_tickets"), ("failed sign-offs", "failed_signoffs"),
                     ("failed cases", "failed_cases")):
        vals = tr.get(k)
        if vals is None:
            lines.append(f"- Top repos by {label}: n/a (Jira not read)")
        else:
            lines.append(f"- Top repos by {label}: " + (", ".join(f"{r} {n}" for r, n in vals) or "none"))
    lines += ["", "## 3. UAT automation and shared-env friction", ""] + _table(s["uat"]["rows"], window) + [""]
    lines += ["## 4. CI / smoke stability", ""]
    ci = s["ci"]
    if not ci["workflows"]:
        lines += [f"n/a[{ci['note']}]", ""]
    for wf in ci["workflows"]:
        lines += [f"### {wf['workflow']}", ""] + _table(wf["rows"], window) + [""]
    lines += ["## Notes", ""] + [f"{i}. {t}" for i, t in enumerate(card["notes"], 1)] + [""]
    return "\n".join(lines)
