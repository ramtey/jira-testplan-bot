"""Escaped bugs per ticket (goal N4): the reads and the run.

One run answers, for every ticket that left QA since a date:

1. Which bugs escaped? Bugs filed after the ticket's sign-off that trace back
   to it, by Jira links and the bug's own words (deterministic), Bug Lens's
   blamed PR (the f744ab0 ``match_ticket_reason`` rule maps it to a ticket),
   and, weakest, the bug's fix PR changing the same files as the ticket's PR.
2. Did the ticket's test plan have a case that should have caught it? Text
   overlap against the plan's cases; a small model only where text cannot
   tell. The case's recorded result says whether it passed (missed), was not
   run, or there was no case (gap).
3. How long after sign-off was it found, and where (UAT, staging, prod)?

Everything here is read-only against Jira and GitHub. The only writes are the
run's own Mongo documents (``escaped_bug_repository``). Rules live in
``app/escaped_bugs.py``; the Markdown in ``escaped_bugs_report.py``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

from .. import escaped_bugs as eb
from ..adf_parser import extract_text_from_adf
from ..build_targets import branch_keys, match_ticket_reason, ticket_projects, title_keys
from ..config import settings
from ..http_retry import retrying_client

logger = logging.getLogger(__name__)

_PR_URL = re.compile(r"github\.com/([^/]+)/([^/]+)/pull/(\d+)")


def _iso(d: datetime | None) -> str | None:
    return d.astimezone(timezone.utc).isoformat(timespec="seconds") if d else None


def _days(a: datetime, b: datetime) -> float:
    return round((b - a).total_seconds() / 86400.0, 1)


# ---------------------------------------------------------------------------
# Jira reads
# ---------------------------------------------------------------------------


class JiraReader:
    """The few read-only Jira calls a run needs. Swappable in tests."""

    def __init__(self, jira=None):
        from ..jira_client import JiraClient

        self.jira = jira or JiraClient()
        self.base = self.jira.base_url
        self.sem = asyncio.Semaphore(6)

    def _headers(self) -> dict:
        return {**self.jira._headers(), "Content-Type": "application/json"}

    async def search(self, jql: str, fields: list[str], *, expand: str | None = None,
                     limit: int = 2000) -> list[dict]:
        out: list[dict] = []
        token = None
        async with retrying_client(timeout=60) as client:
            while len(out) < limit:
                body: dict[str, Any] = {"jql": jql, "fields": fields, "maxResults": 100}
                if expand:
                    body["expand"] = expand
                if token:
                    body["nextPageToken"] = token
                r = await client.post(f"{self.base}/rest/api/3/search/jql", headers=self._headers(), json=body)
                r.raise_for_status()
                # An anonymous answer is 200 with no issues: "0 escaped bugs".
                await self.jira._ensure_authenticated(r)
                data = r.json()
                out += data.get("issues") or []
                token = data.get("nextPageToken")
                if not token:
                    break
        return out

    async def changelog(self, key: str) -> list[dict]:
        """The whole changelog. Search results carry at most 100 histories."""
        out: list[dict] = []
        start = 0
        async with self.sem, retrying_client(timeout=30) as client:
            while True:
                r = await client.get(f"{self.base}/rest/api/3/issue/{key}/changelog",
                                     headers=self._headers(), params={"startAt": start, "maxResults": 100})
                r.raise_for_status()
                data = r.json()
                vals = data.get("values") or []
                out += vals
                start += len(vals)
                if not vals or data.get("isLast", True) or start >= (data.get("total") or 0):
                    break
        return out

    async def dev_prs(self, issue_id: str) -> list[dict] | None:
        """PRs Jira's dev panel shows for an issue: ``{url, title, branch,
        repo, status}``. None when the read failed (never "no PRs")."""
        rows: list[dict] = []
        try:
            async with self.sem, retrying_client(timeout=20) as client:
                r = await client.get(f"{self.base}/rest/dev-status/latest/issue/summary",
                                     headers=self._headers(), params={"issueId": issue_id})
                if r.status_code != 200:
                    return None
                by_type = (((r.json().get("summary") or {}).get("pullrequest") or {})
                           .get("byInstanceType") or {})
                for app_type in by_type:
                    d = await client.get(f"{self.base}/rest/dev-status/latest/issue/detail",
                                         headers=self._headers(),
                                         params={"issueId": issue_id, "applicationType": app_type,
                                                 "dataType": "pullrequest"})
                    if d.status_code != 200:
                        return None
                    for detail in d.json().get("detail") or []:
                        for pr in detail.get("pullRequests") or []:
                            m = _PR_URL.search(pr.get("url") or "")
                            if not m:
                                continue
                            rows.append({"url": pr["url"], "title": pr.get("name") or "",
                                         "branch": ((pr.get("source") or {}).get("branch") or ""),
                                         "repo": f"{m.group(1)}/{m.group(2)}".lower(),
                                         "number": int(m.group(3)),
                                         "status": pr.get("status") or ""})
        except Exception as e:  # noqa: BLE001 — recorded by the caller as unread
            logger.warning("dev-status read failed for issue %s: %s", issue_id, e)
            return None
        seen, unique = set(), []
        for row in rows:
            if row["url"] not in seen:
                seen.add(row["url"])
                unique.append(row)
        return unique


# ---------------------------------------------------------------------------
# GitHub reads (weak signal and Bug Lens branches only)
# ---------------------------------------------------------------------------


class GitHubFiles:
    """Changed files per PR, within a call budget. Read-only."""

    def __init__(self, budget: int, token: str | None = None):
        self.token = token if token is not None else settings.github_token
        self.budget = budget
        self.calls = 0
        self.exhausted = False
        self.cache: dict[str, list[str] | None] = {}
        self.branch_cache: dict[str, str | None] = {}

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json"}

    async def remaining(self) -> int | None:
        if not self.token:
            return None
        try:
            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.get("https://api.github.com/rate_limit", headers=self._headers())
                return int(((r.json().get("resources") or {}).get("core") or {}).get("remaining"))
        except Exception:  # noqa: BLE001
            return None

    def _spend(self) -> bool:
        if not self.token or self.calls >= self.budget:
            self.exhausted = True
            return False
        self.calls += 1
        return True

    async def files(self, repo: str, number: int) -> list[str] | None:
        key = f"{repo}#{number}"
        if key in self.cache:
            return self.cache[key]
        if not self._spend():
            return None
        try:
            async with retrying_client(timeout=20) as c:
                r = await c.get(f"https://api.github.com/repos/{repo}/pulls/{number}/files",
                                headers=self._headers(), params={"per_page": 100})
                r.raise_for_status()
                self.cache[key] = [f.get("filename") for f in r.json() if f.get("filename")]
        except Exception as e:  # noqa: BLE001
            logger.warning("could not read files of %s: %s", key, e)
            self.cache[key] = None
        return self.cache[key]

    async def branch(self, repo: str, number: int) -> str | None:
        key = f"{repo}#{number}"
        if key in self.branch_cache:
            return self.branch_cache[key]
        if not self._spend():
            return None
        try:
            async with retrying_client(timeout=20) as c:
                r = await c.get(f"https://api.github.com/repos/{repo}/pulls/{number}", headers=self._headers())
                r.raise_for_status()
                self.branch_cache[key] = ((r.json().get("head") or {}).get("ref")) or None
        except Exception as e:  # noqa: BLE001
            logger.warning("could not read branch of %s: %s", key, e)
            self.branch_cache[key] = None
        return self.branch_cache[key]


# ---------------------------------------------------------------------------
# Shaping Jira issues
# ---------------------------------------------------------------------------


def _text(value: Any) -> str:
    if isinstance(value, dict):
        return extract_text_from_adf(value) or ""
    return str(value or "")


def _bot_comment(c: dict) -> bool:
    from ..jira_client import carries_bot_plan_marker, is_blocked_bot_display_name

    author = (c.get("author") or {}).get("displayName")
    body = _text(c.get("body"))
    return bool(is_blocked_bot_display_name(author) or carries_bot_plan_marker(body))


def shape_bug(issue: dict) -> dict:
    f = issue.get("fields") or {}
    extra = [_text(f.get(fid)) for fid in (settings.escaped_bug_text_fields or [])]
    text = eb.clean_bug_text("\n".join([_text(f.get("description"))] + extra))
    comments = [c for c in ((f.get("comment") or {}).get("comments") or []) if not _bot_comment(c)]
    return {
        "key": issue.get("key"),
        "id": issue.get("id"),
        "summary": f.get("summary") or "",
        "text": text,
        "comments": [_text(c.get("body")) for c in comments],
        "comments_complete": ((f.get("comment") or {}).get("total", 0)
                              <= len((f.get("comment") or {}).get("comments") or [])),
        "issuelinks": f.get("issuelinks") or [],
        "parent_key": (f.get("parent") or {}).get("key"),
        "created": eb.parse_ts(f.get("created")),
        "status": (f.get("status") or {}).get("name"),
        "labels": f.get("labels") or [],
        "reporter": (f.get("reporter") or {}).get("displayName"),
    }


# ---------------------------------------------------------------------------
# Mongo reads: Bug Lens and the plan
# ---------------------------------------------------------------------------


async def bug_lens_rows(db, bug_keys: list[str]) -> dict[str, list[dict]]:
    """``{bug key: [blame entry, …]}`` from stored Bug Lens analyses, plus
    their ``regression_introduced_by`` text as a pseudo-entry."""
    out: dict[str, list[dict]] = {}
    if not bug_keys:
        return out
    runs = await db["runs"].find({"run_type": "bug_lens", "ticket_keys": {"$in": bug_keys}},
                                 {"_id": 1, "ticket_keys": 1}).to_list(length=None)
    keys_by_run = {r["_id"]: [k for k in r.get("ticket_keys") or [] if k in bug_keys] for r in runs}
    if not keys_by_run:
        return out
    async for a in db["bug_analyses"].find({"run_id": {"$in": list(keys_by_run)}},
                                           {"run_id": 1, "blame_evidence": 1, "regression_introduced_by": 1}):
        for bug in keys_by_run.get(a["run_id"], []):
            rows = out.setdefault(bug, [])
            rows += [dict(b, run_id=a["run_id"]) for b in a.get("blame_evidence") or [] if isinstance(b, dict)]
            if a.get("regression_introduced_by"):
                rows.append({"introduced_by": str(a["regression_introduced_by"]), "run_id": a["run_id"]})
    return out


async def map_bug_lens(entries: list[dict], ticket_keys: set[str], project: str,
                       gh: GitHubFiles | None) -> tuple[list[dict], list[str]]:
    """Bug Lens blame entries to ``[{"ticket", "reason"}]``, by the f744ab0 rule:
    a blamed PR belongs to a ticket when its branch starts with the key or its
    title starts with (or is tagged with) it. Returns the rows and what could
    not be read."""
    projects = ticket_projects([f"{project}-1"])
    rows, unread = [], []
    for e in entries:
        if e.get("introduced_by"):
            for k in eb.key_mentions(e["introduced_by"], ticket_keys):
                rows.append({"ticket": k, "reason": f"Bug Lens says it was introduced by {k}"})
            continue
        if e.get("blamed_own_fix") or not isinstance(e.get("pr_number"), int):
            continue
        repo, num = (e.get("repo") or "").lower(), e["pr_number"]
        pr = {"title": e.get("pr_title") or "", "source_branch": None}
        tkeys, _ = title_keys(pr["title"], projects)
        if not tkeys and gh is not None:
            pr["source_branch"] = await gh.branch(repo, num)
            if pr["source_branch"] is None:
                unread.append(f"branch of {repo}#{num} (Bug Lens blame)")
        candidates = set(tkeys) | set(branch_keys(pr["source_branch"], projects))
        for k in sorted(candidates & ticket_keys):
            match, why = match_ticket_reason(pr, [k], [])
            if match in ("branch", "title"):
                where = f"{e.get('path')}:{e.get('line')}" if e.get("path") else "the suspect line"
                rows.append({"ticket": k, "reason": f"Bug Lens blamed {where} on {repo}#{num} ({why})"})
    return rows, unread


async def plan_for_ticket(db, key: str):
    """``(run, plan, source)`` for the plan the ticket was tested from, or None.

    The counted live plan first (``live_plan.resolve_live_plan``: what the
    tester worked from, a group plan for a member with none of its own); else
    the last one posted to Jira; else the latest one generated.
    """
    from ..db import crud
    from ..db.models.plan import GeneratedPlan
    from ..db.models.run import Run
    from ..repositories import plan_repository
    from .live_plan import resolve_live_plan

    found = await resolve_live_plan(db, key)
    if found is not None:
        return found.run, found.plan, "live"
    run_ids = await plan_repository._run_ids_for_ticket(db, key)
    if not run_ids:
        return None
    for query, source in (({"posted_at": {"$ne": None}}, "last posted"), ({}, "latest, never posted")):
        plan = await crud.find_one(db, GeneratedPlan, {"run_id": {"$in": run_ids}, **query},
                                   sort=[("posted_at" if query else "created_at", -1)])
        if plan is not None:
            run = await crud.find_one(db, Run, {"_id": plan.run_id})
            if run is not None:
                return run, plan, source
    return None


async def case_states(db, run, plan) -> dict[str, str]:
    """``{case id: passed | failed | not_run}`` for each case with a result."""
    from ..repositories import test_plan_progress_repository as tpp
    from . import progress_key as pk

    key = pk.build_progress_key(list(run.ticket_keys or []), plan.body)
    states = await tpp.states_for_key(db, progress_key=key)
    out: dict[str, str] = {}
    for cid, s in states.items():
        e = s.effective
        if e == "legacy":
            out[cid] = "passed"
        elif e is not None and getattr(e, "status", None) in ("passed", "failed", "not_run"):
            out[cid] = e.status
        elif s.pending is not None and s.pending.status == "not_run":
            out[cid] = "not_run"
    return out


# ---------------------------------------------------------------------------
# The small model, only where text cannot tell
# ---------------------------------------------------------------------------

MATCH_SYSTEM = (
    "You decide whether a QA test plan had a test case that should have caught a bug "
    "found later. Answer `match` only when one case exercises the same behaviour as the "
    "bug (same feature, same action, same condition), so that running it as written on "
    "the buggy build would have failed. A case on the same screen that checks something "
    "else is `no_match`. Reply with the report_match tool."
)
MATCH_TOOL = {
    "name": "report_match",
    "description": "Report whether one plan case should have caught the bug.",
    "input_schema": {
        "type": "object",
        "properties": {
            "verdict": {"type": "string", "enum": ["match", "no_match"]},
            "case_id": {"type": ["string", "null"], "description": "The matching case id, or null."},
            "reason": {"type": "string", "description": "One sentence."},
        },
        "required": ["verdict", "reason"],
    },
}


async def ask_model(bug: dict, ranked: list[tuple[float, dict]], *, llm=None) -> dict:
    """``{"verdict", "case_id", "reason", "model", "cost_usd"}``. Raises on failure."""
    from ..llm_client import ClaudeClient
    from . import llm_usage

    client = llm or ClaudeClient()
    cases = [{"id": c["id"], "text": eb.case_text(c)[:1200]} for _, c in ranked[:8]]
    payload = {"bug": {"summary": bug["summary"], "details": (bug.get("text") or "")[:2500]}, "cases": cases}
    model = settings.escaped_bug_match_model
    data = await client._post_messages(
        {"model": model, "max_tokens": 2000, "system": MATCH_SYSTEM,
         "messages": [{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
         "tools": [MATCH_TOOL], "tool_choice": {"type": "tool", "name": "report_match"}},
        timeout=30.0,
    )
    block = next((b for b in data.get("content") or [] if b.get("type") == "tool_use"), None)
    if block is None:
        raise ValueError("the model answered without the report tool")
    inp = block.get("input") or {}
    ids = {c["id"] for c in cases}
    verdict = inp.get("verdict")
    case_id = inp.get("case_id") if inp.get("case_id") in ids else None
    if verdict not in ("match", "no_match") or (verdict == "match" and case_id is None):
        raise ValueError(f"unusable model answer: {inp!r}"[:200])
    usage = data.get("usage") or {}
    cost = llm_usage.cost_of(data.get("model") or model, usage) if usage else None
    return {"verdict": verdict, "case_id": case_id, "reason": str(inp.get("reason") or "")[:300],
            "model": data.get("model") or model, "cost_usd": float(cost) if cost is not None else None}


async def coverage(db, bug: dict, ticket_key: str, *, model_budget: dict, llm=None,
                   plan_cache: dict) -> dict:
    """What the ticket's plan says about this bug."""
    if ticket_key not in plan_cache:
        try:
            found = await plan_for_ticket(db, ticket_key)
            if found is None:
                plan_cache[ticket_key] = None
            else:
                from . import progress_key as pk

                run, plan, source = found
                plan_cache[ticket_key] = {
                    "plan_id": plan.id, "version": getattr(plan, "version", None), "source": source,
                    "cases": pk.cases_by_id(plan.body), "states": await case_states(db, run, plan),
                }
        except Exception as e:  # noqa: BLE001 — unread is not "no plan"
            logger.warning("plan read failed for %s: %s", ticket_key, e)
            plan_cache[ticket_key] = {"error": f"{type(e).__name__}: {e}"[:200]}
    p = plan_cache[ticket_key]
    if p is None:
        return {"outcome": eb.NO_PLAN, "method": "lookup", "reason": "the bot has no stored plan for this ticket"}
    if p.get("error"):
        return {"outcome": eb.UNDECIDED, "method": "lookup", "reason": f"could not read the plan: {p['error']}"}
    base = {"plan_id": p["plan_id"], "plan_version": p["version"], "plan_source": p["source"],
            "case_count": len(p["cases"])}
    bug_text = f"{bug['summary']}\n{bug['summary']}\n{bug.get('text') or ''}"
    ranked = eb.rank_cases(bug_text, p["cases"])
    decision, case, reason = eb.text_decision(ranked)
    method = "text"
    model_info = None
    if decision == "unsure":
        if model_budget["left"] <= 0:
            return {**base, "outcome": eb.UNDECIDED, "method": "text", "reason": reason + "; model not asked (budget or off)",
                    "top_cases": [(s, c["id"]) for s, c in ranked[:3]]}
        model_budget["left"] -= 1
        try:
            ans = await ask_model(bug, ranked, llm=llm)
        except Exception as e:  # noqa: BLE001 — a failed call is undecided, never a gap
            return {**base, "outcome": eb.UNDECIDED, "method": "model_failed",
                    "reason": f"{reason}; the model call failed ({type(e).__name__})",
                    "top_cases": [(s, c["id"]) for s, c in ranked[:3]]}
        model_budget["cost_usd"] += ans.get("cost_usd") or 0.0
        method, model_info = "model", ans["model"]
        if ans["verdict"] == "match":
            case = next(c for _, c in ranked if c["id"] == ans["case_id"])
            decision, reason = "match", f"{ans['reason']} ({reason})"
        else:
            decision, reason = eb.GAP, f"{ans['reason']} ({reason})"
    out = {**base, "method": method, "model": model_info, "reason": reason,
           "top_cases": [(s, c["id"]) for s, c in ranked[:3]]}
    if decision == eb.GAP:
        return {**out, "outcome": eb.GAP}
    state = p["states"].get(case["id"])
    return {**out, "outcome": eb.outcome_for_case(state, bool(p["states"])), "case_id": case["id"],
            "case_title": case.get("title"), "case_state": state or "unmarked",
            "case_optional": bool(case.get("optional"))}


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------


def _jql_date(d: date | str) -> str:
    return d.isoformat() if isinstance(d, date) else str(d)


async def collect(*, project: str, since: date, until: date | None = None, db=None,
                  reader: JiraReader | None = None, use_model: bool = True, max_model_calls: int = 60,
                  use_github: bool = True, max_github_calls: int = 300, llm=None,
                  gh: GitHubFiles | None = None, qa_statuses: list[str] | None = None,
                  signoff_statuses: list[str] | None = None) -> dict:
    """Compute one run. Returns ``{"run": doc, "links": [...]}``; saves nothing.

    ``qa_statuses`` / ``signoff_statuses`` override the settings for this run
    only (another team's workflow: Books' ZIP leaves QA from Testing to UAT)."""
    project = project.upper()
    reader = reader or JiraReader()
    started = datetime.now(timezone.utc)
    unread: list[str] = []
    notes: list[str] = []
    since_dt = datetime.combine(since, datetime.min.time(), tzinfo=timezone.utc)
    until_dt = datetime.combine(until, datetime.max.time(), tzinfo=timezone.utc) if until else None

    # 1. Tickets that left QA in the window, with their sign-offs.
    from_st = list(qa_statuses or settings.escaped_bug_qa_statuses)
    to_st = list(signoff_statuses or settings.escaped_bug_signoff_statuses)
    window = f'AFTER "{_jql_date(since)}"' + (f' BEFORE "{_jql_date(until)}"' if until else "")
    froms = " OR ".join(f'status CHANGED FROM "{s}" {window}' for s in from_st)
    issues = await reader.search(f"project = {project} AND ({froms}) ORDER BY key ASC",
                                 ["summary", "issuetype", "status", "created", "labels"], expand="changelog")
    tickets: dict[str, dict] = {}
    for issue in issues:
        cl = issue.get("changelog") or {}
        histories = cl.get("histories") or []
        if (cl.get("total") or 0) > len(histories):
            try:
                histories = await reader.changelog(issue["key"])
            except Exception as e:  # noqa: BLE001
                unread.append(f"full changelog of {issue['key']} ({type(e).__name__}); used the first {len(histories)} entries")
        changes = eb.status_changes(histories)
        offs = eb.signoffs(histories, from_st, to_st)
        in_window = [s for s in offs if s["at"] >= since_dt and (until_dt is None or s["at"] <= until_dt)]
        if not in_window:
            continue
        f = issue.get("fields") or {}
        tickets[issue["key"]] = {
            "key": issue["key"], "id": issue.get("id"), "summary": f.get("summary") or "",
            "type": (f.get("issuetype") or {}).get("name"), "status": (f.get("status") or {}).get("name"),
            "signoffs": offs, "changes": changes, "labels": f.get("labels") or [],
        }
    # Handoff tickets (QA / design-review hand-offs) are not escape sources: they
    # leave the signed-off count and every headline number. Their keys still go
    # through link detection so a bug that names one is recognised as set aside
    # (and a bare mention of it still counts as "where the bug came from").
    excluded: dict[str, dict] = {}
    for key, t in list(tickets.items()):
        why = eb.handoff_reason(key, t["summary"], t["labels"],
                                handoff_labels=settings.escaped_bug_handoff_labels,
                                handoff_keywords=settings.escaped_bug_handoff_keywords,
                                exclude_keys=settings.escaped_bug_exclude_keys)
        if why:
            excluded[key] = {**tickets.pop(key), "reason": why, "bugs_set_aside": [], "other_links": 0}
    ticket_keys = set(tickets)
    all_keys = ticket_keys | set(excluded)
    if not tickets and not excluded:
        # Never a silent zero: a team whose workflow names its statuses
        # differently gets 0 here, which reads exactly like "nothing shipped".
        notes.append(zero_signoffs_hint(project, from_st, to_st, len(issues)))

    # 2. Bugs filed since the window opened.
    types = ", ".join(f'"{t}"' for t in settings.escaped_bug_issue_types)
    fields = ["summary", "description", "issuelinks", "parent", "created", "status", "labels",
              "comment", "reporter"] + list(settings.escaped_bug_text_fields or [])
    bug_issues = await reader.search(
        f'project = {project} AND issuetype in ({types}) AND created >= "{_jql_date(since)}" ORDER BY created ASC',
        fields)
    bugs = [shape_bug(i) for i in bug_issues]
    incomplete = [b["key"] for b in bugs if not b["comments_complete"]]
    if incomplete:
        notes.append(f"{len(incomplete)} bug(s) have more comments than the search returns; only the first page was read: "
                     + ", ".join(incomplete[:10]))

    # 3. Bug Lens.
    gh = gh or (GitHubFiles(max_github_calls) if use_github else None)
    if gh is not None:
        left = await gh.remaining()
        if left is None:
            notes.append("GitHub rate limit could not be read; GitHub reads ran within the call budget anyway")
        elif left < settings.escaped_bug_min_github_remaining:
            notes.append(f"GitHub reads skipped: only {left} calls left on the shared token "
                         f"(threshold {settings.escaped_bug_min_github_remaining})")
            gh = None
    lens = {}
    if db is not None:
        try:
            lens = await bug_lens_rows(db, [b["key"] for b in bugs])
        except Exception as e:  # noqa: BLE001
            unread.append(f"Bug Lens analyses ({type(e).__name__}); Bug Lens signals missing from this run")

    # 4. Deterministic links, timing, where found.
    links: list[dict] = []
    before_signoff = 0
    set_aside_bugs: set[str] = set()
    for bug in bugs:
        if bug["created"] is None:
            unread.append(f"created date of {bug['key']}")
            continue
        lens_rows, lens_unread = await map_bug_lens(lens.get(bug["key"], []), all_keys, project, gh)
        unread += lens_unread
        sigs = eb.link_signals(bug, all_keys, comment_texts=bug["comments"], bug_lens=lens_rows)
        for tkey, signals in sigs.items():
            if tkey in excluded:
                # Counted as set aside only when it would have been an escape:
                # a confident link, filed after the handoff's first sign-off.
                link = _make_link(bug, excluded[tkey], signals, to_st)
                if link is not None and link["confidence"] in (eb.HIGH, eb.MEDIUM):
                    excluded[tkey]["bugs_set_aside"].append(
                        {"bug_key": bug["key"], "bug_summary": bug["summary"], "confidence": link["confidence"]})
                    set_aside_bugs.add(bug["key"])
                continue
            link = _make_link(bug, tickets[tkey], signals, to_st)
            if link is None:
                before_signoff += 1
                continue
            links.append(link)

    # 5. Weak tier: the bug's fix PR changes the ticket's files.
    strong_bugs = {link["bug_key"] for link in links} | set_aside_bugs
    weak_candidates = [b for b in bugs if b["key"] not in strong_bugs and b["created"] is not None]
    if gh is not None and weak_candidates:
        links += await _weak_links(db, reader, gh, weak_candidates, tickets, unread, to_st)
        if gh.exhausted:
            notes.append(f"GitHub call budget ({gh.budget}) ran out; some file-overlap (possible) links "
                         "were not checked")
    elif weak_candidates:
        notes.append("file-overlap (possible) links not computed: GitHub reads were off")

    # 6. Plan coverage for high and medium links.
    budget = {"left": max_model_calls if use_model else 0, "cost_usd": 0.0}
    plan_cache: dict = {}
    for link in links:
        if link["confidence"] in (eb.HIGH, eb.MEDIUM):
            bug = next(b for b in bugs if b["key"] == link["bug_key"])
            if db is None:
                link["coverage"] = {"outcome": eb.UNDECIDED, "method": "lookup", "reason": "no database"}
            else:
                link["coverage"] = await coverage(db, bug, link["ticket_key"], model_budget=budget,
                                                  llm=llm, plan_cache=plan_cache)

    # A set-aside bug still counts when it carries its own confident link to a
    # ticket that is not a handoff; say which ones do.
    counted = {link["bug_key"] for link in links if link["confidence"] in (eb.HIGH, eb.MEDIUM)}
    for t in excluded.values():
        for b in t["bugs_set_aside"]:
            b["counted_under_another_ticket"] = b["bug_key"] in counted
    excluded_docs = [
        {"key": t["key"], "summary": t["summary"], "type": t["type"], "labels": t["labels"],
         "reason": t["reason"], "first_signoff": _iso(t["signoffs"][0]["at"]),
         "bugs_set_aside": sorted(t["bugs_set_aside"], key=lambda b: b["bug_key"])}
        for t in sorted(excluded.values(), key=lambda t: t["key"])
    ]

    summary = eb.summarize(links, len(tickets))
    run_id = started.strftime("%Y%m%dT%H%M%SZ")
    run = {
        "_id": run_id, "project": project, "since": _jql_date(since), "until": _jql_date(until) if until else None,
        "created_at": started, "finished_at": datetime.now(timezone.utc),
        "params": {"use_model": use_model, "max_model_calls": max_model_calls, "use_github": use_github,
                   "max_github_calls": max_github_calls, "model": settings.escaped_bug_match_model,
                   "qa_statuses": list(from_st), "signoff_statuses": list(to_st),
                   "exclude_handoffs": {"labels": list(settings.escaped_bug_handoff_labels),
                                        "keywords": list(settings.escaped_bug_handoff_keywords),
                                        "keys": list(settings.escaped_bug_exclude_keys)}},
        "summary": summary,
        "counts": {"tickets_signed_off": len(tickets), "bugs_read": len(bugs),
                   "links_dropped_found_before_signoff": before_signoff,
                   "excluded_handoff_tickets": len(excluded_docs),
                   "bugs_set_aside": sum(len(t["bugs_set_aside"]) for t in excluded_docs),
                   "model_calls": (max_model_calls if use_model else 0) - budget["left"],
                   "model_cost_usd": round(budget["cost_usd"], 4),
                   "github_calls": gh.calls if gh is not None else 0},
        "unread": unread, "notes": notes,
        "excluded_tickets": excluded_docs,
        "tickets": [{"key": t["key"], "summary": t["summary"], "type": t["type"], "status": t["status"],
                     "first_signoff": _iso(t["signoffs"][0]["at"]),
                     "signoffs": [{"at": _iso(s["at"]), "to": s["to"], "by": s["by"]} for s in t["signoffs"]]}
                    for t in sorted(tickets.values(), key=lambda t: t["key"])],
    }
    return {"run": run, "links": links}


def zero_signoffs_hint(project: str, qa_statuses: list[str], signoff_statuses: list[str],
                       left_qa_status: int | None = None) -> str:
    """What a run that found no signed-off ticket should say instead of "0"."""
    seen = ("" if left_qa_status is None else
            f" ({left_qa_status} ticket(s) left {', '.join(qa_statuses)} in the window, none of them to a sign-off status)"
            if left_qa_status else f" (no ticket left {', '.join(qa_statuses)} in the window)")
    return (f"0 signed-off tickets: no {project} ticket moved from {' / '.join(qa_statuses)} to "
            f"{' / '.join(signoff_statuses)} in the window{seen}. If {project}'s workflow names these statuses "
            "differently, rerun with --qa-status and --signoff-status (repeatable), e.g. "
            "--qa-status Testing --signoff-status UAT --signoff-status Done (API: qa_statuses, signoff_statuses).")


def _make_link(bug: dict, ticket: dict, signals: list[dict],
               signoff_statuses: list[str] | None = None) -> dict | None:
    """A link, or None when the bug was filed before the ticket's first
    sign-off (QA found it, or it predates the work: not an escape)."""
    first = ticket["signoffs"][0]["at"]
    if bug["created"] <= first:
        return None
    off = eb.last_signoff_before(ticket["signoffs"], bug["created"])
    status = eb.status_at(ticket["changes"], bug["created"])
    post_qa = {s.lower() for s in (signoff_statuses or settings.escaped_bug_signoff_statuses)}
    last_post = next((c["to"] for c in reversed(ticket["changes"])
                      if c["at"] <= bug["created"] and c["to"].lower() in post_qa), None)
    env, env_why = eb.found_in(f"{bug['summary']}\n{bug.get('text') or ''}", status, last_post)
    return {
        "bug_key": bug["key"], "bug_summary": bug["summary"], "bug_created": _iso(bug["created"]),
        "bug_status": bug["status"], "bug_reporter": bug.get("reporter"),
        "ticket_key": ticket["key"], "ticket_summary": ticket["summary"],
        "signoff_at": _iso(off["at"]), "signoff_to": off["to"], "signoff_by": off["by"],
        "days_to_escape": _days(off["at"], bug["created"]),
        "ticket_status_at_filing": status, "found_in": env, "found_in_reason": env_why,
        "signals": signals, "confidence": eb.confidence(signals),
    }


async def _own_prs(db, reader: JiraReader, ticket: dict, unread: list[str]) -> list[dict]:
    """The ticket's own PRs (``repo``, ``number``): the bot's stored
    provenance when it planned the ticket, else the dev panel filtered by
    the f744ab0 rule."""
    if "own_prs" in ticket:
        return ticket["own_prs"]
    prs: list[dict] = []
    if db is not None:
        run = await db["runs"].find_one(
            {"ticket_keys": ticket["key"], "source_provenance.pull_requests.0": {"$exists": True}},
            {"source_provenance.pull_requests": 1}, sort=[("_id", -1)])
        for pr in ((run or {}).get("source_provenance") or {}).get("pull_requests") or []:
            if pr.get("set_aside") or pr.get("ticket_match") == "other":
                continue
            m = _PR_URL.search(pr.get("url") or "")
            if m:
                prs.append({"repo": f"{m.group(1)}/{m.group(2)}".lower(), "number": int(m.group(3)),
                            "url": pr["url"], "via": "the bot's stored plan sources"})
    if not prs and ticket.get("id"):
        rows = await reader.dev_prs(ticket["id"])
        if rows is None:
            unread.append(f"dev-panel PRs of {ticket['key']}")
        for r in rows or []:
            match, _ = match_ticket_reason({"title": r["title"], "source_branch": r["branch"]}, [ticket["key"]], [])
            if match in ("branch", "title"):
                prs.append({**r, "via": "the dev panel (branch or title tagged)"})
    ticket["own_prs"] = prs
    return prs


async def _weak_links(db, reader: JiraReader, gh: GitHubFiles, bugs: list[dict], tickets: dict,
                      unread: list[str], signoff_statuses: list[str] | None = None) -> list[dict]:
    """Low ("possible") links: the bug's fix PR and the ticket's PR change the
    same files in the same repo, the ticket signed off before the bug was
    filed and at most ``escaped_bug_weak_window_days`` before."""
    out = []
    window = settings.escaped_bug_weak_window_days
    bugs = [b for b in bugs if b.get("id")]
    # The dev-panel reads are independent: do them side by side (the reader
    # caps concurrency), then walk the results.
    all_prs = await asyncio.gather(*(reader.dev_prs(b["id"]) for b in bugs))
    recent = [t for t in tickets.values()
              if any(0 <= (b["created"] - t["signoffs"][0]["at"]).days <= window for b in bugs)]
    await asyncio.gather(*(_own_prs(db, reader, t, unread) for t in recent))
    for bug, bug_prs in zip(bugs, all_prs):
        if bug_prs is None:
            unread.append(f"dev-panel PRs of {bug['key']} (file-overlap check)")
            continue
        best = None  # (overlap count, sign-off time, link)
        for bpr in bug_prs:
            # Only the bug's own fix: a PR whose branch or title carries the bug key.
            if match_ticket_reason({"title": bpr["title"], "source_branch": bpr["branch"]},
                                   [bug["key"]], [])[0] not in ("branch", "title"):
                continue
            bfiles = None
            # Nearest sign-off first, so a call budget goes to the likeliest tickets.
            for t in sorted(tickets.values(), key=lambda t: -t["signoffs"][0]["at"].timestamp()):
                first = t["signoffs"][0]["at"]
                if not (first < bug["created"] and (bug["created"] - first).days <= window):
                    continue
                if bug["key"] == t["key"]:
                    continue
                for tpr in await _own_prs(db, reader, t, unread):
                    if tpr["repo"] != bpr["repo"] or tpr["number"] == bpr["number"]:
                        continue
                    if bfiles is None:
                        bfiles = await gh.files(bpr["repo"], bpr["number"])
                        if bfiles is None:
                            if not gh.exhausted:
                                unread.append(f"files of {bpr['repo']}#{bpr['number']} ({bug['key']}'s PR)")
                            bfiles = []
                    if not bfiles:
                        break
                    tfiles = await gh.files(tpr["repo"], tpr["number"])
                    if tfiles is None:
                        if not gh.exhausted:
                            unread.append(f"files of {tpr['repo']}#{tpr['number']} ({t['key']}'s PR)")
                        continue
                    both = eb.meaningful_overlap(bfiles, tfiles)
                    own = eb.meaningful_overlap(bfiles, bfiles)
                    # Two shared files, or half of what the fix changed: one
                    # shared hot file (an App.tsx) says little.
                    if not both or (len(both) < 2 and len(both) * 2 < len(own)):
                        continue
                    shown = ", ".join(both[:3]) + (f" and {len(both) - 3} more" if len(both) > 3 else "")
                    sig = {"kind": "file_overlap", "strength": eb.LOW,
                           "reason": (f"{bug['key']}'s fix PR {bpr['repo']}#{bpr['number']} and {t['key']}'s PR "
                                      f"#{tpr['number']} both change {shown}")}
                    rank = (len(both), first.timestamp())
                    if best is None or rank > best[0]:
                        link = _make_link(bug, t, [sig], signoff_statuses)
                        if link:
                            best = (rank, link)
        if best is not None:
            out.append(best[1])
    return out


def _statuses(run: dict) -> tuple[list[str], list[str]] | None:
    p = run.get("params") or {}
    if "qa_statuses" not in p:
        return None
    return list(p["qa_statuses"]), list(p.get("signoff_statuses") or [])


class DegradedRun(RuntimeError):
    """The run's headline numbers cannot be trusted; nothing was saved."""

    def __init__(self, reasons: list[str]):
        super().__init__("; ".join(reasons))
        self.reasons = reasons


def week_start(now: datetime | None = None) -> datetime:
    """Monday 00:00 of the current ISO week, local time, as an aware datetime."""
    now = (now or datetime.now()).astimezone()
    return (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)


async def ran_this_week(db, *, project: str, since: date, now: datetime | None = None) -> dict | None:
    """The run saved this ISO week for this project and window, read from
    Mongo (never from a file), else None."""
    from ..repositories import escaped_bug_repository as repo

    return await repo.run_since(db, project=project, since=_jql_date(since),
                                saved_at_or_after=week_start(now).astimezone(timezone.utc))


async def run(*, project: str, since: date, until: date | None = None, persist: bool = True,
              report_path: str | None = None, report_dir: str | None = None, db=None,
              refuse_degraded: bool = False, **kw) -> dict:
    """Collect, render, save. ``{"run", "links", "markdown"}``.

    ``report_dir`` names the report after the run id, so a later run the same
    day never overwrites an earlier report."""
    from ..repositories import escaped_bug_repository as repo
    from .escaped_bugs_report import render

    if db is None:
        from ..db.mongo import get_db

        db = get_db()
    result = await collect(project=project, since=since, until=until, db=db, **kw)
    if refuse_degraded:
        why = eb.degraded_reasons(result["run"])
        if why:
            raise DegradedRun(why)
    previous = None
    try:
        previous = await repo.latest_run(db, project=project)
        if previous and previous.get("since") != result["run"]["since"]:
            previous = await repo.previous_run(db, {**result["run"], "created_at": result["run"]["created_at"]})
    except Exception as e:  # noqa: BLE001
        result["run"]["notes"].append(f"previous run could not be read ({type(e).__name__}); no week-over-week line")
    if previous and _statuses(previous) not in (None, _statuses(result["run"])):
        # A different definition of "signed off" is a different measure: a
        # delta against it would read as a change in escapes.
        result["run"]["notes"].append(
            f"no comparison with run {previous.get('_id')}: it counted a different move out of QA "
            f"({' / '.join(_statuses(previous)[0])} to {' / '.join(_statuses(previous)[1])})")
        previous = None
    if report_dir and not report_path:
        from pathlib import Path

        report_path = str(Path(report_dir) / (f"escaped-bugs-{project.upper()}-since-{_jql_date(since)}"
                                              f"-run-{result['run']['_id']}.md"))
    md = render(result["run"], result["links"], previous=previous)
    result["run"]["report_markdown"] = md
    if report_path:
        result["run"]["report_path"] = report_path
    if persist:
        await repo.save_run(db, result["run"], result["links"])
    result["markdown"] = md
    return result
