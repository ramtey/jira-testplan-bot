"""Regression history: "this broke here before" checks from earlier plans.

Each plan used to be written fresh. A ticket that changes ``DatePicker.tsx``
was planned with no idea that an earlier ticket's DatePicker case failed in
UAT, that a bug escaped after an earlier DatePicker change, or that Bug Lens
had already proposed regression tests for that file. This module finds those
before generation and hands the generator a short, bounded block of them.

What it reads (Mongo only, no GitHub, no model call):

* the current ticket's changed files, from the PR diffs already in
  ``development_info`` (the scoped, grounding PRs only);
* earlier test-plan runs on the same repositories, and their stored plan
  bodies that mention one of those files (the body carries the plan's cited
  files and, since this module, ``source_provenance.changed_files``);
* real failures tied to those plans: failed case results, escaped bugs from
  the latest N4 runs, Bug Lens analyses of bugs that touched the same files,
  plans written for Bug tickets and plans of tickets that bounced.

What it never does:

* It never reads the ticket's own plans (``previous_plan`` does that) or a
  batch plan the ticket belongs to.
* It never offers an earlier ticket's cases, ACs or scope: only regression
  checks. The prompt says so, and every item cites where it came from.
* It is not evidence about the current code. A reused line still has to
  pass ``case_disposition.regression_anchor`` (cites a changed file) and rule
  AO (``regression_call_paths``: a caller chain to a changed symbol), which
  run on every regression line after generation, history or not.

Ranking prefers a real failure over a plain earlier check, and a check whose
own text names a file this ticket changed over one that only shares a plan
with it. The block is capped at ``MAX_ITEMS`` items, ``MAX_PER_TICKET`` per
earlier ticket and ``MAX_BLOCK_CHARS`` characters (about 1k tokens).
"""

from __future__ import annotations

import json
import logging
import posixpath
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from src.app.build_targets import cited_paths, path_matches

logger = logging.getLogger(__name__)

MAX_ITEMS = 8
MAX_PER_TICKET = 2
MAX_ITEM_CHARS = 320
MAX_BLOCK_CHARS = 3600
LOOKBACK_DAYS = 365
MAX_CANDIDATE_PLANS = 30
# A changed file at least this many earlier tickets also touched (and at least
# HUB_SHARE of them) is a hub, like APIService.swift: sharing it says little.
HUB_MIN_TICKETS = 5
HUB_SHARE = 0.3
MAX_CHANGED_FILES_RECORDED = 200
ESCAPED_RUNS_READ = 10
BUG_CASES_READ = 3
MAX_TOKENS = 60

#: The marker a reused line ends with. The prompt asks for it and
#: ``count_reused`` reads it back, so the two cannot drift apart.
CITATION_PREFIX = "From history:"
CITATION_RE = re.compile(r"From history:\s*([A-Z][A-Z0-9]+-\d+)\s+(plan|Bug Lens)\s+(\d+)")

# Base score per kind: a failure seen in this product beats a plain earlier
# check. Overlap and recency adjust within a kind, never across a whole tier.
_BASE = {
    # An escape reached users: the costliest miss, so it leads.
    "escaped_bug": 100,
    "failed_case": 95,
    "bug_lens": 60,
    "bug_ticket": 50,
    "bounced_ticket": 50,
    "regression": 20,
}
_KIND_LABEL = {
    "failed_case": "failed in testing",
    "escaped_bug": "bug escaped after sign-off",
    "bug_lens": "Bug Lens regression test",
    "bug_ticket": "check from a bug fix's plan",
    "bounced_ticket": "check from a plan whose ticket bounced",
    "regression": "earlier regression check",
}

_TEST_PLAN_RUN_TYPES = ("test_plan", "test_plan_multi")

# Files that every PR in a repo touches, or that say nothing about a screen:
# matching on them would tie every plan to every other.
_SKIP_BASENAMES = {
    "package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "podfile", "podfile.lock",
    "gemfile.lock", "project.pbxproj", "cargo.lock", "poetry.lock", "uv.lock", "go.sum",
    "changelog.md", "readme.md", ".gitignore", "gradle.properties", "settings.gradle",
    "settings.gradle.kts", "libs.versions.toml",
}
_SKIP_EXTS = (".lock", ".snap", ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".pdf",
              ".md", ".xcscheme", ".pbxproj", ".ttf", ".otf", ".woff", ".woff2")
# Stems too common to identify a screen or a component on their own.
_GENERIC_STEMS = {
    "index", "main", "app", "utils", "util", "helpers", "helper", "types", "type", "constants",
    "const", "styles", "style", "config", "values", "build", "settings", "strings", "localizable",
    "colors", "theme", "routes", "router", "test", "tests", "spec", "mod", "init", "__init__", "lib",
    "common", "api", "models", "model", "schema", "service", "services", "hooks", "components",
    "layout", "page", "screen", "view", "views", "store", "state", "context", "provider", "client",
    "server", "handler", "handlers", "controller", "default", "base", "core", "shared", "en",
    "messages", "translations", "dockerfile", "makefile", "jest", "vite", "webpack", "tsconfig",
    "eslint", "babel", "bitrise", "values", "chart", "deployment", "workflow",
}
_MIN_STEM = 5

_PRIORITY_RE = re.compile(r"^\s*(?:🔴|🟡|🟢|⚠️)\s*")
_MARKER_RE = re.compile(
    r"^\s*(?:Unverified\b[^:]{0,100}|Not at risk from this change \(rule AO\)|Untraced \(rule AO\)|"
    r"Precondition:\s*Build check passed[^.]{0,80})[:.]\s*", re.I)
_RISK_CLAUSE_RE = re.compile(r"\s+(?:—|-)\s+at risk via\b.*?(?=\b(?:Steps|Runs as)\s*:|$)", re.I | re.S)
# Markers critics put inside a case ("Expected: Unverified — no line shown … (rule R): …").
_INLINE_MARKER_RE = re.compile(r"(?:⚠️\s*)?Unverified\s+—[^:]{0,120}:\s*")
_LINE_SUFFIX_RE = re.compile(r"(?::\d+(?:-\d+)?(?:,\d+(?:-\d+)?)*)+$")
_OLD_CITATION_RE = re.compile(r"\s*From history:[^.]*\.?\s*$")


@dataclass
class ChangedFile:
    repo: str
    path: str

    @property
    def basename(self) -> str:
        return posixpath.basename(self.path)

    @property
    def stem(self) -> str:
        return file_stem(self.path)


@dataclass
class HistoryItem:
    kind: str
    ticket_key: str
    text: str
    plan_id: int | None = None
    analysis_id: int | None = None
    detail: str = ""
    overlap: list[str] = field(default_factory=list)
    #: 2: the item's own text names a changed file; 1: only a hub file; 0: none.
    item_hit: int = 0
    #: 3 same file, 2 same stem, 1 shared only through hub files.
    plan_overlap: int = 0
    age_days: float = 0.0
    score: float = 0.0

    def citation(self) -> str:
        if self.plan_id is not None:
            return f"{self.ticket_key} plan {self.plan_id}"
        return f"{self.ticket_key} Bug Lens {self.analysis_id}"


# --- files ------------------------------------------------------------------------

def file_stem(path: str) -> str:
    """``DatePicker`` for ``src/forms/DatePicker.test.tsx``; lower-cased."""
    base = posixpath.basename(path or "").lower()
    for suffix in (".test", ".spec", ".stories", ".styles", ".module", ".d"):
        head, dot, ext = base.rpartition(".")
        if dot and head.endswith(suffix):
            base = head[: -len(suffix)] + "." + ext
    stem = base.split(".", 1)[0]
    for suffix in ("tests", "test", "spec"):
        if stem.endswith(suffix) and len(stem) > len(suffix) + _MIN_STEM:
            stem = stem[: -len(suffix)]
    return stem


def _skipped(path: str) -> bool:
    base = posixpath.basename(path).lower()
    return base in _SKIP_BASENAMES or base.endswith(_SKIP_EXTS)


def _distinctive(stem: str) -> bool:
    return len(stem) >= _MIN_STEM and stem not in _GENERIC_STEMS


def changed_files(development_info: dict | None) -> list[ChangedFile]:
    """The grounding PRs' changed files, minus lockfiles, assets and docs."""
    out: list[ChangedFile] = []
    seen: set[tuple[str, str]] = set()
    for pr in (development_info or {}).get("pull_requests") or []:
        if not isinstance(pr, dict):
            continue
        repo = str(pr.get("repository") or "")
        for f in pr.get("files_changed") or []:
            path = f.get("filename") if isinstance(f, dict) else None
            if not isinstance(path, str) or not path or _skipped(path):
                continue
            if (repo, path) in seen:
                continue
            seen.add((repo, path))
            out.append(ChangedFile(repo=repo, path=path))
    return out


def record_changed_files(provenance: dict, development_info: dict | None) -> None:
    """Store the changed files on the plan so later retrievals match exactly.

    Plans stored before this carry only the files their cases cite.
    """
    files = changed_files(development_info)
    if files:
        provenance["changed_files"] = [
            {"repo": f.repo, "path": f.path} for f in files[:MAX_CHANGED_FILES_RECORDED]
        ]


def _match_tokens(files: list[ChangedFile]) -> list[str]:
    """Regex alternatives that pre-filter stored plan bodies server-side."""
    tokens: set[str] = set()
    for f in files:
        if _distinctive(f.stem):
            tokens.add(re.escape(f.stem))
        elif "/" in f.path:
            # A generic name is only distinctive with its directory.
            tokens.add(re.escape(f.path.rsplit("/", 2)[-2] + "/" + f.basename))
    return sorted(tokens)[:MAX_TOKENS]


def overlap(paths: Iterable[str], files: list[ChangedFile]) -> tuple[int, list[str]]:
    """How strongly a set of cited paths overlaps the changed files.

    3: the same file (path, path suffix, or a distinctive basename); 2: the
    same distinctive file stem (``DatePicker.tsx`` and ``DatePicker.test.tsx``).
    A shared directory is not enough: every screen in ``src/components`` shares
    one. Returns the strength and the changed paths it matched on.
    """
    best, hits = 0, []
    paths = [_LINE_SUFFIX_RE.sub("", p) for p in paths if p]
    paths = [p for p in paths if p and not _skipped(p)]
    for f in files:
        strength = 0
        for p in paths:
            if "/" in p and path_matches(p, f.path):
                strength = 3
                break
            if posixpath.basename(p) == f.basename and _distinctive(f.stem):
                strength = max(strength, 3)
            elif file_stem(p) == f.stem and _distinctive(f.stem):
                strength = max(strength, 2)
        if strength:
            hits.append(f.path)
            best = max(best, strength)
    return best, hits


def mentions(text: str, files: list[ChangedFile]) -> list[str]:
    """Changed files a line of text names, by path or by distinctive stem."""
    strength, hits = overlap(cited_paths(text), files)
    if strength >= 2:
        return hits
    low = (text or "").lower()
    return [f.path for f in files if _compound(f) and _distinctive(f.stem)
            and re.search(rf"(?<![a-z0-9]){re.escape(f.stem)}(?![a-z0-9])", low)]


def _compound(f: ChangedFile) -> bool:
    """``ClosingCostsDialog`` or ``unlink-file-dialog``: a name, not a word.

    A one-word stem such as ``dialog`` also matches "the print dialog".
    """
    raw = posixpath.basename(f.path).split(".", 1)[0]
    return bool(re.search(r"[a-z][A-Z]|[-_]", raw))


# --- text -------------------------------------------------------------------------

def clean_line(text: str) -> str:
    """An earlier line without its priority, markers, old anchor and old citation.

    The old "at risk via … Chain: …" clause is about the old diff and cannot be
    reused; the generator writes a new one from this ticket's code.
    """
    t = str(text or "")
    t = _OLD_CITATION_RE.sub("", t)
    for _ in range(4):
        before = t
        t = _PRIORITY_RE.sub("", t)
        t = _MARKER_RE.sub("", t)
        if t == before:
            break
    t = _INLINE_MARKER_RE.sub("", t)
    t = _RISK_CLAUSE_RE.sub(". ", t, count=1)
    t = re.sub(r"\s+", " ", t).strip()
    t = re.sub(r"\.\s*\.", ".", t)
    if len(t) > MAX_ITEM_CHARS:
        t = t[: MAX_ITEM_CHARS - 1].rstrip() + "…"
    return t


def _plan_paths(body: dict) -> list[str]:
    """Every file a stored plan cites, plus the changed files it recorded."""
    texts: list[str] = []
    for section in ("happy_path", "edge_cases", "integration_tests", "security_negative_tests"):
        for case in body.get(section) or []:
            if isinstance(case, dict):
                texts.append(json.dumps(case, ensure_ascii=False))
    for line in body.get("regression_checklist") or []:
        texts.append(str(line))
    paths = cited_paths("\n".join(texts))
    prov = body.get("source_provenance") or {}
    for f in prov.get("changed_files") or []:
        if isinstance(f, dict) and f.get("path"):
            paths.append(f["path"])
    return paths


# --- ranking ----------------------------------------------------------------------

def hubs(hits_by_ticket: dict[str, list[str]]) -> set[str]:
    """Changed files so many earlier tickets touched that sharing one says little."""
    counts: dict[str, int] = {}
    for hits in hits_by_ticket.values():
        for h in set(hits):
            counts[h] = counts.get(h, 0) + 1
    floor = max(HUB_MIN_TICKETS, HUB_SHARE * len(hits_by_ticket))
    return {h for h, c in counts.items() if c >= floor}


def hit_strength(hits: Iterable[str], hub_files: set[str]) -> int:
    hits = set(hits)
    if not hits:
        return 0
    return 1 if hits <= hub_files else 2


def score(item: HistoryItem) -> float:
    s = _BASE.get(item.kind, 0) + 10 * item.plan_overlap + {2: 15, 1: 5}.get(int(item.item_hit), 0)
    return s - min(item.age_days / 30.0, 10.0)


def rank(items: list[HistoryItem], *, max_items: int = MAX_ITEMS,
         max_per_ticket: int = MAX_PER_TICKET, max_chars: int = MAX_BLOCK_CHARS) -> list[HistoryItem]:
    """Best first, capped per earlier ticket, in count and in characters.

    A plain earlier check (``regression``) is only offered when its own text
    names a file this ticket changed, and not only a hub file: a big plan's
    unrelated lines must not ride in on one shared file.
    """
    for it in items:
        it.score = score(it)
    pool = [it for it in items if it.text and (it.kind != "regression" or int(it.item_hit) >= 2)]
    pool.sort(key=lambda it: (-it.score, it.ticket_key, it.text))
    out: list[HistoryItem] = []
    per_ticket: dict[str, int] = {}
    seen: set[str] = set()
    used = 0
    for it in pool:
        norm = re.sub(r"\W+", " ", it.text.lower()).strip()[:120]
        if norm in seen or per_ticket.get(it.ticket_key, 0) >= max_per_ticket:
            continue
        cost = len(it.text) + 80
        if used + cost > max_chars:
            continue
        seen.add(norm)
        per_ticket[it.ticket_key] = per_ticket.get(it.ticket_key, 0) + 1
        used += cost
        out.append(it)
        if len(out) >= max_items:
            break
    return out


# --- prompt -----------------------------------------------------------------------

def render(items: list[HistoryItem]) -> str:
    """The generator's REGRESSION HISTORY block, or "" when there is nothing."""
    if not items:
        return ""
    bar = "━" * 69
    lines = [
        bar,
        "REGRESSION HISTORY (EARLIER TICKETS THAT CHANGED THE SAME FILES)",
        bar,
        "",
        "Earlier tickets changed files this ticket also changes, and something broke there "
        "or was checked there. Each item names the earlier ticket and plan it came from.",
        "",
    ]
    for i, it in enumerate(items, 1):
        files = ", ".join(posixpath.basename(p) for p in it.overlap[:3]) or "the same area"
        detail = f"; {it.detail}" if it.detail else ""
        lines.append(f"H{i}. [{_KIND_LABEL.get(it.kind, it.kind)}{detail}] {it.citation()} "
                     f"(shares {files}): {it.text}")
    lines += [
        "",
        "**How to use these (hints, not evidence):**",
        "- Reuse a check only in regression_checklist, and only when this ticket's diff still "
        "reaches that area. Skip the rest; reusing none is fine.",
        "- Write a reused line fresh in the usual regression format, with this ticket's own "
        "\"at risk via <changed file>:<line> (<symbol>). Chain: …\" traced in the current code. "
        "The earlier plan is not a citation: it describes older code.",
        f"- End every reused line with \"{CITATION_PREFIX} <KEY> plan <id>.\" "
        f"(or \"{CITATION_PREFIX} <KEY> Bug Lens <id>.\"), copied from the item.",
        "- Never take an earlier ticket's features, acceptance criteria or cases into "
        "happy_path, edge_cases or integration_tests. Those tickets are not in scope.",
        "",
    ]
    return "\n".join(lines)


def count_reused(regression_lines: Iterable[Any]) -> list[dict]:
    """The regression lines that cite history, as ``{ticket_key, source, id}``."""
    out = []
    for line in regression_lines or []:
        m = CITATION_RE.search(str(line))
        if m:
            out.append({"ticket_key": m.group(1), "source": m.group(2), "id": int(m.group(3))})
    return out


# --- retrieval --------------------------------------------------------------------

def _age_days(created: Any, now: datetime) -> float:
    if not isinstance(created, datetime):
        return 0.0
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return max((now - created).total_seconds() / 86400.0, 0.0)


def _as_of(value: str | datetime | None) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def retrieve(db, *, ticket_key: str, development_info: dict | None,
                   exclude_ticket_keys: Iterable[str] = (), exclude_bug_lens_keys: Iterable[str] = (),
                   as_of: str | datetime | None = None,
                   now: datetime | None = None) -> dict:
    """Find ranked history items for ``ticket_key``'s changed files.

    Returns ``{"items": [HistoryItem], "block": str, "summary": dict}``. The
    summary goes on the plan's provenance. ``as_of`` hides everything recorded
    after that moment (the bounce replay sets it, or the history would show a
    rewound plan the failure it is scored on).
    """
    started = time.monotonic()
    cutoff = _as_of(as_of)
    now = cutoff or now or datetime.now(timezone.utc)
    key = ticket_key.upper()
    excluded = {k.upper() for k in exclude_ticket_keys if k} | {key}
    files = changed_files(development_info)
    repos = sorted({f.repo for f in files if f.repo})
    tokens = _match_tokens(files)
    summary: dict[str, Any] = {"changed_files": len(files), "candidate_plans": 0, "offered": []}
    if not files or not repos or not tokens:
        summary["ms"] = int((time.monotonic() - started) * 1000)
        summary["skipped"] = "no distinctive changed files" if files else "no changed files"
        return {"items": [], "block": "", "summary": summary}

    created_filter: dict[str, Any] = {"$gte": now - timedelta(days=LOOKBACK_DAYS)}
    if cutoff is not None:
        created_filter["$lt"] = cutoff
    runs = await db["runs"].find(
        {"status": "ok", "run_type": {"$in": list(_TEST_PLAN_RUN_TYPES)},
         "source_provenance.pull_requests.repository": {"$in": repos},
         "created_at": created_filter},
        {"ticket_keys": 1, "created_at": 1},
    ).to_list(length=None)
    run_keys = {r["_id"]: [str(k).upper() for k in r.get("ticket_keys") or []] for r in runs}
    run_ids = [rid for rid, keys in run_keys.items() if keys and not (set(keys) & excluded)]
    plans = []
    if run_ids:
        plans = await db["generated_plans"].find(
            {"run_id": {"$in": run_ids}, "body": {"$regex": "|".join(tokens), "$options": "i"},
             "created_at": created_filter},
            {"body": 1, "run_id": 1, "created_at": 1},
        ).sort("created_at", -1).to_list(length=MAX_CANDIDATE_PLANS)

    # Per earlier ticket: its newest overlapping plan supplies its lines; every
    # overlapping plan's failures count.
    by_ticket: dict[str, dict] = {}
    plan_ticket: dict[int, str] = {}
    for p in plans:
        keys = run_keys.get(p["run_id"]) or []
        if len(keys) != 1:
            continue  # a batch plan's lines belong to several tickets at once
        try:
            body = json.loads(p.get("body") or "{}")
        except (ValueError, TypeError):
            continue
        strength, hits = overlap(_plan_paths(body), files)
        if strength < 2:
            continue
        t = keys[0]
        plan_ticket[p["_id"]] = t
        entry = by_ticket.setdefault(t, {"plan_id": p["_id"], "body": body, "created_at": p.get("created_at"),
                                          "strength": strength, "hits": hits, "plan_ids": []})
        entry["plan_ids"].append(p["_id"])
        entry["strength"] = max(entry["strength"], strength)
        entry["hits"] = sorted(set(entry["hits"]) | set(hits))
    summary["candidate_plans"] = len(plan_ticket)
    hub_files = hubs({t: e["hits"] for t, e in by_ticket.items()})
    if hub_files:
        summary["hub_files"] = sorted(posixpath.basename(h) for h in hub_files)
    for entry in by_ticket.values():
        if hit_strength(entry["hits"], hub_files) == 1:
            entry["strength"] = 1

    def _hit(text: str) -> tuple[int, list[str]]:
        found = mentions(text, files)
        return hit_strength(found, hub_files), found

    items: list[HistoryItem] = []
    if by_ticket:
        tickets = sorted(by_ticket)
        issue_types = {
            d["ticket_key"].upper(): (d.get("issue_type") or "")
            for d in await db["jira_tickets"].find(
                {"ticket_key": {"$in": tickets}}, {"ticket_key": 1, "issue_type": 1}).to_list(length=None)
            if d.get("ticket_key")
        }
        results_filter: dict[str, Any] = {"plan_id": {"$in": list(plan_ticket)}, "status": {"$in": ["failed", "cleared"]}}
        if cutoff is not None:
            results_filter["created_at"] = {"$lt": cutoff}
        results = await db["case_results"].find(
            results_filter, {"plan_id": 1, "case_id": 1, "status": 1, "case_title": 1, "created_at": 1},
        ).sort("created_at", 1).to_list(length=None)
        last: dict[tuple, dict] = {}
        for r in results:
            last[(r.get("plan_id"), r.get("case_id"))] = r
        for (plan_id, _case), r in last.items():
            if r.get("status") != "failed":
                continue  # a cleared mark was a mistake, not a failure
            t = plan_ticket.get(plan_id)
            if t is None:
                continue
            entry = by_ticket[t]
            text = clean_line(r.get("case_title") or "")
            strength, found = _hit(text)
            items.append(HistoryItem(
                kind="failed_case", ticket_key=t, plan_id=plan_id, text=text,
                detail=f"case {r.get('case_id')}" + (
                    f" failed {r['created_at']:%Y-%m-%d}" if isinstance(r.get("created_at"), datetime) else ""),
                overlap=found or entry["hits"], item_hit=strength,
                plan_overlap=entry["strength"], age_days=_age_days(r.get("created_at"), now),
            ))

        items += await _escaped(db, by_ticket, _hit, now, cutoff, excluded)

        for t, entry in by_ticket.items():
            body = entry["body"]
            prov = body.get("source_provenance") or {}
            is_bug = issue_types.get(t, "").lower() == "bug"
            bounced = bool(prov.get("bounce_count"))
            kind = "bug_ticket" if is_bug else "bounced_ticket" if bounced else "regression"
            lines: list[tuple[str, str]] = [(str(line), str(line)) for line in body.get("regression_checklist") or []]
            if is_bug:
                # A bug fix's own happy path is the check that the bug is gone:
                # exactly what a later change to the same code should re-run.
                for case in (body.get("happy_path") or [])[:BUG_CASES_READ]:
                    if isinstance(case, dict) and case.get("title"):
                        expected = str(case.get("expected") or "")
                        lines.append((f"{case['title']}. Expected: {expected}" if expected else str(case["title"]),
                                      json.dumps(case, ensure_ascii=False)))
            for line, evidence in lines:
                text = clean_line(line)
                strength, found = _hit(evidence)
                items.append(HistoryItem(
                    kind=kind, ticket_key=t, plan_id=entry["plan_id"], text=text,
                    detail=f"{prov.get('bounce_count')} bounce(s)" if kind == "bounced_ticket" else "",
                    overlap=found or entry["hits"], item_hit=strength, plan_overlap=entry["strength"],
                    age_days=_age_days(entry["created_at"], now),
                ))

    # Bug Lens tests already shown as same-parent seeds are not shown twice.
    lens_excluded = excluded | {k.upper() for k in exclude_bug_lens_keys if k}
    items += await _bug_lens(db, files, hub_files if by_ticket else set(), lens_excluded, now, created_filter)
    chosen = rank(items)
    summary["offered"] = [
        {"kind": it.kind, "ticket_key": it.ticket_key, "plan_id": it.plan_id,
         "analysis_id": it.analysis_id, "overlap": [posixpath.basename(p) for p in it.overlap[:3]],
         "score": round(it.score, 1)}
        for it in chosen
    ]
    summary["candidates"] = len(items)
    summary["ms"] = int((time.monotonic() - started) * 1000)
    return {"items": chosen, "block": render(chosen), "summary": summary}


async def _escaped(db, by_ticket: dict, hit, now: datetime,
                   cutoff: datetime | None, excluded: set[str]) -> list[HistoryItem]:
    """Escaped bugs (high or medium) on the overlapping earlier tickets."""
    run_filter: dict[str, Any] = {}
    if cutoff is not None:
        run_filter["created_at"] = {"$lt": cutoff}
    # The latest run per project only: each run applies the rules as they stood
    # (an older run still links bugs to the QA handoff tickets later excluded).
    latest: dict[str, Any] = {}
    for r in await db["escaped_bug_runs"].find(run_filter, {"_id": 1, "project": 1}) \
            .sort("created_at", -1).to_list(length=ESCAPED_RUNS_READ):
        latest.setdefault(str(r.get("project") or ""), r["_id"])
    run_ids = list(latest.values())
    if not run_ids:
        return []
    links = await db["escaped_bug_links"].find(
        {"run_id": {"$in": run_ids}, "ticket_key": {"$in": sorted(by_ticket)},
         "confidence": {"$in": ["high", "medium"]}},
        {"bug_key": 1, "bug_summary": 1, "ticket_key": 1, "confidence": 1, "bug_created": 1, "found_in": 1},
    ).to_list(length=None)
    out, seen = [], set()
    for link in links:
        bug = link.get("bug_key")
        t = str(link.get("ticket_key") or "").upper()
        if not bug or bug in seen or t not in by_ticket or str(bug).upper() in excluded:
            # The ticket being planned can be the escaped bug itself.
            continue
        created = _as_of(link.get("bug_created"))
        if cutoff is not None and created is not None and created >= cutoff:
            continue
        seen.add(bug)
        entry = by_ticket[t]
        text = clean_line(f"{bug}: {link.get('bug_summary') or ''}")
        strength, found = hit(text)
        out.append(HistoryItem(
            kind="escaped_bug", ticket_key=t, plan_id=entry["plan_id"], text=text,
            detail=f"{bug}, {link.get('confidence')} confidence" + (
                f", found in {link['found_in']}" if link.get("found_in") else ""),
            overlap=found or entry["hits"], item_hit=strength, plan_overlap=entry["strength"],
            age_days=_age_days(created, now),
        ))
    return out


async def _bug_lens(db, files: list[ChangedFile], hub_files: set[str], excluded: set[str], now: datetime,
                    created_filter: dict) -> list[HistoryItem]:
    """Regression tests Bug Lens proposed for bugs in the same files."""
    tokens = _match_tokens(files)
    regex = {"$regex": "|".join(tokens), "$options": "i"}
    analyses = await db["bug_analyses"].find(
        {"created_at": created_filter,
         "$or": [{"scope_of_impact": regex}, {"fix_explanation": regex}, {"affected_flow": regex}]},
        {"run_id": 1, "regression_tests": 1, "scope_of_impact": 1, "fix_explanation": 1,
         "affected_flow": 1, "bug_summary": 1, "created_at": 1},
    ).sort("created_at", -1).to_list(length=20)
    if not analyses:
        return []
    runs = {r["_id"]: r for r in await db["runs"].find(
        {"_id": {"$in": [a.get("run_id") for a in analyses]}}, {"ticket_keys": 1}).to_list(length=None)}
    out = []
    for a in analyses:
        keys = [str(k).upper() for k in (runs.get(a.get("run_id")) or {}).get("ticket_keys") or []]
        if len(keys) != 1 or keys[0] in excluded:
            continue
        text_blob = " ".join(
            json.dumps(a.get(k) or "", ensure_ascii=False) for k in ("scope_of_impact", "fix_explanation", "affected_flow"))
        strength, hits = overlap(cited_paths(text_blob), files)
        if strength < 2:
            continue
        if hit_strength(hits, hub_files) == 1:
            strength = 1
        summary = clean_line(a.get("bug_summary") or "")
        if len(summary) > 90:
            summary = summary[:89].rsplit(" ", 1)[0] + "…"
        for test in (a.get("regression_tests") or [])[:6]:
            text = clean_line(test)
            if text.lower().startswith("unit test"):
                continue  # a check for the developer, not a tester's regression line
            found = mentions(text, files)
            out.append(HistoryItem(
                kind="bug_lens", ticket_key=keys[0], analysis_id=a["_id"], text=text,
                detail=summary,
                overlap=found or hits, item_hit=hit_strength(found, hub_files), plan_overlap=strength,
                age_days=_age_days(a.get("created_at"), now),
            ))
    return out


