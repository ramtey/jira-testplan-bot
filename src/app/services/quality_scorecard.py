"""Monthly quality scorecard (n69): the reads.

Mongo (always), Jira (unless ``use_jira=False``) and GitHub Actions (unless
``use_github=False``), all read-only. The numbers are computed in
``app/quality_scorecard.py``.

Jira: a handful of JQL counts per month plus one changelog read per bounced
ticket. GitHub: ``/rate_limit`` first (free), then one paged list of runs per
configured workflow over the whole window; nothing is read when the shared
token is below ``min_github_remaining``.
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import datetime, timedelta
from typing import Any, Callable

import httpx

from .. import quality_scorecard as qs
from ..config import settings
from ..escaped_bugs import primary_links

logger = logging.getLogger(__name__)

PLAN_RUN_TYPES = ("test_plan", "test_plan_multi")


# ---------------------------------------------------------------------------
# Mongo
# ---------------------------------------------------------------------------


async def read_mongo(db, window: qs.Window, project: str) -> dict:
    lo, hi = window.start, window.end
    all_runs = [r async for r in db.uat_runs.find(
        {"dry_run": {"$ne": True}},
        {"ticket_key": 1, "progress_key": 1, "trigger": 1, "status": 1, "created_at": 1, "finished_at": 1,
         "review": 1, "legs": 1})]
    runs = [r for r in all_runs if window.month_of(qs.aware(r.get("created_at")))]
    run_ids = [r["_id"] for r in runs]
    case_rows = [c async for c in db.case_results.find(
        {"run_id": {"$in": run_ids}}, {"run_id": 1, "case_id": 1, "status": 1, "not_run": 1})] if run_ids else []
    hand_marks = [c async for c in db.case_results.find(
        {"source": qs.HAND_MARK_SOURCE, "run_id": None}, {"progress_key": 1, "created_at": 1})]
    plans = [p async for p in db.runs.find(
        {"run_type": {"$in": list(PLAN_RUN_TYPES)}, "created_at": {"$gte": lo, "$lt": hi}},
        {"status": 1, "created_at": 1, "ticket_keys": 1})]
    first_plan = await db.runs.find_one({"run_type": {"$in": list(PLAN_RUN_TYPES)}}, {"created_at": 1},
                                        sort=[("created_at", 1)])
    n4_run = await pick_n4_run(db, project, window)
    n4_links: list[dict] = []
    if n4_run:
        links = [lk async for lk in db.escaped_bug_links.find({"run_id": n4_run["_id"]})]
        n4_links = primary_links(links)
    return {"all_runs": all_runs, "runs": runs, "finals": qs.final_cases(case_rows), "hand_marks": hand_marks,
            "plans": plans, "first_plan": qs.aware((first_plan or {}).get("created_at")),
            "n4_run": n4_run, "n4_links": n4_links}


async def pick_n4_run(db, project: str, window: qs.Window) -> dict | None:
    """The newest saved N4 run of ``project`` with handoff exclusions whose
    ``since`` covers the window start; else the newest one at all (its
    uncovered months show as n/a)."""
    runs = [r async for r in db.escaped_bug_runs.find({"project": project.upper()}).sort("created_at", -1)]
    with_excl = [r for r in runs if (r.get("params") or {}).get("exclude_handoffs") is not None] or runs
    first_day = window.first_day.isoformat()
    covering = [r for r in with_excl if str(r.get("since") or "9999") <= first_day and not r.get("until")]
    return (covering or with_excl or [None])[0]


# ---------------------------------------------------------------------------
# Jira
# ---------------------------------------------------------------------------


class JiraCounts:
    def __init__(self, client: httpx.Client):
        self.client = client
        self.calls = 0

    def keys(self, jql: str, cap: int = 2000) -> list[str]:
        return sorted(i["key"] for i in self.issues(jql, cap=cap))

    def issues(self, jql: str, fields: tuple[str, ...] = ("key",), cap: int = 2000) -> list[dict]:
        from ..jira_auth import require_authenticated_sync

        seen: dict[str, dict] = {}
        token = None
        while True:
            body: dict[str, Any] = {"jql": jql, "fields": list(fields), "maxResults": 100}
            if token:
                body["nextPageToken"] = token
            r = self.client.post("/rest/api/3/search/jql", json=body)
            self.calls += 1
            # A refused token is 200 + no issues: never publish that as zero.
            require_authenticated_sync(self.client, r)
            r.raise_for_status()
            data = r.json()
            seen.update((i["key"], i) for i in data.get("issues", []))
            token = data.get("nextPageToken")
            if data.get("isLast", True) or not token or len(seen) >= cap:
                return list(seen.values())

    def status_moves(self, key: str) -> list[tuple[datetime, str, str]]:
        moves, start = [], 0
        while True:
            r = self.client.get(f"/rest/api/3/issue/{key}/changelog", params={"startAt": start, "maxResults": 100})
            self.calls += 1
            r.raise_for_status()
            data = r.json()
            for h in data.get("values", []):
                at = _jira_ts(h.get("created"))
                for it in h.get("items", []):
                    if it.get("field") == "status" and at:
                        moves.append((at, it.get("fromString") or "", it.get("toString") or ""))
            start += len(data.get("values", []))
            if data.get("isLast", True) or not data.get("values"):
                return sorted(moves)

    def time_zone(self) -> str | None:
        r = self.client.get("/rest/api/3/myself")
        self.calls += 1
        return r.json().get("timeZone") if r.status_code == 200 else None


def _jira_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:  # 2026-10-23T14:02:39.315-0700
        return qs.aware(datetime.strptime(ts[:23] + ts[23:].replace(":", ""), "%Y-%m-%dT%H:%M:%S.%f%z"))
    except ValueError:
        return qs.aware(ts)


def _day(when: datetime) -> str:
    return when.astimezone(qs.PT).strftime("%Y-%m-%d %H:%M")


def read_jira(jc: JiraCounts, window: qs.Window, *, project: str, testing_status: str, bounce_from: list[str],
              bounce_to: list[str], bug_types: list[str], max_changelogs: int) -> tuple[dict, dict]:
    """``(escaped_jira, bounce_jira)`` for the two sections."""
    tz = jc.time_zone()
    tz_note = None if tz == "America/Los_Angeles" else (
        f"Jira JQL dates are read in the Jira account's time zone ({tz or 'unknown'}), not Pacific; "
        "counts near a month edge may shift by a few hours.")
    types = ", ".join(f'"{t}"' for t in bug_types)
    filed, resolved, entered, bounced = {}, {}, {}, {}
    filed_notes: dict[str, str] = {}
    bounced_keys: set[str] = set()
    for m in window.months:
        lo, hi = _day(m.start), _day(m.end)
        bugs = jc.issues(f'project = {project} AND issuetype in ({types}) AND created >= "{lo}" '
                         f'AND created < "{hi}"', fields=("key", "reporter"))
        filed[m.key] = len(bugs)
        who = Counter(((b.get("fields") or {}).get("reporter") or {}).get("displayName") or "unknown"
                      for b in bugs)
        if who and len(bugs) >= 10:
            name, n = who.most_common(1)[0]
            if n * 2 > len(bugs):
                filed_notes[m.key] = (f"{m.label}: {n} of the {len(bugs)} {project} bugs were filed by one "
                                      f"reporter ({name}); check for a bulk filing before reading a trend.")
        resolved[m.key] = len(jc.keys(f'project = {project} AND issuetype in ({types}) AND resolved >= "{lo}" '
                                      f'AND resolved < "{hi}"'))
        during = f'DURING ("{lo}", "{_day(m.end - timedelta(minutes=1))}")'
        entered[m.key] = len(jc.keys(f'project = {project} AND status CHANGED TO "{testing_status}" {during}'))
        moves = " OR ".join(f'status CHANGED FROM "{f}" TO "{t}" {during}' for f in bounce_from for t in bounce_to)
        keys = jc.keys(f"project = {project} AND ({moves})")
        bounced[m.key] = len(keys)
        bounced_keys.update(keys)
    bounces: dict[str, list[datetime]] = {}
    repeat_note = None
    if len(bounced_keys) > max_changelogs:
        repeat_note = (f"{len(bounced_keys)} bounced tickets is more than --max-jira-changelogs "
                       f"({max_changelogs}); repeat bounces not read.")
    else:
        for key in sorted(bounced_keys):
            bounces[key] = [at for at, f, t in jc.status_moves(key)
                            if f in bounce_from and t in bounce_to and window.start <= at < window.end]
    return ({"filed": filed, "resolved": resolved, "filed_notes": filed_notes, "note": None},
            {"entered": entered, "bounced": bounced, "bounces": bounces, "repeat_note": repeat_note,
             "note": None, "tz_note": tz_note})


# ---------------------------------------------------------------------------
# GitHub Actions
# ---------------------------------------------------------------------------


def read_github(client: httpx.Client, window: qs.Window, workflows: list[dict], *, min_remaining: int,
                max_pages: int) -> tuple[dict, str | None, dict]:
    """``(results, reason, usage)``; ``reason`` set means nothing was read."""
    rl = client.get("/rate_limit")
    if rl.status_code == 401:
        return {}, "GitHub refused the token (401)", {}
    if rl.status_code != 200:
        return {}, f"GitHub /rate_limit answered {rl.status_code}", {}
    core = (rl.json().get("resources") or {}).get("core") or {}
    remaining = int(core.get("remaining", 0))
    usage = {"remaining_before": remaining, "calls": 0}
    if remaining < min_remaining:
        return {}, (f"shared GitHub quota is low ({remaining} core calls left, floor {min_remaining}); "
                    "not read"), usage
    created = (f"{window.start.strftime('%Y-%m-%dT%H:%M:%SZ')}.."
               f"{(window.end - timedelta(seconds=1)).strftime('%Y-%m-%dT%H:%M:%SZ')}")
    results: dict[str, dict] = {}
    for wf in workflows:
        key = f"{wf['repo']}:{wf['file']}"
        runs: list[dict] = []
        page = 1
        while True:
            r = client.get(f"/repos/{wf['repo']}/actions/workflows/{wf['file']}/runs",
                           params={"created": created, "per_page": 100, "page": page,
                                   "exclude_pull_requests": "true"})
            usage["calls"] += 1
            if r.status_code in (403, 404):
                results[key] = {"error": f"workflow not found or not readable with the bot's token "
                                         f"({r.status_code})"}
                break
            if r.status_code != 200:
                results[key] = {"error": f"GitHub answered {r.status_code}"}
                break
            data = r.json()
            batch = data.get("workflow_runs") or []
            runs += [{"status": x.get("status"), "conclusion": x.get("conclusion"),
                      "created_at": x.get("created_at"), "run_attempt": x.get("run_attempt"),
                      "event": x.get("event")} for x in batch]
            total = int(data.get("total_count") or 0)
            if len(runs) >= total or not batch:
                results[key] = {"runs": runs, "total": total}
                break
            if page >= max_pages:
                results[key] = {"error": f"{total} runs is more than --max-github-pages ({max_pages}) × 100; "
                                         "not counted"}
                break
            page += 1
    return results, None, usage


# ---------------------------------------------------------------------------
# The whole card
# ---------------------------------------------------------------------------


async def build(*, db, window: qs.Window, project: str, use_jira: bool = True, use_github: bool = True,
                workflows: list[dict] | None = None, testing_status: str = "In Testing",
                bounce_from: list[str] | None = None, bounce_to: list[str] | None = None,
                min_github_remaining: int = 500, max_github_pages: int = 5, max_jira_changelogs: int = 200,
                jira_factory: Callable[[], httpx.Client] | None = None,
                github_factory: Callable[[], httpx.Client] | None = None,
                now: datetime | None = None) -> dict:
    bounce_from = bounce_from or ["In Testing", "Ready for UAT"]
    bounce_to = bounce_to or ["In Progress", "To Do"]
    workflows = workflows if workflows is not None else [qs.parse_workflow(s) for s in
                                                         settings.quality_scorecard_workflows]
    notes = qs.Notes()
    data = await read_mongo(db, window, project)
    sources = {"mongo": "uat_runs, case_results, runs, escaped_bug_runs/links (read-only)"}

    esc_jira = bounce_jira = None
    jira_reason = None
    if not use_jira:
        jira_reason = "skipped (--no-jira)"
    elif not (settings.jira_url and settings.jira_username and settings.jira_api_token) and jira_factory is None:
        jira_reason = "no Jira credentials configured"
    else:
        try:
            factory = jira_factory or (lambda: httpx.Client(
                base_url=settings.jira_url, auth=(settings.jira_username, settings.jira_api_token), timeout=60))
            with factory() as client:
                jc = JiraCounts(client)
                esc_jira, bounce_jira = read_jira(
                    jc, window, project=project, testing_status=testing_status, bounce_from=bounce_from,
                    bounce_to=bounce_to, bug_types=list(settings.escaped_bug_issue_types or ["Bug"]),
                    max_changelogs=max_jira_changelogs)
                sources["jira"] = f"{jc.calls} read-only calls"
        except Exception as e:  # noqa: BLE001 — any Jira failure shows as n/a, never as zeros
            logger.warning("quality scorecard: Jira read failed: %s", e)
            jira_reason = f"read failed ({type(e).__name__}: {str(e)[:160]})"
            esc_jira = bounce_jira = None
    if bounce_jira and bounce_jira.get("tz_note"):
        tzn = notes.add(bounce_jira["tz_note"])
        esc_jira["note"] = bounce_jira["note"] = tzn
    if jira_reason:
        sources["jira"] = jira_reason

    gh_results: dict = {}
    gh_reason = None
    if not workflows:
        gh_reason = None
    elif not use_github:
        gh_reason = "skipped (--no-github)"
    elif not settings.github_token and github_factory is None:
        gh_reason = "no GITHUB_TOKEN configured"
    else:
        try:
            factory = github_factory or (lambda: httpx.Client(
                base_url="https://api.github.com", timeout=30,
                headers={"Accept": "application/vnd.github+json", "User-Agent": "jira-testplan-bot",
                         "Authorization": f"Bearer {settings.github_token}"}))
            with factory() as client:
                gh_results, gh_reason, usage = read_github(client, window, workflows,
                                                           min_remaining=min_github_remaining,
                                                           max_pages=max_github_pages)
                if usage:
                    sources["github"] = (f"{usage.get('calls', 0)} read-only calls "
                                         f"({usage.get('remaining_before')} core left before)")
        except Exception as e:  # noqa: BLE001
            logger.warning("quality scorecard: GitHub read failed: %s", e)
            gh_reason = f"read failed ({type(e).__name__})"
    if gh_reason:
        sources["github"] = gh_reason

    sections = {
        "escaped": qs.escaped_section(window, notes, n4_run=data["n4_run"], n4_links=data["n4_links"],
                                      jira=esc_jira, jira_reason=jira_reason, project=project),
        "bounce": qs.bounce_section(window, notes, runs=data["runs"], finals=data["finals"],
                                    all_runs=data["all_runs"], jira=bounce_jira, jira_reason=jira_reason,
                                    testing_status=testing_status, bounce_from=bounce_from, bounce_to=bounce_to),
        "uat": qs.uat_section(window, notes, plans=data["plans"], all_plans_first=data["first_plan"],
                              runs=data["runs"], all_runs=data["all_runs"], finals=data["finals"],
                              hand_marks=data["hand_marks"]),
        "ci": qs.ci_section(window, notes, workflows=workflows, results=gh_results, reason=gh_reason),
    }
    now = qs.aware(now) or datetime.now(qs.UTC)
    return {
        "meta": {
            "project": project,
            "generated_at": now.astimezone(qs.PT).strftime("%Y-%m-%d %H:%M %Z"),
            "window": {"first_day": window.first_day.isoformat(), "last_day": window.last_day.isoformat(),
                       "start_utc": window.start.isoformat(), "end_utc": window.end.isoformat(),
                       "time_zone": "America/Los_Angeles"},
            "months": [{"key": m.key, "label": m.label, "partial": m.partial,
                        "start_utc": m.start.isoformat(), "end_utc": m.end.isoformat()} for m in window.months],
            "sources": sources,
        },
        "sections": sections,
        "notes": notes.items,
    }
