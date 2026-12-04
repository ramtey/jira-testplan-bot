"""A label, name, route, testID or enum value is never "setup" (rule AR).

SK-2017 (plan 864 v1) marked happy_path:0, happy_path:1 and edge_cases:0
"BLOCKED BY SETUP (rule AF): The display name of template-1 in the chooser is
unconfirmed (owner: Net Sheet engineering)". The display name was a string
literal in the product's own source — both the mobile and the web client map
``"template-1"`` to ``label: "Template 1"`` — and all three cases ran and
passed with no setup at all. A blocked case tells the tester not to run it, so
the plan's highest-value cases looked unrunnable.

Setup (rule AF) is what has to be provisioned: accounts, fixtures,
credentials, flags, data that is not in code. A fact the repository answers is
not setup. This module holds blocks to that, in two places:

``resolve_code_fact_blocks`` (async; before the save-time re-check)
    For every ``blocked_by_setup`` part and every open ``required_setup`` item
    whose need is a UI string, label, display name, route, testID or enum
    value, it searches the ticket's repos — every client app, not only the one
    the case targets — for the id the need names, reads the hits and takes the
    label beside it. Found: the block is dropped, the label is cited
    ``repo:path:line`` in the preconditions and beside the id in the steps.
    Not found: the block is still dropped, and the label is marked unverified
    where it is used, so the case stays runnable and asserts its outcome. A
    search that could not run says so; it never reads as "not in the code".

``release_code_fact_blocks`` (sync; inside rule AF's ``check_setup``)
    The guard: a code-fact block survives no plan path. One that carries no
    record of a repo search (a path the async step did not cover, a
    regeneration) is released the same way, marked "no repo search ran".

Every change is recorded as a rule AR finding in
``source_provenance["plan_recheck"]`` and as ``case["code_facts"]``.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from .plan_recheck import _cases, _record, _sentences

logger = logging.getLogger(__name__)

SECTIONS = ("happy_path", "edge_cases", "integration_tests", "security_negative_tests")

FOUND_NOTE = "Label from code (rule AR): {term} is shown as \"{value}\" ({cite})."
UNVERIFIED_NOTE = ("Label unverified (rule AR): {need} — {why}. This is not setup: run the case, assert the "
                   "outcome, and record the label you see.")
SETUP_MARKER_RE = re.compile(r"BLOCKED BY SETUP \(rule AF\): .*? — run once it exists\.\s*")

# What a fact in code looks like: what a tester reads or taps, or an id for it.
_CODE_FACT_RE = re.compile(
    r"\b(?:display\s*name|label|labell?ed|name\s+(?:of|for|shown)|(?:card|tab|option|button|menu|screen|template|"
    r"item|column|field|section|step)\s+(?:name|title|text|label|copy)|title\s+of|(?:UI|button|screen|display)\s+copy|"
    r"copy\s+(?:text|string)|wording|button\s+text|"
    r"placeholder|test\s*-?id|testID|data-testid|accessibility\s*(?:id|label|identifier)|route\b|deep\s*link|"
    r"url\s+path|screen\s+name|enum(?:\s+value)?|string\s+(?:shown|for)|heading|caption|tooltip)\b"
    r"|\bwhich\s+(?:template|card|option|button|tab|item|menu\s+item|choice)\b(?:[^.;]{0,40})\b(?:is|maps|corresponds)\b",
    re.I)
# What has to be provisioned. Any of these keeps the block with rule AF:
# a need that mixes a label with an account or a record is still setup.
# ("copy" alone is a document copy as often as UI copy, so it is not a
# code-fact word; SK-2979's "readable copy of the marketing doc" is data.)
_PROVISION_RE = re.compile(
    r"\b(?:accounts?|users?|logins?|setup|provision\w*|grantees?|profiles?|files?|docs?|documents?|chats?|"
    r"conversations?|messages?|parcels?|shared|owned|signed|credentials?|passwords?|tokens?|api\s*keys?|secrets?|"
    r"tenants?|organi[sz]ations?|orgs?|brokerages?|offices?|subscriptions?|subscribers?|seats?|licen[cs]es?|"
    r"permissions?|roles?|feature\s+flags?|flags?|launchdarkly|fixtures?|seed(?:ed)?|records?|listings?|"
    r"transactions?|envelopes?|deals?|propert(?:y|ies)|data(?:set)?|deploy\w*|builds?|devices?|"
    r"sandbox|vpn|access\s+to)\b", re.I)

# A term worth searching for: quoted, backticked, or an id shape (kebab,
# snake, camel with a digit) — never an ordinary word.
_QUOTED_RE = re.compile(r"[\"`“']([^\"`”'\n]{2,60})[\"`”']")
_ID_RE = re.compile(r"(?<![\w/.-])([A-Za-z][A-Za-z0-9]*(?:[-_][A-Za-z0-9]+)+|[a-z]+[A-Z][A-Za-z0-9]*|[A-Za-z]+\d+)"
                    r"(?![\w-])")
_STOP_TERMS = {"sign-in", "sign-up", "log-in", "e-mail", "re-run", "follow-up", "end-to-end", "set-up", "s1", "s2",
               "s3", "s4", "s5", "s6", "e2e", "ios", "android", "api", "ui", "net-sheet"}

_LABEL_KEY = r"(?:label|displayName|display_name|name|title|text|heading)"
_ID_KEY = r"(?:id|key|value|slug|templateId|template_id|type)"
_SKIP_PATH_RE = re.compile(r"(?:^|/)(?:__tests__|__mocks__|__manifests__|tests?|spec|e2e|docs?|fixtures?|scripts?|"
                           r"evals?|stories)(?:/|$)|\.(?:test|spec|stories)\.|\.(?:md|mdx|txt|snap|lock)$|"
                           r"(?:^|/)[^/]*-docs/", re.I)
_CLIENT_MOBILE_RE = re.compile(r"(?:^|/)(?:expo|mobile|native|ios|android|app-mobile|rn)(?:/|$)|\.(?:swift|kt)$", re.I)
_CLIENT_WEB_RE = re.compile(r"(?:^|/)(?:web|frontend|client|ui|www|site|portal|dashboard)(?:/|$)", re.I)
_SERVER_RE = re.compile(r"(?:^|/)(?:server|api|backend|functions|lambda|worker|service)s?(?:/|$)", re.I)

_ASK_RE = re.compile(r"\bnot\s+in\s+the\s+code\b|\bconfirm\s+(?:it|this|that|the\s+\w+)?\s*with\b|\bunconfirmed\b|"
                     r"\bask\s+(?:the\s+)?[\w ]{0,30}(?:team|engineering|dev|owner)\b|\bowner:", re.I)

MAX_TERMS = 3
MAX_REPOS = 4
MAX_READS = 8


def _text(v: Any) -> str:
    return v if isinstance(v, str) else ""


def is_code_fact(need: str) -> bool:
    """True when the need is a fact the code holds (a label, name, route, testID, enum value), not provisioning."""
    need = _text(need)
    return bool(_CODE_FACT_RE.search(need)) and not _PROVISION_RE.search(need)


def search_terms(*texts: str) -> list[str]:
    """Ids and quoted strings a repo search can find, most specific first."""
    out: list[str] = []
    for text in texts:
        for m in _QUOTED_RE.finditer(_text(text)):
            t = m.group(1).strip()
            if t and t.lower() not in _STOP_TERMS and t not in out:
                out.append(t)
        for m in _ID_RE.finditer(_text(text)):
            t = m.group(1)
            if t.lower() not in _STOP_TERMS and t not in out and (re.search(r"\d|[-_]", t) or t != t.lower()):
                out.append(t)
    return out[:MAX_TERMS]


# ---------------------------------------------------------------------------
# Reading a label out of a file
# ---------------------------------------------------------------------------

def find_labels(text: str, term: str) -> list[tuple[int, str]]:
    """``[(line, label)]`` where the file maps ``term`` to a label a user sees.

    Recognises ``"term": "Label"``, ``"term": { label: "Label", … }`` (label up
    to four lines below, inside the same entry) and ``{ id: "term", label:
    "Label" }`` (label within three lines either side of the id).
    """
    lines = (text or "").splitlines()
    q = r"[\"'`]"
    term_q = q + re.escape(term) + q
    direct = re.compile(term_q + r"\s*[:=]\s*" + q + r"([^\"'`\n]{1,80})" + q)
    keyed = re.compile(term_q + r"\s*:\s*\{")
    by_id = re.compile(r"\b" + _ID_KEY + r"\s*[:=]\s*" + term_q)
    label = re.compile(r"\b" + _LABEL_KEY + r"\s*[:=]\s*" + q + r"([^\"'`\n]{1,80})" + q)
    entry_key = re.compile(q + r"[^\"'`\n]{1,60}" + q + r"\s*:\s*\{")
    out: list[tuple[int, str]] = []
    for i, line in enumerate(lines):
        if term not in line:
            continue
        m = direct.search(line)
        if m:
            out.append((i + 1, m.group(1).strip()))
            continue
        if keyed.search(line):
            rest = line[keyed.search(line).end():]
            m = label.search(rest)
            if m:
                out.append((i + 1, m.group(1).strip()))
                continue
            for j in range(i + 1, min(i + 5, len(lines))):
                if entry_key.search(lines[j]) or lines[j].strip().startswith("}"):
                    break
                m = label.search(lines[j])
                if m:
                    out.append((j + 1, m.group(1).strip()))
                    break
            continue
        if by_id.search(line):
            for j in [i] + [k for d in (1, 2, 3) for k in (i + d, i - d)]:
                if 0 <= j < len(lines):
                    m = label.search(lines[j])
                    if m and (j == i or not by_id.search(lines[j])):
                        out.append((j + 1, m.group(1).strip()))
                        break
    return out


def _path_rank(path: str, surface: str) -> int:
    """Lower is better: the case's own client, then any client, then the rest."""
    mobile, web = bool(_CLIENT_MOBILE_RE.search(path)), bool(_CLIENT_WEB_RE.search(path))
    if surface == "mobile" and mobile or surface == "web_ui" and web:
        return 0
    if mobile or web:
        return 1
    if _SERVER_RE.search(path):
        return 3
    return 2


# ---------------------------------------------------------------------------
# Searching the ticket's repos
# ---------------------------------------------------------------------------

def ticket_repos(dev_infos: list, repo_evidence: list | None = None, index=None) -> list[str]:
    repos: list[str] = []
    for dev in dev_infos or []:
        for pr in (dev or {}).get("pull_requests") or []:
            r = pr.get("repository") if isinstance(pr, dict) else None
            if r and r not in repos:
                repos.append(r)
    for e in repo_evidence or []:
        r = e.get("repo") if isinstance(e, dict) else None
        if r and r not in repos:
            repos.append(r)
    for r in (getattr(index, "refs", None) or {}):
        if r not in repos:
            repos.append(r)
    return repos[:MAX_REPOS]


async def search_term(term: str, repos: list[str], github: Any, index=None) -> dict:
    """``{"term", "repos", "hits": [{"repo", "path", "line", "value"}], "files", "error"}``.

    ``error`` is set when any part of the search could not run; then an empty
    ``hits`` means "unknown", never "not in the code".
    """
    result: dict = {"term": term, "repos": list(repos), "hits": [], "files": [], "error": None}
    texts: dict[tuple[str, str], str] = {}
    for (repo, path), src in (getattr(index, "files", None) or {}).items():
        text = getattr(src, "text", None)
        if isinstance(text, str) and term in text:
            texts[(repo, path)] = text
    errors = []
    wanted: list[tuple[str, str]] = []
    if github is None:
        errors.append("no GitHub client")
    else:
        for repo in repos:
            try:
                hits = await github.search_code_hits(f'"{term}"', f"repo:{repo}", max_hits=20)
            except Exception as e:  # noqa: BLE001 — throttled or down is "could not search"
                errors.append(f"code search in {repo} failed ({type(e).__name__})")
                continue
            for h in hits or []:
                key = (h.get("repo") or repo, h.get("path") or "")
                if key[1] and key not in texts and key not in wanted and not _SKIP_PATH_RE.search(key[1]):
                    wanted.append(key)
    wanted.sort(key=lambda k: _path_rank(k[1], ""))
    by_repo: dict[str, list[str]] = {}
    for repo, path in wanted[:MAX_READS]:
        by_repo.setdefault(repo, []).append(path)
    for repo, paths in by_repo.items():
        ref = (getattr(index, "refs", None) or {}).get(repo)
        try:
            got = await github.fetch_files_at_ref(repo, ref, paths) or {}
            missing = [p for p in paths if p not in got]
            if missing and ref:
                got.update(await github.fetch_files_at_ref(repo, None, missing) or {})
        except Exception as e:  # noqa: BLE001
            errors.append(f"reading {len(paths)} file(s) in {repo} failed ({type(e).__name__})")
            continue
        unread = [p for p in paths if p not in got]
        if unread:
            errors.append(f"{len(unread)} matching file(s) in {repo} could not be read")
        for p, t in got.items():
            if isinstance(t, str):
                texts[(repo, p)] = t
    for (repo, path), text in texts.items():
        if _SKIP_PATH_RE.search(path):
            continue
        result["files"].append(f"{repo}:{path}")
        for line, value in find_labels(text, term):
            result["hits"].append({"repo": repo, "path": path, "line": line, "value": value})
    result["error"] = "; ".join(errors) or None
    return result


# ---------------------------------------------------------------------------
# Rewriting a case
# ---------------------------------------------------------------------------

def _split_block(blocked: str) -> list[str]:
    return [p.strip() for p in re.split(r";\s+", blocked or "") if p.strip()]


def _code_fact_needs(case: dict) -> tuple[list[str], list[dict]]:
    """The ``blocked_by_setup`` parts and open ``required_setup`` items that are facts in code."""
    parts = [p for p in _split_block(_text(case.get("blocked_by_setup"))) if is_code_fact(p)]
    items = [s for s in case.get("required_setup") or [] if isinstance(s, dict)
             and s.get("status") != "exists" and is_code_fact(_text(s.get("need")))]
    return parts, items


def _cite(hit: dict) -> str:
    return f"{hit['repo']}:{hit['path']}:{hit['line']}"


def _choose(hits: list[dict], surface: str) -> tuple[dict | None, list[dict]]:
    if not hits:
        return None, []
    ranked = sorted(hits, key=lambda h: (_path_rank(h["path"], surface), h["path"], h["line"]))
    best = ranked[0]
    others = [h for h in ranked[1:] if h["value"] != best["value"] and _path_rank(h["path"], surface) <= 1]
    return best, others


def _annotate_steps(case: dict, term: str, label: str) -> None:
    pat = re.compile(r"(?<![\w-])" + re.escape(term) + r"(?![\w-])")
    steps = case.get("steps") or []
    for i, s in enumerate(steps):
        if isinstance(s, str) and pat.search(s) and label not in s:
            steps[i] = pat.sub(lambda m: f"{m.group(0)} ({label})", s, count=1)


def _strip_setup_marker(pre: str, removed_parts: list[str], remaining: str) -> str:
    """Drop an existing AF marker; re-add it only for what is still blocked."""
    if not SETUP_MARKER_RE.search(pre):
        return pre
    pre = SETUP_MARKER_RE.sub("", pre, count=1).strip()
    if remaining:
        pre = f"BLOCKED BY SETUP (rule AF): {remaining} — run once it exists. {pre}".strip()
    return pre


def apply_resolution(case: dict, section: str, report: dict, parts: list[str], items: list[dict],
                     searches: list[dict], *, why_unverified: str | None = None) -> None:
    """Release the code-fact block on ``case`` using ``searches`` (one per term)."""
    surface = _text(case.get("surface"))
    blocked_parts = _split_block(_text(case.get("blocked_by_setup")))
    remaining = [p for p in blocked_parts if p not in parts]
    if remaining:
        case["blocked_by_setup"] = "; ".join(remaining)
    else:
        case.pop("blocked_by_setup", None)
    item_ids = {id(s) for s in items}
    case["required_setup"] = [s for s in case.get("required_setup") or [] if id(s) not in item_ids]
    if not case["required_setup"]:
        case.pop("required_setup", None)
    needs = [_text(s.get("need")) for s in items] + parts
    need = needs[0] if needs else "the label"
    notes, facts = [], []
    found_any = False
    for s in searches:
        best, others = _choose(s.get("hits") or [], surface)
        fact = {"need": need, "term": s["term"], "repos": s.get("repos") or [],
                "searched_files": (s.get("files") or [])[:8], "search_error": s.get("error")}
        if best:
            found_any = True
            fact.update(value=best["value"], source=_cite(best),
                        also=[{"value": h["value"], "source": _cite(h)} for h in others[:3]])
            note = FOUND_NOTE.format(term=s["term"], value=best["value"], cite=_cite(best))
            if others:
                note = note[:-1] + "; " + "; ".join(f"\"{h['value']}\" in {_cite(h)}" for h in others[:2]) + "."
            notes.append(note)
            _annotate_steps(case, s["term"], f"\"{best['value']}\"")
        else:
            fact["value"] = None
            _annotate_steps(case, s["term"], "label unverified")
        facts.append(fact)
    if not found_any:
        if why_unverified is None:
            terms = ", ".join(f"\"{s['term']}\"" for s in searches)
            errs = [s.get("error") for s in searches if s.get("error")]
            if not searches:
                why_unverified = "it names no id or string a repo search can look for"
            elif errs:
                why_unverified = f"the repo search for {terms} could not finish ({errs[0]})"
            else:
                repos = sorted({r for s in searches for r in s.get("repos") or []})
                why_unverified = (f"no file in {', '.join(repos) or 'the ticket repos'} maps {terms} to a label "
                                  f"(searched every client app)")
        notes.append(UNVERIFIED_NOTE.format(need=need.rstrip("."), why=why_unverified))
        if not searches:
            for t in search_terms(*needs):
                _annotate_steps(case, t, "label unverified")
        if not facts:
            facts.append({"need": need, "term": None, "value": None, "search_error": why_unverified})
    pre = _strip_setup_marker(_text(case.get("preconditions")), parts, "; ".join(remaining))
    case["preconditions"] = " ".join(notes + ([pre] if pre else [])).strip()
    case.setdefault("code_facts", []).extend(facts)
    if found_any:
        cites = "; ".join(f"{f['term']} = \"{f['value']}\" ({f['source']})" for f in facts if f.get("value"))
        _record(report, case, section, "AR", "fixed", f"setup block on a fact in code released: {cites}"[:300])
    else:
        _record(report, case, section, "AR", "fixed",
                f"setup block on a label released, label marked unverified: {why_unverified}"[:300])


def _resolve_shared(test_plan: Any, resolved: dict[str, dict]) -> int:
    """A shared precondition that asks someone for a label the code answers is rewritten in place."""
    n = 0
    for sp in getattr(test_plan, "shared_preconditions", None) or []:
        if not isinstance(sp, dict):
            continue
        text = _text(sp.get("text"))
        terms = [t for t in resolved if re.search(r"(?<![\w-])" + re.escape(t) + r"(?![\w-])", text)]
        if not terms or not _ASK_RE.search(text):
            continue
        hit = resolved[terms[0]]
        note = f"Its label is \"{hit['value']}\" ({_cite(hit)}; rule AR)."
        out: list[str] = []
        for s in _sentences(text):
            s = note if _ASK_RE.search(s) else s
            if s != note or note not in out:  # several ask-sentences collapse into one note
                out.append(s)
        sp["text"] = " ".join(out)
        n += 1
    return n


async def resolve_code_fact_blocks(test_plan: Any, report: dict, *, repos: list[str], github: Any,
                                   index=None) -> dict:
    """Rule AR, before save. Returns ``{"released": [...], "found": n, "unverified": n}``."""
    summary: dict = {"released": [], "found": 0, "unverified": 0, "searches": 0}
    pending = []
    for section, i, case in _cases(test_plan, SECTIONS):
        parts, items = _code_fact_needs(case)
        if parts or items:
            pending.append((section, i, case, parts, items))
    if not pending:
        return summary
    cache: dict[str, dict] = {}
    resolved: dict[str, dict] = {}
    for section, i, case, parts, items in pending:
        texts = [_text(s.get("need")) for s in items] + parts
        terms = search_terms(*texts)
        searches = []
        for t in terms:
            if t not in cache:
                cache[t] = await search_term(t, repos, github, index)
                summary["searches"] += 1
            searches.append(cache[t])
        apply_resolution(case, section, report, parts, items, searches)
        facts = [f for f in case.get("code_facts") or [] if f.get("value")]
        for s in searches:
            best, _ = _choose(s.get("hits") or [], _text(case.get("surface")))
            if best:
                resolved.setdefault(s["term"], best)
        summary["released"].append(f"{section}:{i}")
        summary["found" if facts else "unverified"] += 1
    summary["shared_preconditions_fixed"] = _resolve_shared(test_plan, resolved)
    return summary


def release_code_fact_blocks(case: dict, section: str, report: dict) -> bool:
    """Rule AR guard (sync, inside rule AF): a code-fact block never survives to the saved plan.

    A block with a repo search behind it was already released by
    ``resolve_code_fact_blocks``; one still here had no search, so it is
    released with the label marked unverified.
    """
    parts, items = _code_fact_needs(case)
    if not (parts or items):
        return False
    apply_resolution(case, section, report, parts, items, [],
                     why_unverified="no repo search ran for it before the plan was saved")
    return True
