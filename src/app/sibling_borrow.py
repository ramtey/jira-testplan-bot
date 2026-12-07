"""Which sibling PRs a spec-only plan borrows, and why.

A ticket with acceptance criteria but no PR of its own is planned from its
ACs, checked against PRs borrowed from the other children of its parent
(SK-2627, whose email was built in SK-2630's PRs). Borrowing used to take
every PR of the first 8 children in creation order and read each one in full
from GitHub. Under SK-2963 that was 104 PRs for SK-3346, SK-3347 and SK-3348,
100 of them used for grounding, ~202s of borrowing per plan.

Relevance is judged per PR, not per sibling. SK-3346's own work (its
``forms_create_file`` tool, its template listing) was merged under SK-3021,
the epic's 100-PR proof of concept, whose ticket text says nothing about
creating files; the Forms siblings that read like SK-3346 have no PRs at all.
So:

1. One Jira search reads every child of the parent; the development panel of
   each is read without GitHub (titles, branches, states, URLs only).
2. A PR qualifies when its title or branch names this ticket's key, names an
   identifier this ticket names (``forms_create_file``), or belongs to a
   sibling linked to or named by this ticket in Jira. Otherwise it needs
   enough shared terms (``MIN_TERM_POINTS``) with this ticket's summary and
   criteria. Terms common to the whole family ("mcp", "agent" under SK-2963)
   are ignored, and rarer terms rank higher.
3. At most ``MAX_BORROWED_PRS`` qualify, best first; only those are read from
   GitHub.

Every PR left out is recorded with its reason, so the plan says what was
considered and why it was dropped instead of going quiet about it.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re

logger = logging.getLogger(__name__)

#: PRs borrowed and read in full from GitHub. Each costs several GitHub calls.
MAX_BORROWED_PRS = 8
#: Shared-term points a PR needs on terms alone: a term in this ticket's
#: summary counts 2, a term only in its description 1. So one summary term
#: plus one criteria term, two summary terms, or three criteria terms.
MIN_TERM_POINTS = 3
#: Development panels read at once (Jira only) and GitHub reads at once.
PANEL_CONCURRENCY = 4
ENRICH_CONCURRENCY = 4

_STOPWORDS = frozenset("""
a about above after again against all also am an and any are as at be because
been before being below between both but by can cannot could did do does doing
down during each either else ever every few for from further get gets had has
have having here how however if in into is it its itself just less like may
might more most must no nor not now of off on once one only or other our out
over own per same shall should so some such than that the their them then there
these they this those through to too under until up upon us use used uses using
very via was we well were what when where whether which while who whom whose why
will with within without would yes yet you your
goal goals acceptance criteria criterion ticket story task spike epic subtask
able ensure make makes made new existing currently still first last next way
ways thing things etc see note notes nothing
""".split())

#: Words in PR titles and branch names that say how, not what.
_PR_NOISE = frozenset("""
feat feature features fix fixes fixed bug bugfix hotfix chore refactor
refactoring test tests testing add adds added update updates updated remove
removes removed merge merged main master develop development release wip pr
draft revert bump cleanup clean docs doc readme ci build initial
""".split())

_KEY_RE = re.compile(r"\b[A-Z][A-Z0-9_]*-\d+\b")
#: Code identifiers a spec may name: snake_case, camelCase, dotted or a path.
#: A capitalised word like "DigiSign" is a product name, not an identifier.
_IDENT_RE = re.compile(
    r"\b(?:[A-Za-z][A-Za-z0-9]*(?:[_./][A-Za-z0-9]+)+|[a-z]+[A-Z][A-Za-z0-9]*)\b"
)


def _words(text: str) -> list[str]:
    """Lowercase words of ``text``, identifiers split (``createFormsFile``,
    ``forms_create_file`` and ``forms-create`` all give their parts)."""
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text or "")
    out = []
    for raw in re.findall(r"[A-Za-z][A-Za-z0-9]*", text.replace("_", " ")):
        w = raw.lower()
        if len(w) > 4 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.append(w)
    return out


def terms(text: str) -> set[str]:
    return {w for w in _words(text) if len(w) >= 3 and w not in _STOPWORDS}


def family_terms(docs: list[set[str]]) -> set[str]:
    """Terms too common across the parent's children to mean anything:
    present in at least 40% of them (and at least 3), so a small family
    keeps the words two of its tickets share."""
    if not docs:
        return set()
    limit = max(3, math.ceil(0.4 * len(docs)))
    counts: dict[str, int] = {}
    for d in docs:
        for t in d:
            counts[t] = counts.get(t, 0) + 1
    return {t for t, n in counts.items() if n >= limit}


def identifiers(text: str) -> set[str]:
    """Code identifiers named in ``text``, lowercased (``forms_create_file``,
    ``src/tools/forms.ts``). Ticket keys are not identifiers."""
    found = {m.group(0).lower().strip("./") for m in _IDENT_RE.finditer(text or "")}
    return {i for i in found if not _KEY_RE.fullmatch(i.upper()) and len(i) >= 6
            and not re.fullmatch(r"[\d._/]+", i)}


def _quote(ts) -> str:
    ts = sorted(ts)
    shown = ", ".join(f"'{t}'" for t in ts[:5])
    return shown + (f" and {len(ts) - 5} more" if len(ts) > 5 else "")


def _names_key(text: str, key: str) -> bool:
    return key.upper() in {k.upper() for k in _KEY_RE.findall((text or "").upper())}


def sibling_evidence(ticket: dict, sib: dict) -> str | None:
    """Why ``sib`` as a whole is this ticket's: a Jira link between them or
    either naming the other's key. ``None`` when there is no such link."""
    key, skey = ticket["key"], sib["key"]
    if key in (sib.get("linked_keys") or []) or skey in (ticket.get("linked_keys") or []):
        return f"{skey} is linked to {key} in Jira"
    if _names_key(f"{ticket.get('summary', '')}\n{ticket.get('description', '')}", skey):
        return f"{key} names {skey}"
    if _names_key(f"{sib.get('summary', '')}\n{sib.get('description', '')}", key):
        return f"{skey} names {key}"
    return None


def _raw_words(text: str) -> set[str]:
    return {w.lower() for w in re.findall(r"[A-Za-z][A-Za-z0-9]*", text or "")}


def summary_area(summary: str) -> set[str]:
    """Words of a summary's area prefix: "Forms MCP: Create a file" gives
    {"forms", "mcp"}; a summary without a short prefix gives nothing."""
    m = re.match(r"\s*\[?([^:\]]{2,40})[:\]]", summary or "")
    return _raw_words(m.group(1)) if m else set()


def pr_scope(title: str) -> set[str]:
    """Words of a conventional-commit scope: "SK-1 feat(prime): x" gives
    {"prime"}."""
    m = re.match(r"\s*(?:[A-Z][A-Z0-9_]*-\d+[:\s]+)?[a-z]+\(([^)]+)\)!?:", title or "")
    return _raw_words(m.group(1)) if m else set()


def _pr_text(pr) -> str:
    return f"{getattr(pr, 'title', '') or ''} {getattr(pr, 'source_branch', '') or ''}"


def select_pull_requests(ticket: dict, siblings: list[dict],
                         prs_by_key: dict[str, list]) -> tuple[list[tuple], list[dict]]:
    """``(selected, dropped)``. ``selected`` is ``(sibling_key, pr, reason)``,
    at most ``MAX_BORROWED_PRS``, best first; ``dropped`` is every other PR as
    ``{key, title, url, reason}``.

    ``ticket`` and ``siblings`` are rows from ``JiraClient.get_sibling_issues``
    (``ticket`` needs only key, summary and description); ``prs_by_key`` holds
    each sibling's unenriched PRs. Closed-unmerged PRs never qualify.
    """
    key = ticket["key"]
    family = [ticket, *siblings]
    common = family_terms([terms(f"{r.get('summary', '')}\n{r.get('description', '')}")
                           for r in family])
    summary_common = family_terms([terms(r.get("summary", "")) for r in family])
    # A summary term counts double unless the whole family uses it too
    # ("chat" in SK-3346's summary, and in nearly every MCP ticket's text).
    t_summary = terms(ticket.get("summary", "")) - summary_common
    t_strong = t_summary - common
    t_terms = t_summary | (terms(ticket.get("description") or "") - common)
    # Product areas the family's summaries are prefixed with ("Forms MCP:",
    # "Prime MCP:"), minus words every area shares. A PR scoped to one of
    # them (``feat(prime)``) that this ticket never mentions is another
    # product's work, however many words it shares.
    areas = [summary_area(r.get("summary", "")) for r in family]
    area_common = family_terms([a for a in areas if a]) if any(areas) else set()
    area_words = set().union(*areas) - area_common
    t_words = _raw_words(f"{ticket.get('summary', '')}\n{ticket.get('description') or ''}")
    t_idents = identifiers(f"{ticket.get('summary', '')}\n{ticket.get('description') or ''}")

    all_prs = [(s, pr) for s in siblings for pr in prs_by_key.get(s["key"], [])]
    pr_terms = {id(pr): terms(_pr_text(pr)) - _PR_NOISE for _, pr in all_prs}
    df: dict[str, int] = {}
    for ts in pr_terms.values():
        for t in ts:
            df[t] = df.get(t, 0) + 1
    n = max(len(all_prs), 1)

    candidates, dropped = [], []
    seen_urls: set[str] = set()
    for sib, pr in all_prs:
        title, url = getattr(pr, "title", "") or "", getattr(pr, "url", None)
        drop = {"key": sib["key"], "title": title, "url": url}
        if url and url in seen_urls:
            continue  # the same PR on two siblings' panels: judged once
        if url:
            seen_urls.add(url)
        if str(getattr(pr, "status", "") or "").upper() in {"DECLINED", "CLOSED"}:
            dropped.append({**drop, "reason": "closed without merging"})
            continue
        text = _pr_text(pr)
        shared = pr_terms[id(pr)] & t_terms
        points = sum(2 if t in t_strong else 1 for t in shared)
        weight = sum((2 if t in t_strong else 1) * math.log(1 + n / df[t]) for t in shared)
        link = sibling_evidence(ticket, sib)
        idents = sorted(i for i in t_idents
                        if re.search(rf"(?<![\w./]){re.escape(i)}(?![\w/])", text.lower()))
        foreign = sorted(pr_scope(title) & area_words) if not (pr_scope(title) & t_words) else []
        if _names_key(text, key):
            tier, why = 0, f"its title or branch names {key}"
        elif foreign and not link:
            dropped.append({**drop, "reason": f"scoped to {', '.join(foreign)}, "
                                              f"which {key} does not mention"})
            continue
        elif idents:
            tier, why = 1, f"its title or branch names {', '.join(idents)}, which {key} names"
        elif link:
            tier, why = 2, link
        elif points >= MIN_TERM_POINTS:
            tier, why = 3, f"its title or branch shares {_quote(shared)} with {key}"
        else:
            reason = (f"shares only {_quote(shared)} with {key}" if shared
                      else f"its title and branch share no term with {key}")
            dropped.append({**drop, "reason": reason})
            continue
        merged = str(getattr(pr, "status", "") or "").upper() == "MERGED"
        candidates.append(((tier, -weight, not merged), sib["key"], pr, why))
    candidates.sort(key=lambda c: c[0])
    selected = [(k, pr, f"PR on {k}: {why}") for _, k, pr, why in candidates[:MAX_BORROWED_PRS]]
    for _, k, pr, why in candidates[MAX_BORROWED_PRS:]:
        dropped.append({"key": k, "title": getattr(pr, "title", "") or "",
                        "url": getattr(pr, "url", None),
                        "reason": f"over the {MAX_BORROWED_PRS}-PR cap ({why})"})
    return selected, dropped


async def borrow(jira, ticket_key: str, summary: str, description: str | None,
                 parent_key: str) -> dict:
    """Choose and read the sibling PRs under ``parent_key`` relevant to
    ``ticket_key``.

    Returns ``selected`` (``(sibling_key, enriched PullRequest, reason)``),
    ``dev_status_unavailable`` (siblings whose panel did not answer), and
    what was considered: ``siblings_considered``, ``prs_considered`` and
    ``prs_dropped``. Raises if the sibling list cannot be read.
    """
    rows = await jira.get_sibling_issues(parent_key)
    own = next((r for r in rows if r["key"] == ticket_key), {})
    ticket = {
        "key": ticket_key,
        "summary": summary or own.get("summary", ""),
        "description": description or own.get("description", ""),
        "linked_keys": own.get("linked_keys") or [],
    }
    siblings = [r for r in rows if r["key"] != ticket_key]

    prs_by_key: dict[str, list] = {}
    unavailable: list[str] = []
    sem = asyncio.Semaphore(PANEL_CONCURRENCY)

    async def panel(sib):
        async with sem:
            prs, missing = await jira.get_issue_pull_requests(sib["id"], sib["key"])
        prs_by_key[sib["key"]] = prs
        if missing:
            unavailable.append(sib["key"])

    await asyncio.gather(*(panel(s) for s in siblings))
    unavailable.sort(key=[s["key"] for s in siblings].index)

    selected, dropped = select_pull_requests(ticket, siblings, prs_by_key)

    gh = asyncio.Semaphore(ENRICH_CONCURRENCY)

    async def enrich(pr):
        async with gh:
            await jira.enrich_pull_request(pr)

    await asyncio.gather(*(enrich(pr) for _, pr, _ in selected))
    # A PR on two siblings' panels is one PR considered.
    considered = len({getattr(pr, "url", None) or id(pr)
                      for prs in prs_by_key.values() for pr in prs})
    logger.info(
        "sibling_borrow: %s under %s: %d siblings, %d PRs considered, %d borrowed, "
        "%d dropped",
        ticket_key, parent_key, len(siblings), considered, len(selected), len(dropped),
    )
    return {
        "selected": selected,
        "dev_status_unavailable": unavailable,
        "siblings_considered": len(siblings),
        "prs_considered": considered,
        "prs_dropped": dropped,
    }


def describe_dropped(dropped: list[dict], *, limit: int = 3) -> str:
    """One sentence on the PRs considered and not borrowed, grouped by why."""
    if not dropped:
        return ""
    groups: dict[str, list[dict]] = {}
    for d in dropped:
        reason = d["reason"]
        if reason.startswith("over the "):
            reason = reason.split(" (")[0]
        elif reason.startswith("shares only") or reason.startswith("its title and branch share no"):
            reason = "too few terms in common with this ticket"
        groups.setdefault(reason, []).append(d)
    parts = []
    for reason, ds in sorted(groups.items(), key=lambda g: -len(g[1])):
        keys = sorted({d["key"] for d in ds})
        on = ", ".join(keys[:limit]) + (f" and {len(keys) - limit} more" if len(keys) > limit else "")
        parts.append(f"{len(ds)} on {on} ({reason})")
    return (f"{len(dropped)} other pull request{'s' if len(dropped) != 1 else ''} "
            f"under the same parent {'were' if len(dropped) != 1 else 'was'} considered "
            f"and not borrowed: {'; '.join(parts)}.")
