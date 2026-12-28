"""A Swarm fix brief for one failed UAT case (next-cycle plan c5). Builds; never sends.

When a case fails, Swarm could open a fix PR for a dev to review if it got
everything a developer needs in one place. This module packages that: the
ticket and case, the exact repro steps from the plan, expected vs actual, the
evidence (files, video timestamps, the t2 backend-check result), the build
that was tested, the ticket's own merged PRs (the 839f442 own-PRs rule) with
the changed files nearest the failure and short diff excerpts, the
environment and account label, and the ask: open a fix PR, do not merge.

**Nothing here sends.** There is no Slack, DM or Swarm call in this module or
in the route that uses it (``tests/test_swarm_fix_brief.py`` holds that). A
brief is saved as a ``draft``: a Markdown and a JSON file next to the run's
evidence, and a row in ``swarm_fix_briefs``.

The stored row keeps the handoff's ``json`` / ``dm_text`` / ``file_name``
shape, so ``swarm_autosend.messages_for`` splits it into Slack messages. The
one live send is ``swarm_fix_send`` (c5 step 2), run by hand with
``testplan swarm-fix-brief KEY --send`` after Ram approves; it claims the row
under the n16 send lock and refuses while ``before_send`` lists anything.
A row past ``draft`` (sending, sent, a reply recorded) is never rebuilt over:
``save`` leaves it as it was sent.

``same_ticket`` (``--same-ticket``): the failure is a regression on the
ticket under test, so the fix belongs to that ticket and no separate bug
ticket is filed. It satisfies the bug-ticket hold explicitly and is recorded
in the brief and the row.

Kyle's Friday routine triages and fixes the week's *bug tickets* (next-cycle
plan c5 note, Dec 3 1:1). So a brief names the failure's bug draft and its
Jira key when there is one, and ``before_send`` keeps "no bug ticket filed
yet" until a person files it: one ticket per bug, so his routine and Swarm
see the same bug and only one of them fixes it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any

from ..build_targets import short_name
from ..config import settings
from ..db.base import utcnow
from ..db.models.case_result import CaseResult
from ..repositories import bug_analysis_repository, plan_repository, uat_run_repository
from . import progress_key as progress_key_service
from .swarm_handoff import SECRET_KINDS, annotation_scan, pii_scan, scrub_accounts
from .swarm_notes import strip_notes

logger = logging.getLogger(__name__)

COLLECTION = "swarm_fix_briefs"
STATE = "draft"
FOLDER = "swarm-fix-briefs"
DIFF_FILES = 5
DIFF_LINES = 24
TEXT_CHARS = 700
SCHEMA_VERSION = 2

# ---------------------------------------------------------------------------
# The fix contract: one set of limits for the ask Swarm reads and for the
# guard that checks the PR it opens (swarm_fix_followup.guard_pr).
# ---------------------------------------------------------------------------

MAX_FILES = 5
MAX_LOC = 150  # additions + deletions
MAX_ATTEMPTS_PER_RUN = 1
# Paths a Swarm fix PR may never touch. A pattern ending in "/" is a folder
# anywhere in the path; any other is matched (case-insensitively) against the
# file name, or against the whole path when it has a "/".
FORBIDDEN_PATHS = (
    "migrations/", "migration/", "migrate/",
    "infra/", "infrastructure/", "terraform/", "*.tf", "*.tfvars", "helm/", "argo/", "argocd/",
    "k8s/", "kubernetes/", "values*.yaml", "values*.yml",
    ".env*", "*secret*", "*credential*", "*.pem", "*.key", "*.p12",
    ".github/workflows/", ".circleci/", ".gitlab-ci.yml", "jenkinsfile", "azure-pipelines.yml",
    "bitbucket-pipelines.yml", "codeowners",
)


def forbidden_path(path: str) -> str | None:
    """The ``FORBIDDEN_PATHS`` pattern ``path`` hits, or None."""
    from fnmatch import fnmatchcase

    low = (path or "").strip().lower()
    while low.startswith("./"):
        low = low[2:]
    low = low.lstrip("/")  # never lstrip("./"): it would eat the dot of .env / .github
    if not low:
        return None
    parts = low.split("/")
    for pat in FORBIDDEN_PATHS:
        if pat.endswith("/"):
            folder = pat.rstrip("/")
            if "/" in folder:
                if f"/{folder}/" in f"/{low}":
                    return pat
            elif folder in parts[:-1]:
                return pat
        elif fnmatchcase(low if "/" in pat else parts[-1], pat):
            return pat
    return None


def constraints() -> dict:
    return {"pr_mode": "draft_only", "max_files": MAX_FILES, "max_loc": MAX_LOC,
            "max_attempts_per_run": MAX_ATTEMPTS_PER_RUN, "require_local_tests": True, "no_jira_writes": True,
            "no_merge": True, "forbidden_paths": list(FORBIDDEN_PATHS)}


def ask_text(key: str, case_id: str) -> str:
    # The key stays upper-case: "sk-3488-happy-path-1" reads as an sk- API token to the PII scan.
    branch = f"swarm-fix/{key.upper()}-{case_id.replace(':', '-')}"
    return (f"Open a DRAFT fix PR only, on a new branch {branch} from target.base_sha, for a dev to review. "
            "Never merge it, never mark it ready, never push to the default branch, and never touch Jira. "
            f"Diff budget: at most {MAX_FILES} changed files and {MAX_LOC} changed lines (additions + deletions); "
            "if the fix needs more, do not open a PR: reply with the plan instead. "
            "Never change these paths: " + ", ".join(FORBIDDEN_PATHS) + ". "
            "Before opening the PR, run repro_cmd (or the repro steps when it is null) and the repo's own local "
            "unit tests and lint on your branch; reply with each command and its pass/fail result. "
            f"One attempt for this failing run: no retries. Reply in this thread with the PR link, the root cause "
            "in one line, and the test results. If you think the app is right and the expected result is wrong, "
            "say so instead of changing code.")


ASK = ask_text("<ticket>", "<case>")


class BriefRefused(Exception):
    def __init__(self, code: str, message: str, status: int = 404):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


# ---------------------------------------------------------------------------
# Text: no logins, no internal plan notes
# ---------------------------------------------------------------------------

# "rteymouri+agent2": a test login written without its domain. Swarm gets the
# label after the plus, never the username.
_PLUS_LOGIN = re.compile(r"(?<![\w.+-])[A-Za-z0-9._%-]+\+([A-Za-z0-9_-]+)(?![\w@+-])(?!\.\w)")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}")
_PLAN_NOTE = re.compile(r"\s*\[(?:Route|Note|Grounding|Source)[^\]]*\]")


def clean(text: Any, label: str = "the test login") -> str:
    """Plan or runner text as Swarm may read it."""
    if not isinstance(text, str):
        return ""
    out = strip_notes(text)
    out = scrub_accounts(out, label)
    out = _PLAN_NOTE.sub("", out)
    out = _PLUS_LOGIN.sub(lambda m: f"the '{m.group(1)}' login", out)
    out = _EMAIL.sub("<test account>", out)
    return " ".join(out.split())


def _clip(text: str, n: int = TEXT_CHARS) -> str:
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


# ---------------------------------------------------------------------------
# Which failure
# ---------------------------------------------------------------------------


def _latest(results: list[CaseResult]) -> dict[str, CaseResult]:
    out: dict[str, CaseResult] = {}
    for r in sorted(results, key=lambda r: r.id or 0):
        out[r.case_id] = r
    return out


async def _run_failures(db, run) -> list[CaseResult]:
    latest = _latest(await uat_run_repository.results_for_run(db, run.id))
    return [r for r in latest.values() if r.status == "failed"]


async def _mark_failures(db, key: str) -> dict[int, list[CaseResult]]:
    """Failures recorded on the plan outside any UAT run (a hand mark or a
    Swarm import), by plan id, latest result per case."""
    rows = await db[CaseResult.__collection__].find(
        {"progress_key": {"$regex": f"^{re.escape(key)}:"}, "run_id": None}).sort("_id", 1).to_list(None)
    by_plan: dict[int, list[CaseResult]] = {}
    for row in rows:
        r = CaseResult.model_validate(row)
        by_plan.setdefault(r.plan_id or 0, []).append(r)
    return {pid: [r for r in _latest(rs).values() if r.status == "failed"] for pid, rs in by_plan.items()}


async def pick(db, key: str, *, run_id: int | None = None, case_id: str | None = None) -> dict:
    """``{"run", "plan_id", "source", "failures"}`` for the ticket.

    With ``run_id``: that run's failed cases. Without: the newest group of
    failures, a UAT run's or the plan's own marks (SK-3261's Swarm import
    has no run), whichever holds the newest failed result."""
    key = key.strip().upper()
    groups: list[dict] = []
    if run_id is not None:
        run = await uat_run_repository.get(db, run_id)
        if run is None or key not in (run.ticket_key, *run.covered_keys):
            raise BriefRefused("no_run", f"no UAT run {run_id} on {key}")
        groups.append({"run": run, "plan_id": run.plan_id, "source": f"UAT run {run.id}",
                       "failures": await _run_failures(db, run)})
    else:
        for run in await uat_run_repository.list_for_ticket(db, ticket_key=key):
            failures = await _run_failures(db, run)
            if failures:
                groups.append({"run": run, "plan_id": run.plan_id, "source": f"UAT run {run.id}",
                               "failures": failures})
        for pid, failures in (await _mark_failures(db, key)).items():
            if failures:
                groups.append({"run": None, "plan_id": pid, "source": f"plan {pid} marks (no UAT run)",
                               "failures": failures})
    groups = [g for g in groups if g["failures"]]
    if not groups:
        raise BriefRefused("no_failure", f"no failed case on {key}" + (f" run {run_id}" if run_id else ""))
    group = max(groups, key=lambda g: max(r.id or 0 for r in g["failures"]))
    if case_id is not None:
        group["failures"] = [r for r in group["failures"] if r.case_id == case_id]
        if not group["failures"]:
            raise BriefRefused("case_not_failed", f"{case_id} has no failed result in {group['source']}")
    group["failures"].sort(key=lambda r: r.case_id)
    return group


# ---------------------------------------------------------------------------
# The likely change: own PRs, files near the failure, diff excerpts
# ---------------------------------------------------------------------------

_STOP = frozenset("""
able about after again also before build case check confirm could does done each either expected failed
first from have into just like more must none once only other same shows should some step steps still
than that their them then there these they this those through when where which while with without would
your test tests true false null open shows shown value values
""".split())


def _words(text: str) -> set[str]:
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text or "")
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) >= 4 and w not in _STOP}


def own_prs(body: dict) -> list[dict]:
    """The ticket's own PRs from the plan's provenance; set-aside rows
    (another ticket's PR) never ground a brief."""
    rows = ((body or {}).get("source_provenance") or {}).get("pull_requests") or []
    return [p for p in rows if isinstance(p, dict) and p.get("url")
            and not p.get("set_aside") and p.get("ticket_match") != "other"]


def _hunk(patch: str, words: set[str]) -> tuple[str, int]:
    hunks, cur = [], []
    for line in (patch or "").splitlines():
        if line.startswith("@@") and cur:
            hunks.append(cur)
            cur = []
        cur.append(line)
    if cur:
        hunks.append(cur)
    if not hunks:
        return "", 0
    best = max(hunks, key=lambda h: len(_words("\n".join(h)) & words))
    return "\n".join(best[:DIFF_LINES]), len(best)


_TEST_FILE = re.compile(r"(?:^|/)(?:tests?|__tests__|\w*Tests)/|[._-](?:test|spec)\.\w+$|Tests?\.swift$")


def rank_files(files: list[dict], words: set[str]) -> list[dict]:
    """The changed files nearest the failure: app code before tests, then path
    words shared with the case, then the hunk words, then size. Lockfiles and
    project files go last."""
    scored = []
    for f in files:
        name = f.get("filename") or ""
        if not name:
            continue
        path_hits = _words(re.sub(r"[/._-]", " ", name)) & words
        patch_hits = _words(f.get("patch") or "") & words
        noise = bool(re.search(r"(?:lock(?:\.json)?|\.lock|\.pbxproj|\.snap)$", name))
        test = bool(_TEST_FILE.search(name))
        scored.append(((not noise, not test, len(path_hits), len(patch_hits), f.get("changes") or 0),
                       f, path_hits))
    scored.sort(key=lambda t: t[0], reverse=True)
    out = []
    for _, f, hits in scored[:DIFF_FILES]:
        excerpt, n = _hunk(f.get("patch") or "", words)
        out.append({"file": f["filename"], "status": f.get("status"), "additions": f.get("additions"),
                    "deletions": f.get("deletions"), "matches": sorted(hits)[:6],
                    "excerpt": excerpt, "excerpt_note": (f"first {DIFF_LINES} of {n} hunk lines" if n > DIFF_LINES
                                                         else None) if excerpt else
                    "no patch text from GitHub (binary or too large)"})
    return out


async def read_pr_files(prs: list[dict], *, github=None) -> dict[str, dict]:
    """``{url: {"files": [...]} | {"error": why}}``. A failed read is said as
    a failed read, never as a PR without files."""
    from ..github_client import GitHubClient

    client = github if github is not None else GitHubClient()

    async def one(url: str) -> tuple[str, dict]:
        try:
            details = await asyncio.wait_for(
                client.fetch_pr_details(url, include_patch=True, include_comments=False), timeout=40)
        except Exception as exc:  # noqa: BLE001 — reported in the brief, never silent
            return url, {"error": f"could not read the diff ({type(exc).__name__})"}
        if details is None:
            return url, {"error": "could not read the diff (GitHub returned nothing; token or access)"}
        return url, {"files": [{"filename": f.filename, "status": f.status, "additions": f.additions,
                                "deletions": f.deletions, "changes": f.changes, "patch": f.patch}
                               for f in details.files_changed]}

    return dict(await asyncio.gather(*(one(p["url"]) for p in prs)))


# ---------------------------------------------------------------------------
# The brief (pure)
# ---------------------------------------------------------------------------


def _evidence(result: CaseResult, evidence_dir: str | None) -> tuple[list[dict], list[dict]]:
    root = Path(evidence_dir).expanduser().resolve() if evidence_dir else None
    files, backend = [], []
    for e in result.evidence or []:
        if not isinstance(e, dict):
            continue
        text = _clip(clean(e.get("text")))
        if e.get("kind") == "backend_check":
            backend.append({"outcome": e.get("outcome"), "query": e.get("logql") or e.get("query"),
                            "text": text})
            continue
        ref = str(e.get("ref") or "")
        where = None
        if ref.startswith("https://"):
            where = ref
        elif ref:
            p = Path(ref).expanduser()
            try:
                where = str(p.resolve().relative_to(root)) if root else p.name
            except (ValueError, OSError):
                where = p.name
        item = {"kind": e.get("kind"), "file": where, "text": text}
        if e.get("at_s") is not None:
            item["at_s"] = e["at_s"]
        files.append(item)
    return files, backend


def _builds(run, result: CaseResult, prs: list[dict]) -> list[str]:
    lines = []
    if result.observed_build:
        lines.append(f"Runner saw build {clean(result.observed_build)}")
    for b in (run.builds if run else []) or []:
        bits = [short_name(b.get("repo") or "?")]
        if b.get("merge_commit"):
            bits.append(f"fix commit {b['merge_commit'][:7]}")
        if b.get("pr_numbers"):
            bits.append("PR " + ", ".join(f"#{n}" for n in b["pr_numbers"]))
        deployed = b.get("deployed_commit") or b.get("tag")
        bits.append(f"deployed {deployed} on {b.get('env') or 'the test env'}" if deployed
                    else f"deploy {b.get('status') or 'unknown'}: {b.get('detail') or 'not recorded'}")
        lines.append(" · ".join(bits))
    if not lines:
        merged = [p for p in prs if p.get("merge_commit_sha")]
        lines.append("Not recorded on this result; the evidence text may name it."
                     + (" Own PR merge commits: " + ", ".join(
                         f"{short_name(p.get('repository') or '')} {p['merge_commit_sha'][:7]}" for p in merged)
                        if merged else ""))
    return lines


_SHA = re.compile(r"^[0-9a-f]{7,40}$")


def _target(run, prs: list[dict], near: list[dict]) -> dict:
    """The repo a fix lands in and the commit to branch from: the build the
    runner tested (deployed commit) when recorded, else the newest merge commit
    of the ticket's own merged PR. ``base_sha`` None when neither is known."""
    rows = near or prs
    repo = rows[0].get("repository") if rows else None
    mine = [p for p in prs if p.get("repository") == repo]
    base_sha, source = None, "not recorded: branch from the default branch's head"
    for b in (run.builds if run else []) or []:
        sha = str(b.get("deployed_commit") or "").lower()
        if short_name(b.get("repo") or "") == short_name(repo or "") and _SHA.match(sha):
            base_sha, source = sha, f"the build tested on {b.get('env') or 'the test env'} (deployed commit)"
            break
    if base_sha is None:
        merged = sorted((p for p in mine if p.get("merge_commit_sha")), key=lambda p: str(p.get("merged_at") or ""))
        if merged:
            base_sha = str(merged[-1]["merge_commit_sha"]).lower()
            source = f"merge commit of own PR #{merged[-1].get('number')}"
    return {"repo": repo, "base_branch": next((p.get("base_branch") for p in mine if p.get("base_branch")), None),
            "base_sha": base_sha, "base_sha_source": source,
            "own_prs": [p.get("number") for p in mine if p.get("number") is not None]}


def _test_cmd(path: str) -> str | None:
    """One deterministic command that runs one test file, by its kind."""
    name = path.rsplit("/", 1)[-1]
    if re.search(r"\.(?:test|spec)\.[cm]?[jt]sx?$", name):
        return f"npm test -- {path}"
    if re.search(r"^test_\w+\.py$|_test\.py$", name):
        return f"python -m pytest {path} -q"
    if name.endswith("_test.go"):
        return f"go test ./{path.rsplit('/', 1)[0]}/..." if "/" in path else "go test ./..."
    m = re.search(r"^(\w+Tests?)\.cs$", name)
    if m:
        return f"dotnet test --filter FullyQualifiedName~{m.group(1)}"
    m = re.search(r"^(\w+Tests?)\.swift$", name)
    if m:
        return f"swift test --filter {m.group(1)}"
    return None


def repro_cmd(changes: list[dict]) -> tuple[str | None, str]:
    """``(cmd, source)``: the one-line command for the test file nearest the
    failure among the own PRs' changed files (in ``rank_files`` order), or
    None when the PRs changed no test file a command can run."""
    for c in changes:
        for f in c.get("files") or []:
            cmd = _test_cmd(f.get("file") or "")
            if cmd:
                return cmd, f"nearest test file in own PR #{c.get('pr')} ({f['file']})"
    return None, "no runnable test file in the own PRs' nearest files: follow the repro steps"


def build(*, key: str, summary: str | None, plan_id: int, plan_version: int | None, case: dict,
          result: CaseResult, run=None, source: str, body: dict, pr_files: dict[str, dict] | None,
          bug_draft: dict | None, likely_cause: str | None, backend_hint: dict | None,
          same_ticket: bool = False) -> dict:
    """The brief as ``{"json", "markdown", "dm_text", "file_name", "before_send", "pii_hits"}``. Pure."""
    item = case.get("case") if isinstance(case.get("case"), dict) else {}
    regression = case.get("case") if isinstance(case.get("case"), str) else None
    title = clean(item.get("title") or case.get("title") or result.case_title or result.case_id)
    steps = [clean(s) for s in item.get("steps") or [] if isinstance(s, str) and clean(s)]
    if regression and not steps:
        steps = [clean(regression)]
    pre = re.sub(r"\s*\bPrecondition:\s*", " ", clean(item.get("preconditions"))).strip()
    shared = []
    for i, p in enumerate(body.get("shared_preconditions") or []):
        text = clean(p.get("text") if isinstance(p, dict) else p)
        if text:
            shared.append({"id": (p.get("id") if isinstance(p, dict) else None) or f"S{i + 1}", "text": text})
    expected = clean(item.get("expected"))
    evidence, backend = _evidence(result, run.evidence_dir if run else None)
    actual = _clip(" ".join(dict.fromkeys(e["text"] for e in evidence + backend if e.get("text"))), 1400)
    words = _words(" ".join([title, expected, actual, *steps]))
    route_repos = set(((run.routing.get(result.case_id) or {}).get("repos") or []) if run else [])
    prs = own_prs(body)
    near = [p for p in prs if p.get("repository") in route_repos] or prs
    changes = []
    for p in near:
        read = (pr_files or {}).get(p["url"])
        row = {"repo": p.get("repository"), "pr": p.get("number"), "url": p["url"],
               "title": clean(p.get("title")), "state": p.get("state"), "merged_at": p.get("merged_at"),
               "merge_commit": (p.get("merge_commit_sha") or "")[:12] or None,
               "head_commit": (p.get("head_sha") or "")[:12] or None}
        if read is None:
            row["files_note"] = "diff not read for this brief"
        elif read.get("error"):
            row["files_note"] = read["error"]
        else:
            row["files_changed"] = len(read["files"])
            row["files"] = rank_files(read["files"], words)
        changes.append(row)
    env = clean(result.observed_environment) or ", ".join(
        sorted({b["env"] for b in (run.builds if run else []) if b.get("env")})) or (
        (run.ticket_snapshot or {}).get("environment") if run else None) or "not recorded on this result"
    account = clean(item.get("credentials")) or None
    bug = None
    if bug_draft:
        bug = {"state": bug_draft.get("state"), "jira_key": bug_draft.get("jira_key"),
               "title": clean(bug_draft.get("title"))}
    cmd, cmd_source = repro_cmd(changes)
    out: dict[str, Any] = {
        "kind": "swarm_fix_brief", "schema_version": SCHEMA_VERSION, "dry_run": True, "state": STATE,
        "ticket": key, "summary": clean(summary) or None,
        "source": source, "run_id": run.id if run else None, "plan_id": plan_id, "plan_version": plan_version,
        "target": _target(run, prs, near),
        "repro_cmd": cmd, "repro_cmd_source": cmd_source,
        "case": {"id": result.case_id, "title": title, "surface": item.get("surface"),
                 "priority": item.get("priority")},
        "repro": {"shared_preconditions": shared, "preconditions": pre or None, "steps": steps,
                  "test_data": clean(item.get("test_data")) or None},
        "expected": expected or None,
        "actual": actual or None,
        "evidence": evidence,
        "backend_check": {"recorded": backend, "plan_hint": (
            {k: backend_hint.get(k) for k in ("effect", "repo", "logql", "looks_for", "unavailable")
             if backend_hint.get(k)} if backend_hint else None)},
        "build_tested": _builds(run, result, prs),
        "environment": env,
        "account": account,
        "likely_change": changes,
        "likely_cause": clean(likely_cause) or None,
        "bug_ticket": bug,
        "same_ticket": bool(same_ticket),
        "recorded_by": {"source": result.source, "leg": result.leg,
                        "at": result.created_at.isoformat() if result.created_at else None},
        "constraints": constraints(),
        "ask": ask_text(key, result.case_id),
    }
    file_name = f"{key}-{result.case_id.replace(':', '_')}-fix-brief.json"
    dm = dm_text(out, file_name)
    md = markdown(out)
    hits = pii_scan(out, dm + "\n" + md)
    notes = annotation_scan(out, dm)
    secret = sum(1 for h in hits if h["kind"] in SECRET_KINDS)
    out["redaction"] = {"account_labels_only": True, "pii_hits": len(hits) - secret, "secret_hits": secret,
                        "internal_notes": len(notes)}
    before = []
    if not (bug and bug.get("jira_key")) and not same_ticket:
        before.append("no bug ticket filed yet: file it first (one ticket per bug; Kyle's Friday routine "
                      "works from tickets)")
    if not any(c.get("state") == "merged" for c in changes):
        before.append("no merged PR of this ticket to fix against")
    if not steps or not expected:
        before.append("the plan case has no steps or no expected result")
    if hits:
        before.append(f"PII scan: {len(hits)} hit(s) — "
                      + ", ".join(f"{h['kind']} in {h['where']}" for h in hits[:5]))
    if notes:
        before.append(f"internal plan notes remain ({len(notes)})")
    return {"json": out, "markdown": md, "dm_text": dm, "file_name": file_name,
            "before_send": before, "pii_hits": hits}


def dm_text(b: dict, file_name: str) -> str:
    """The top-level message a live send would post (``swarm_autosend.messages_for``
    adds the JSON parts). Never posted in this dry run."""
    repos = ", ".join(target_repos(b)) or "the app"
    lines = [f"*Swarm fix brief: {b['ticket']}*" + (f", {b['summary']}" if b.get("summary") else ""),
             f"• *Failing case:* {b['case']['id']} {b['case']['title']}",
             f"• *Where:* {b['environment']}",
             f"• *Repo:* {repos}. The repro steps, expected vs actual, evidence and the ticket's own PRs are in "
             "the brief below.",
             f"• *Branch from:* {_target_words(b)}",
             f"• *Repro command:* " + (f"`{b['repro_cmd']}`" if b.get("repro_cmd")
                                       else f"none ({b.get('repro_cmd_source') or 'follow the repro steps'})"),
             f"• *Ask:* {b['ask']}"]
    if b.get("same_ticket"):
        lines.insert(4, f"• *Same-ticket regression:* the fix belongs to {b['ticket']} (no separate bug ticket); "
                        f"name {b['ticket']} in the PR title.")
    lines.append(f"The full brief is in the attached {file_name}.")
    return "\n".join(lines)


def _target_words(b: dict) -> str:
    t = b.get("target") or {}
    sha = t.get("base_sha")
    where = short_name(t["repo"]) if t.get("repo") else "the app repo"
    return (f"{where} @ {sha}" + (f" on {t['base_branch']}" if t.get("base_branch") else "")
            + f" ({t.get('base_sha_source')})" if sha else f"{where}: {t.get('base_sha_source') or 'no base recorded'}")


def target_repos(b: dict) -> list[str]:
    """The repos a fix would land in: the short names of the brief's own PRs."""
    return sorted({short_name(c["repo"]) for c in b.get("likely_change") or [] if c.get("repo")})


def markdown(b: dict) -> str:
    L = [f"# Swarm fix brief (DRAFT, not sent): {b['ticket']} · {b['case']['id']}", ""]
    if b.get("summary"):
        L += [f"**Ticket:** {b['ticket']}: {b['summary']}"]
    else:
        L += [f"**Ticket:** {b['ticket']}"]
    L += [f"**Failing case:** {b['case']['title']}",
          f"**From:** {b['source']}, plan {b['plan_id']}"
          + (f" v{b['plan_version']}" if b.get("plan_version") else "")
          + f", recorded by {b['recorded_by']['source']}"
          + (f" ({b['recorded_by']['leg']})" if b['recorded_by'].get('leg') else "")
          + (f" at {b['recorded_by']['at']}" if b['recorded_by'].get('at') else ""),
          f"**Run:** {b['run_id'] if b.get('run_id') is not None else 'none (plan marks)'} · "
          f"**Branch from:** {_target_words(b)}",
          "**Repro command:** " + (f"`{b['repro_cmd']}` ({b.get('repro_cmd_source')})" if b.get("repro_cmd")
                                   else f"none: {b.get('repro_cmd_source')}"), ""]
    r = b["repro"]
    L += ["## Repro", ""]
    for s in r["shared_preconditions"]:
        L.append(f"- Setup {s['id']}: {s['text']}")
    if r.get("preconditions"):
        L.append(f"- Preconditions: {r['preconditions']}")
    if r.get("test_data"):
        L.append(f"- Test data: {r['test_data']}")
    L.append("")
    L += [f"{i}. {s}" for i, s in enumerate(r["steps"], 1)] or ["(no steps in the plan case)"]
    L += ["", "## Expected", "", b.get("expected") or "(none in the plan case)", "",
          "## Actual", "", b.get("actual") or "(no observed text on the result)", "", "## Evidence", ""]
    for e in b["evidence"]:
        at = f" @ {e['at_s']}s" if e.get("at_s") is not None else ""
        L.append(f"- {e['kind']}: `{e['file'] or 'inline'}`{at}: {e['text']}")
    if not b["evidence"]:
        L.append("- none recorded")
    bc = b["backend_check"]
    L += ["", "**Backend check (t2):** " + ("; ".join(
        f"{x.get('outcome')}: {x.get('text')}" + (f" (`{x['query']}`)" if x.get("query") else "")
        for x in bc["recorded"]) if bc["recorded"] else "none recorded on this result")]
    if bc.get("plan_hint"):
        h = bc["plan_hint"]
        L.append(f"- plan hint: {h.get('effect')}"
                 + (f" · `{h['logql']}`" if h.get("logql") else "")
                 + (f" · unavailable: {h['unavailable']}" if h.get("unavailable") else ""))
    L += ["", "## Build and environment", ""]
    L += [f"- {x}" for x in b["build_tested"]]
    L.append(f"- Environment: {b['environment']}")
    if b.get("account"):
        L.append(f"- Account: {b['account']}")
    L += ["", "## Likely change (the ticket's own PRs)", ""]
    if not b["likely_change"]:
        L.append("- No own PR in the plan's sources.")
    for c in b["likely_change"]:
        L.append(f"### {c['repo']}#{c['pr']} ({c['state']}"
                 + (f", merged {c['merged_at']}" if c.get("merged_at") else "") + f"): {c['title']}")
        L.append(f"{c['url']} · merge {c.get('merge_commit') or '-'} · head {c.get('head_commit') or '-'}")
        if c.get("files_note"):
            L.append(f"- Files: {c['files_note']}")
        if c.get("files") is not None:
            L.append(f"- {c['files_changed']} files changed; nearest the failure:")
            for f in c["files"]:
                hits = f" (matches: {', '.join(f['matches'])})" if f["matches"] else ""
                L.append(f"  - `{f['file']}` {f['status']} +{f['additions']}/-{f['deletions']}{hits}")
                if f.get("excerpt"):
                    L += ["", "```diff", f["excerpt"], "```"]
                    if f.get("excerpt_note"):
                        L.append(f"  ({f['excerpt_note']})")
                elif f.get("excerpt_note"):
                    L.append(f"    {f['excerpt_note']}")
        L.append("")
    if b.get("likely_cause"):
        L += [f"**Bug Lens likely cause:** {b['likely_cause']}", ""]
    bug = b.get("bug_ticket")
    L += ["## Bug ticket", "", (f"Same-ticket regression: the fix belongs to {b['ticket']}, no separate bug "
                                "ticket (--same-ticket)." if b.get("same_ticket")
                                else f"{bug['jira_key']} ({bug['state']}): {bug['title']}" if bug and bug.get("jira_key")
                                else f"Draft only ({bug['state']}): {bug['title']}" if bug
                                else "None drafted or filed for this failure."), ""]
    c = b.get("constraints") or {}
    if c:
        L += ["## Constraints", "",
              f"- {c['pr_mode']}; at most {c['max_files']} files / {c['max_loc']} changed lines; "
              f"{c['max_attempts_per_run']} attempt per failing run; local tests required; no merge; no Jira",
              "- Forbidden paths: " + ", ".join(f"`{x}`" for x in c.get("forbidden_paths") or []), ""]
    L += ["## Ask", "", b["ask"], ""]
    return "\n".join(L)


# ---------------------------------------------------------------------------
# Reads and the draft store
# ---------------------------------------------------------------------------


async def _bug_draft(db, run, case_id: str) -> dict | None:
    if run is None:
        return None
    from .uat_bug_drafts import COLLECTION as DRAFTS

    rows = await db[DRAFTS].find({"run_id": run.id, "state": {"$ne": "merged"}}).to_list(None)
    mine = [d for d in rows if d.get("case_id") == case_id
            or any(c.get("id") == case_id for c in d.get("cases") or [])]
    # A filed draft (it has the Jira key) wins over an unfiled one.
    return min(mine, key=lambda d: (not d.get("jira_key"), d["_id"]), default=None)


async def _summary(db, key: str) -> str | None:
    row = await db["jira_tickets"].find_one({"ticket_key": key}, {"title": 1})
    return (row or {}).get("title")


async def briefs(db, key: str, *, run_id: int | None = None, case_id: str | None = None,
                 with_diff: bool = True, github=None, same_ticket: bool = False) -> list[dict]:
    """Every brief for the picked failures, built from the store (and GitHub
    for the diffs when ``with_diff``). Writes nothing."""
    from .uat_runs import _backend_hint

    key = key.strip().upper()
    group = await pick(db, key, run_id=run_id, case_id=case_id)
    found = await plan_repository.get_plan_with_cases(db, plan_id=group["plan_id"])
    if found is None:
        raise BriefRefused("no_plan", f"plan {group['plan_id']} is gone")
    plan = found[0]
    try:
        body = json.loads(plan.body) if plan.body else {}
    except (ValueError, TypeError):
        body = {}
    body = body if isinstance(body, dict) else {}
    cases = {c["id"]: c for c in progress_key_service.cases_by_id(body)}
    prs = own_prs(body)
    pr_files = await read_pr_files(prs, github=github) if with_diff and prs else None
    analysis = await bug_analysis_repository.find_latest_for_ticket(db, ticket_key=key)
    summary = await _summary(db, key)
    run = group["run"]
    out = []
    for result in group["failures"]:
        case = cases.get(result.case_id) or {"id": result.case_id, "title": result.case_title}
        hint = _backend_hint(case, run.routing.get(result.case_id) or {}, run) if run else None
        brief = build(key=key, summary=summary, plan_id=plan.id, plan_version=plan.version, case=case,
                      result=result, run=run, source=group["source"], body=body, pr_files=pr_files,
                      bug_draft=await _bug_draft(db, run, result.case_id),
                      likely_cause=(analysis or {}).get("regression_introduced_by"),
                      backend_hint=hint, same_ticket=same_ticket)
        out.append({**brief, "evidence_dir": run.evidence_dir if run else None})
    return out


def brief_dir(key: str, evidence_dir: str | None) -> Path:
    from .uat_runs import evidence_folder_name

    base = Path(evidence_dir).expanduser() if evidence_dir else (
        Path(settings.uat_evidence_root).expanduser() / evidence_folder_name(key))
    return base / FOLDER


def row_id(b: dict) -> str:
    return f"{b['ticket']}:{b['source']}:{b['case']['id']}"


async def save(db, brief: dict, *, evidence_dir: str | None, out: str | None = None) -> dict:
    """Write the draft: Markdown + JSON files and a ``swarm_fix_briefs`` row
    in ``draft``. A row already past ``draft`` (claimed, sent, or with a
    reply recorded) is left exactly as it was sent: nothing is rewritten and
    the result carries ``locked`` with its state."""
    b = brief["json"]
    doc_id = row_id(b)
    existing = await db[COLLECTION].find_one({"_id": doc_id})
    if existing and existing.get("state") not in (None, STATE):
        return {"id": doc_id, "locked": existing["state"], "markdown_path": existing.get("markdown_path"),
                "json_path": existing.get("json_path")}
    if out:
        md_path = Path(out).expanduser()
        if md_path.suffix.lower() != ".md":
            md_path = md_path / f"{b['ticket']}-{b['case']['id'].replace(':', '_')}-fix-brief.md"
    else:
        md_path = brief_dir(b["ticket"], evidence_dir) / f"{b['case']['id'].replace(':', '_')}.md"
    md_path.parent.mkdir(parents=True, exist_ok=True)
    json_path = md_path.with_suffix(".json")
    md_path.write_text(brief["markdown"])
    json_path.write_text(json.dumps(b, indent=2, default=str))
    from pymongo.errors import DuplicateKeyError

    now = utcnow()
    # Only a draft (or a new row) is written: a send that claimed it in
    # between keeps what it claimed (the upsert then collides on _id).
    try:
        await db[COLLECTION].update_one({"_id": doc_id, "state": {"$in": [None, STATE]}}, {"$set": {
            "ticket_key": b["ticket"], "case_id": b["case"]["id"], "plan_id": b["plan_id"], "source": b["source"],
            "run_id": b.get("run_id"),
            "state": STATE, "dry_run": True, "same_ticket": bool(b.get("same_ticket")), "json": b,
            "dm_text": brief["dm_text"], "file_name": brief["file_name"],
            "before_send": brief["before_send"], "pii_hits": brief["pii_hits"],
            "markdown_path": str(md_path), "json_path": str(json_path), "built_at": now,
        }}, upsert=True)
    except DuplicateKeyError:
        current = await db[COLLECTION].find_one({"_id": doc_id}) or {}
        return {"id": doc_id, "locked": current.get("state"), "markdown_path": current.get("markdown_path"),
                "json_path": current.get("json_path")}
    return {"id": doc_id, "markdown_path": str(md_path), "json_path": str(json_path)}
