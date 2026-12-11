"""Escaped bugs per ticket (goal N4): the pure part.

An *escaped bug* is a bug filed after a ticket left QA (moved from testing to
UAT, release or done) that traces back to that ticket's change. This module
holds every rule that decides that, with no I/O, so each rule is testable on
its own:

* ``signoffs``: when a ticket left QA, read from its status changelog;
* ``link_signals`` / ``confidence``: why a bug is tied to a ticket, and how
  sure that is (high / medium / low);
* ``found_in``: where the bug was found (UAT, staging, prod), and why we think so;
* ``rank_cases`` / ``text_decision``: whether the ticket's test plan had a case
  that should have caught it, by plain text overlap first;
* ``summarize``: the headline numbers.

The I/O (Jira, Mongo, GitHub, the small model) lives in
``services/escaped_bugs.py``; the Markdown in ``services/escaped_bugs_report.py``.

A read that failed is never a "no": every reader records what it could not
read, and the report lists it (memory: transient failure stated as fact).
"""

from __future__ import annotations

import math
import re
from collections import Counter
from datetime import datetime
from statistics import median
from typing import Any, Iterable

HIGH, MEDIUM, LOW = "high", "medium", "low"
_RANK = {HIGH: 3, MEDIUM: 2, LOW: 1}

# What the plan says about one escaped bug.
CASE_PASSED = "case_passed"      # a matching case was marked passed: the bug got past it
CASE_FAILED = "case_failed"      # a matching case was marked failed, and the ticket still moved on
CASE_NOT_RUN = "case_not_run"    # a matching case existed but was marked not run, or left unmarked while others were marked
CASE_UNMARKED = "case_unmarked"  # a matching case existed; nothing in that plan was marked in the bot
GAP = "gap"                      # the plan had no case for it
NO_PLAN = "no_plan"              # the bot has no stored plan for the ticket
UNDECIDED = "undecided"          # text could not tell and the model was not asked or failed
HAD_CASE = (CASE_PASSED, CASE_FAILED, CASE_NOT_RUN, CASE_UNMARKED)

OUTCOME_WORDS = {
    CASE_PASSED: "plan had a case, marked passed (missed)",
    CASE_FAILED: "plan had a case, marked failed",
    CASE_NOT_RUN: "plan had a case, not run or skipped",
    CASE_UNMARKED: "plan had a case, no marks recorded in the bot",
    GAP: "gap: no case for it",
    NO_PLAN: "no stored plan",
    UNDECIDED: "undecided",
}

# ---------------------------------------------------------------------------
# Dates and the changelog
# ---------------------------------------------------------------------------


def parse_ts(value: Any) -> datetime | None:
    """A Jira timestamp (``2026-10-02T09:15:00.000-0700``) or ISO string, aware."""
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    text = str(value).strip()
    text = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", text)
    text = text.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _norm(name: Any) -> str:
    return str(name or "").strip().lower()


def status_changes(histories: Iterable[dict]) -> list[dict]:
    """Every status move, oldest first: ``{"at", "from", "to", "by"}``."""
    out = []
    for h in histories or []:
        at = parse_ts(h.get("created"))
        if at is None:
            continue
        for item in h.get("items") or []:
            if item.get("field") == "status":
                out.append({"at": at, "from": item.get("fromString") or "",
                            "to": item.get("toString") or "",
                            "by": (h.get("author") or {}).get("displayName")})
    out.sort(key=lambda c: c["at"])
    return out


def signoffs(histories: Iterable[dict], from_statuses: Iterable[str],
             to_statuses: Iterable[str]) -> list[dict]:
    """Each time the ticket left QA: a move from a testing status to a
    post-QA one (Ready for UAT, Ready for Release, Done, …), oldest first.

    A move to Done straight from In Progress is not a sign-off: QA never
    had it, so nothing it shipped with escaped QA.
    """
    src = {_norm(s) for s in from_statuses}
    dst = {_norm(s) for s in to_statuses}
    return [c for c in status_changes(histories)
            if _norm(c["from"]) in src and _norm(c["to"]) in dst]


def status_at(changes: list[dict], when: datetime) -> str | None:
    """The status the issue was in at `when`: the last move before it."""
    last = None
    for c in changes:
        if c["at"] <= when:
            last = c["to"]
        else:
            if last is None:
                return c["from"] or None
            break
    return last


def last_signoff_before(signoff_list: list[dict], when: datetime) -> dict | None:
    before = [s for s in signoff_list if s["at"] <= when]
    return before[-1] if before else None


# ---------------------------------------------------------------------------
# Where the bug was found
# ---------------------------------------------------------------------------

_ENV_WORDS = (
    ("prod", re.compile(r"\b(prod|production|live site|in the wild|customer[s]? (?:report|saw|hit))\b", re.I)),
    ("staging", re.compile(r"\bstag(?:e|ing)\b", re.I)),
    ("UAT", re.compile(r"\b(uat|integ|integration env(?:ironment)?)\b", re.I)),
)

# Ticket status at filing -> where it most likely was found.
_STATUS_ENV = {
    "ready for uat": "UAT",
    "ready for release": "staging",
    "waiting on release": "staging",
    "done": "prod",
    "closed": "prod",
    "uat": "UAT",
}


def found_in(bug_text: str, ticket_status: str | None, last_post_qa_status: str | None) -> tuple[str, str]:
    """``(UAT | staging | prod | unknown, reason)``.

    The bug's own words win when they name exactly one environment. Otherwise
    the ticket's status when the bug was filed says it: Ready for UAT means UAT,
    Ready for Release means staging, Done means released (prod). A ticket back
    in development when the bug was filed is judged by the last post-QA status
    it had reached.
    """
    named = [env for env, rx in _ENV_WORDS if rx.search(bug_text or "")]
    if len(named) == 1:
        word = _ENV_WORDS[[e for e, _ in _ENV_WORDS].index(named[0])][1].search(bug_text).group(0)
        return named[0], f'the bug says "{word}"'
    env = _STATUS_ENV.get(_norm(ticket_status))
    if env:
        why = f"the ticket was in {ticket_status} when the bug was filed"
        if len(named) > 1:
            why += f" (the bug mentions {', '.join(named)})"
        return env, why
    env = _STATUS_ENV.get(_norm(last_post_qa_status))
    if env:
        return env, (f"the ticket was back in {ticket_status or 'development'} when the bug was filed; "
                     f"it had last reached {last_post_qa_status}")
    return "unknown", "neither the bug nor the ticket's status says where"


# ---------------------------------------------------------------------------
# Link signals
# ---------------------------------------------------------------------------

# A Jira link phrase, as read from the bug's side, and how strong it is.
LINK_PHRASES = {
    "is caused by fix for": HIGH,   # "Defect in fix"
    "is caused by": HIGH,           # "Problem/Incident"
    "relates to": MEDIUM,
    "clones": MEDIUM,
    "is cloned by": MEDIUM,
    "split from": MEDIUM,
}

# A key, not part of a file name or branch ("SK-2873-QA-upload.pdf").
_KEY_RE = re.compile(r"(?<![A-Za-z0-9_-])([A-Z][A-Z0-9]{0,9}-\d+)(?![\d_]|-[A-Za-z0-9])")

# How the sentence around a key relates the bug to that ticket. Read in this
# order; the first that matches wins. Bugs here are often written with care
# ("Found while testing SK-3039. Not caused by that change."), so a key on its
# own says little, and a denial next to it says a lot.
# "Predates" / "existed before" deny a ticket only when the *bug* is what came
# first: "Prod 1.3.13 (build 72) predates SK-1323 and passed; 1.3.14 has the
# bug" (SK-3402) blames SK-1323.
_BUG_SUBJECT = (r"\b(?:it|this|(?:(?:the|this|that) )?(?:bug|issue|problem|gap|defect|behaviou?r|crash|error|"
                r"glitch|overflow))")
_BUG_PREDATES = (_BUG_SUBJECT + r" (?:(?:also|already|likely|probably) )?"
                 r"(?:pre-?dates?|pre-?dated|exist(?:s|ed) (?:before|prior to))")
_BUG_PREDATES_ALREADY = _BUG_SUBJECT + r" (?:has )?exist(?:s|ed) already\b"
NEGATED, CAUSAL, FOLLOW_UP, FOUND_DURING, BARE = "negated", "causal", "follow_up", "found_during", "bare"
_MENTION_RULES = (
    (NEGATED, re.compile(
        r"not caused by|(?:isn'?t|is not|not) a regression|isn'?t a reg|\bnot new\b|pre-?existing|"
        r"\balready (?:there|present|happen\w*|broken)\b|(?<!not )\bexisting\b|"
        r"reproduces on \S+ \S+,? before|did(?:n'?t| not) (?:touch|change|cause)|\bunrelated\b|"
        r"not (?:related|from|due) to|not (?:from )?(?:this|that) change|\bunchanged\b|independent of|"
        r"(?:\bnot|n't|\bnever) (?:been |be )?(?:introduced|caused|brought in)\b|"
        + _BUG_PREDATES + r"|" + _BUG_PREDATES_ALREADY, re.I)),
    (CAUSAL, re.compile(
        r"\bcause[sd]?\b|\bintroduced\b|\bregressed\b|\b(?:is|was|a) regression\b|"
        r"\bregression (?:from|by|since|caused|introduced|in [A-Z])|\bbroke(?:n)? (?:by|in|since|with|after)\b|"
        r"\bcame (?:from|in with)\b|\bcomes from\b|\bbecause of\b|\bdue to\b|\bstarted (?:when|with|after)\b|"
        r"\bsince (?:the )?(?:fix|change|release) (?:for|in)\b", re.I)),
    (FOLLOW_UP, re.compile(
        r"\bfollows\b|follow[- ]?up (?:to|of|from|on)|\bround \d\b|\bremaining\b|still held under|"
        r"continu(?:es|ation of)|\bas [A-Z][A-Z0-9]+-\d+ did\b|\bsame (?:approach|pattern|fix) as\b", re.I)),
    (FOUND_DURING, re.compile(
        r"\bfound (?:while|during|when|in) |\bwhile (?:testing|reviewing|verifying)\b|"
        r"\bduring (?:the )?(?:\S+ )?(?:qa|testing|uat|review|deep dive|regression)\b", re.I)),
)
# Phrases right before the key, which beat words elsewhere in the sentence:
# "Already there before the keyboard-arrows work in SK-1" denies SK-1 even in a
# sentence that also says "regression"; "it has been there since the AI SDK
# upgrade (SK-2)" names SK-2 as the cause even after "Not new:".
_NEAR_NEGATED = re.compile(
    r"(?:not caused by|\bbefore|not from|unrelated to|"
    r"(?:\bnot|n't|\bnever) (?:been |be )?(?:introduced|caused|brought in) (?:by|in|with)|"
    + _BUG_PREDATES + r")\b[^.;:]{0,40}$", re.I)
_NEAR_CAUSAL = re.compile(
    r"(?:(?<!changed )\bsince|\bintroduced (?:by|in|with)|\bcame in with|\bcaused by|\bstarted (?:when|with|after)|"
    r"\bregression (?:from|in)|\bbroken by|\bbroke in|\bfrom the (?:change|fix) (?:in|for))\b[^.;:]{0,45}$", re.I)

_SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z])|\n\s*\n|\n\s*[•*-]\s|;\s+|\s+—\s+")


def bug_link_targets(issuelinks: Iterable[dict]) -> list[tuple[str, str]]:
    """``(other key, phrase from the bug's side)`` for each Jira link."""
    out = []
    for link in issuelinks or []:
        t = link.get("type") or {}
        if link.get("inwardIssue"):
            out.append(((link["inwardIssue"].get("key") or ""), _norm(t.get("inward"))))
        elif link.get("outwardIssue"):
            out.append(((link["outwardIssue"].get("key") or ""), _norm(t.get("outward"))))
    return out


def _sentences(text: str) -> list[str]:
    return [re.sub(r"\s+", " ", x).strip() for x in _SENTENCE.split(text or "") if x and x.strip()]


def key_mentions(text: str, keys: set[str]) -> dict[str, tuple[str, str]]:
    """``{key: (kind, quote)}`` for each wanted key named in `text`.

    The kind comes from the sentence (or ``;`` clause) holding the key, plus
    the next one when that names no other key (a denial is often the next
    sentence: "Found while testing SK-1. Not caused by that change."), unless
    a phrase right before the key says more ("already there before SK-1",
    "there since the upgrade (SK-1)"): ``negated`` ("not caused by it",
    "isn't a regression", "pre-existing"), ``causal`` ("Cause: … SK-12",
    "regression from SK-12"), ``follow_up`` ("Follows SK-12", "round 2"),
    ``found_during`` ("Found while testing SK-12") or ``bare``. Across several
    mentions of one key the strongest reading wins: a phrase at the key over
    the sentence, a denial over a cause.
    """
    # Lower rank wins. A phrase right at the key outranks the sentence.
    rank = {("near", NEGATED): 0, ("near", CAUSAL): 1, NEGATED: 2, CAUSAL: 3, FOLLOW_UP: 4, FOUND_DURING: 5, BARE: 6}
    best: dict[str, tuple[int, str, str]] = {}
    sents = _sentences(text)
    for i, sent in enumerate(sents):
        for m in _KEY_RE.finditer(sent):
            k = m.group(1).upper()
            if k not in keys:
                continue
            nxt = sents[i + 1] if i + 1 < len(sents) else ""
            window = sent + (" " + nxt if nxt and not _KEY_RE.search(nxt) else "")
            before = sent[:m.start()]
            if _NEAR_NEGATED.search(before):
                kind, r = NEGATED, rank[("near", NEGATED)]
            elif _NEAR_CAUSAL.search(before):
                kind, r = CAUSAL, rank[("near", CAUSAL)]
            else:
                kind = next((name for name, rx in _MENTION_RULES if rx.search(window)), BARE)
                r = rank[kind]
            quote = window if len(window) <= 160 else window[:157] + "…"
            if k not in best or r < best[k][0]:
                best[k] = (r, kind, quote)
    out = {k: (kind, quote) for k, (_, kind, quote) in best.items()}
    return out


def link_signals(bug: dict, ticket_keys: set[str], *, comment_texts: list[str] | None = None,
                 bug_lens: list[dict] | None = None) -> dict[str, list[dict]]:
    """``{ticket key: [signal, …]}`` for every ticket in `ticket_keys` the bug
    points at. A signal is ``{"kind", "strength", "reason"}``; strength is
    high, medium, low or ``veto`` (the bug says the ticket did not cause it).

    `bug` carries ``key``, ``summary``, ``text`` (description and template),
    ``issuelinks`` and ``parent_key``. `bug_lens` is the Bug Lens PR→ticket
    mapping already made (``{"ticket", "reason"}``), since reading it needs I/O.
    """
    found: dict[str, list[dict]] = {}
    me = (bug.get("key") or "").upper()

    def add(key: str, kind: str, strength: str, reason: str) -> None:
        key = key.upper()
        if key == me or key not in ticket_keys:
            return
        sigs = found.setdefault(key, [])
        if not any(s["kind"] == kind and s["reason"] == reason for s in sigs):
            sigs.append({"kind": kind, "strength": strength, "reason": reason})

    for other, phrase in bug_link_targets(bug.get("issuelinks") or []):
        strength = LINK_PHRASES.get(phrase)
        if strength:
            add(other, "jira_link", strength, f'Jira link: bug "{phrase}" {other}')
    if bug.get("parent_key"):
        add(bug["parent_key"], "parent", MEDIUM, f"the bug is filed under {bug['parent_key']}")
    sources = [(f"the bug's {where}", text, False)
               for where, text in (("summary", bug.get("summary") or ""), ("description", bug.get("text") or ""))]
    sources += [("a comment on the bug", text, True) for text in comment_texts or []]
    # Where the bug places itself, over every key it names (in the window or
    # not): "Found during SK-3189 QA", "not caused by SK-3189". When it does,
    # a bare mention of some other key is incidental ("SK-3025 iPhone Duo
    # simulator", the name of a test device), so it is only possible.
    placed: set[str] = set()
    for _, text, _ in sources:
        every = {m.group(1).upper() for m in _KEY_RE.finditer(text)}
        placed |= {k for k, (kind, _) in key_mentions(text, every).items()
                   if kind in (NEGATED, CAUSAL, FOUND_DURING)}
    for where, text, is_comment in sources:
        for k, (kind, quote) in key_mentions(text, ticket_keys).items():
            q = quote.replace('"', "'")
            if kind == NEGATED:
                add(k, "text_negated", "veto", f'{where} says it is not from {k}: "{q}"')
            elif kind == CAUSAL:
                add(k, "text_causal", HIGH, f'{where} says it came from {k}: "{q}"')
            elif kind == FOUND_DURING:
                add(k, "text_found_during", MEDIUM, f'{where} says it was found while testing {k}: "{q}"')
            elif kind == BARE:
                elsewhere = sorted(placed - {k})
                weak = is_comment or bool(elsewhere)
                note = f" (the bug places itself on {', '.join(elsewhere[:2])} instead)" if elsewhere else ""
                add(k, "comment_mention" if is_comment else "text_mention", LOW if weak else MEDIUM,
                    f'{where} names {k}: "{q}"{note}')
            # FOLLOW_UP: follow-on work, not a defect the ticket caused. No signal.
    for row in bug_lens or []:
        add(row["ticket"], "bug_lens", MEDIUM, row["reason"])
    return found


RULED_OUT = "ruled_out"
# Signals that come from people tying the bug to the ticket; they count as one
# source however many of them agree. Bug Lens and file overlap are separate.
_HUMAN = {"jira_link", "parent", "text_mention", "comment_mention", "text_found_during", "text_causal"}


def confidence(signals: list[dict]) -> str:
    """``high``: a high signal (a "caused by" link, the bug saying the ticket
    caused it), or a person's link agreeing with Bug Lens. ``ruled_out``: the
    bug says the ticket did not cause it, and nothing high says it did.
    ``medium``: one medium signal. ``low``: only weak ones (a bare mention in
    a comment, file overlap)."""
    if any(s["strength"] == HIGH for s in signals):
        return HIGH
    if any(s["strength"] == "veto" for s in signals):
        return RULED_OUT
    families = {("human" if s["kind"] in _HUMAN else s["kind"]) for s in signals if s["strength"] == MEDIUM}
    if "human" in families and "bug_lens" in families:
        return HIGH
    if families:
        return MEDIUM
    return LOW


def strongest(a: str, b: str) -> str:
    return a if _RANK.get(a, 0) >= _RANK.get(b, 0) else b


# ---------------------------------------------------------------------------
# Weak signal: the bug's fix touched the ticket's files
# ---------------------------------------------------------------------------

_GENERIC_FILE = re.compile(
    r"(^|/)(package(-lock)?\.json|yarn\.lock|pnpm-lock\.yaml|.*\.lock|CHANGELOG(\.md)?|README(\.md)?|"
    r"\.github/.*|.*\.snap|values\.ya?ml|Chart\.ya?ml|.*\.csproj|Directory\.Packages\.props|.*\.md|"
    r"docs/.*|\.[^/]+/.*)$",
    re.I,
)


def meaningful_overlap(files_a: Iterable[str], files_b: Iterable[str]) -> list[str]:
    """Files both changed, without lockfiles, docs, CI, deploy and agent-config
    files (``.agents/``, ``.codex/``) that every PR touches."""
    return sorted({f for f in set(files_a) & set(files_b) if not _GENERIC_FILE.search(f)})


# ---------------------------------------------------------------------------
# Plan coverage: text first
# ---------------------------------------------------------------------------

_STOP = set("""
a an the is in on at to for of and or not with when that this it be are was were has have had
does do did by as but from into then than there their them they you your we our us i me my
should would could will can cannot cant dont doesnt isnt wont also just only very more most
user users click clicks clicked tap taps page screen open opens opened see sees shown shows show
verify verifies check checks confirm ensure expected expect actual result results behavior
behaviour current step steps reproduce repro issue bug error fails failed fail working works
case test tests testing qa after before while if else any all each every some other same new
""".split())

_TEMPLATE_LINE = re.compile(
    r"(clear steps on how|clearly explain|score & explain|how to score a bug|bug score)", re.I)


def clean_bug_text(text: str) -> str:
    """Drop the bug template's instruction lines, which every bug carries."""
    return "\n".join(line for line in (text or "").splitlines() if not _TEMPLATE_LINE.search(line))


def tokens(text: str) -> list[str]:
    out = []
    for w in re.findall(r"[a-z][a-z0-9]+", (text or "").lower()):
        if len(w) < 3 or w in _STOP:
            continue
        for suf in ("ing", "ed", "es", "s"):
            if len(w) > len(suf) + 3 and w.endswith(suf):
                w = w[: -len(suf)]
                break
        out.append(w)
    return out


def case_text(case: dict) -> str:
    """A case's title, steps and expected result. Preconditions are left out:
    they carry setup boilerplate shared by every case."""
    item = case.get("case") or {}
    parts = [case.get("title") or item.get("title") or ""]
    for field in ("steps", "expected", "expected_result", "expected_results", "test"):
        v = item.get(field) if isinstance(item, dict) else None
        if isinstance(v, list):
            parts += [str(x if not isinstance(x, dict) else " ".join(map(str, x.values()))) for x in v]
        elif v:
            parts.append(str(v))
    if isinstance(item, str):
        parts.append(item)
    return "\n".join(parts)


def rank_cases(bug_text: str, cases: list[dict]) -> list[tuple[float, dict]]:
    """Cases by TF-IDF cosine similarity to the bug, best first. IDF is taken
    over the plan's own cases, so words every case shares count for little."""
    docs = [Counter(tokens(case_text(c))) for c in cases]
    n = len(docs) or 1
    df = Counter(t for d in docs for t in d)
    idf = {t: math.log((n + 1) / (c + 0.5)) + 1 for t, c in df.items()}
    q = Counter(tokens(bug_text))

    def vec(d: Counter) -> dict[str, float]:
        return {t: (1 + math.log(c)) * idf.get(t, math.log(n + 1) + 1) for t, c in d.items()}

    qv = vec(q)
    qn = math.sqrt(sum(v * v for v in qv.values())) or 1.0
    ranked = []
    for d, c in zip(docs, cases):
        dv = vec(d)
        dn = math.sqrt(sum(v * v for v in dv.values())) or 1.0
        dot = sum(qv[t] * dv[t] for t in qv if t in dv)
        ranked.append((round(dot / (qn * dn), 4), c))
    ranked.sort(key=lambda x: -x[0])
    return ranked


# Text decides only when it is clear either way; the middle goes to the model.
MATCH_SCORE = 0.45
MATCH_MARGIN = 0.15
GAP_SCORE = 0.06


def text_decision(ranked: list[tuple[float, dict]]) -> tuple[str, dict | None, str]:
    """``(match | gap | unsure, case, reason)`` from the ranking alone."""
    if not ranked:
        return GAP, None, "the plan has no cases"
    top, case = ranked[0]
    second = ranked[1][0] if len(ranked) > 1 else 0.0
    if top >= MATCH_SCORE and top - second >= MATCH_MARGIN:
        return "match", case, f"text overlap {top:.2f} with {case['id']} (next best {second:.2f})"
    if top < GAP_SCORE:
        return GAP, None, f"no case shares the bug's words (best overlap {top:.2f})"
    return "unsure", None, f"best text overlap {top:.2f} ({case['id']}), next {second:.2f}: not clear either way"


def outcome_for_case(state: str | None, plan_has_marks: bool) -> str:
    """What a matched case's recorded result says about the escape.

    `state` is ``passed``, ``failed``, ``not_run`` or None (nothing that counts
    was recorded for it).
    """
    if state == "passed":
        return CASE_PASSED
    if state == "failed":
        return CASE_FAILED
    if state == "not_run" or plan_has_marks:
        return CASE_NOT_RUN
    return CASE_UNMARKED


# ---------------------------------------------------------------------------
# Handoff tickets
# ---------------------------------------------------------------------------


def handoff_reason(key: str, summary: str | None, labels: Iterable[str] | None, *,
                   handoff_labels: Iterable[str], handoff_keywords: Iterable[str],
                   exclude_keys: Iterable[str]) -> str | None:
    """Why a ticket is a QA / design-review handoff, or None when it is not.

    Bugs found in a handoff are QA catches, not escapes, so the run sets the
    ticket aside. Deterministic, in this order: the explicit key list, a
    label, a phrase in the summary. Matching is case-insensitive and treats hyphens
    as spaces; a phrase
    matches on word boundaries so "QA handoff" does not match inside another
    word. A bare "handoff" is deliberately not a phrase: product tickets use
    it too ("Hand-off signing sessions").
    """
    if (key or "").upper() in {k.strip().upper() for k in exclude_keys if k and k.strip()}:
        return "listed in ESCAPED_BUG_EXCLUDE_KEYS"
    have = {str(label).strip().lower(): str(label) for label in labels or []}
    for want in handoff_labels:
        w = (want or "").strip().lower()
        if w and w in have:
            return f'label "{have[w]}"'
    def squash(v: str) -> str:  # case, runs of space and hyphens do not matter
        return re.sub(r"[\s_-]+", " ", (v or "").strip().lower())

    text = squash(summary)
    for phrase in handoff_keywords:
        p = squash(phrase)
        if p and re.search(rf"(?<![a-z0-9]){re.escape(p)}(?![a-z0-9])", text):
            return f'summary says "{phrase.strip()}"'
    return None


# ---------------------------------------------------------------------------
# Is a run fit to be saved as a data point?
# ---------------------------------------------------------------------------

# Unread items and notes that change the headline numbers (not the "possible"
# tier, which is never counted, nor plan coverage, which says "undecided").
_HEADLINE_UNREAD = ("full changelog of", "created date of", "Bug Lens analyses", "(Bug Lens blame)")
_HEADLINE_NOTES = ("GitHub reads skipped", "GitHub rate limit could not be read")


def degraded_reasons(run: dict) -> list[str]:
    """Why this run's headline numbers cannot be trusted, or [] when they can.

    A weekly data point that quietly missed half its inputs would read as a
    real fall in escapes (the repo's recurring "transient failure stated as
    fact" bug), so the scheduled job refuses to save such a run.
    """
    why: list[str] = []
    if not (run.get("counts") or {}).get("tickets_signed_off"):
        why.append("no signed-off tickets were found for the window (Jira returned nothing, or the QA / "
                   "sign-off statuses do not match this project's workflow)")
    for u in run.get("unread") or []:
        if any(m in u for m in _HEADLINE_UNREAD):
            why.append(f"could not read: {u}")
    for n in run.get("notes") or []:
        if any(m in n for m in _HEADLINE_NOTES):
            why.append(n)
    return why


# ---------------------------------------------------------------------------
# Headline numbers
# ---------------------------------------------------------------------------


def primary_links(links: list[dict]) -> list[dict]:
    """One link per escaped bug (high or medium): the most confident, then
    the most recent sign-off. Headline numbers count bugs, not links."""
    best: dict[str, dict] = {}
    for link in links:
        if link["confidence"] not in (HIGH, MEDIUM):
            continue
        cur = best.get(link["bug_key"])
        rank = (_RANK[link["confidence"]], str(link.get("signoff_at") or ""))
        if cur is None or rank > (_RANK[cur["confidence"]], str(cur.get("signoff_at") or "")):
            best[link["bug_key"]] = link
    return sorted(best.values(), key=lambda link: link["bug_key"])


def _pct(part: int, whole: int) -> float | None:
    return round(100.0 * part / whole, 1) if whole else None


def summarize(links: list[dict], signed_off_tickets: int) -> dict:
    """The numbers at the top of the report."""
    primary = primary_links(links)
    bugs = len(primary)
    tickets_hit = {link["ticket_key"] for link in links if link["confidence"] in (HIGH, MEDIUM)}
    outcomes = Counter((link.get("coverage") or {}).get("outcome") or UNDECIDED for link in primary)
    had_case = sum(outcomes[o] for o in HAD_CASE)
    days = [link["days_to_escape"] for link in primary if link.get("days_to_escape") is not None]
    where = Counter(link.get("found_in") or "unknown" for link in primary)
    return {
        "signed_off_tickets": signed_off_tickets,
        "escaped_bugs": bugs,
        "tickets_with_escape": len(tickets_hit),
        "escaped_bugs_per_ticket": round(bugs / signed_off_tickets, 3) if signed_off_tickets else None,
        "escape_rate_pct": _pct(len(tickets_hit), signed_off_tickets),
        "by_confidence": dict(Counter(link["confidence"] for link in primary)),
        "possible_links": sum(1 for link in links if link["confidence"] == LOW),
        "ruled_out_links": sum(1 for link in links if link["confidence"] == RULED_OUT),
        "outcomes": {o: outcomes.get(o, 0) for o in OUTCOME_WORDS},
        "had_case_pct": _pct(had_case, bugs),
        "missed_pct": _pct(outcomes[CASE_PASSED], bugs),
        "not_run_pct": _pct(outcomes[CASE_NOT_RUN] + outcomes[CASE_UNMARKED], bugs),
        "gap_pct": _pct(outcomes[GAP], bugs),
        "no_plan_pct": _pct(outcomes[NO_PLAN], bugs),
        "median_days_to_escape": round(median(days), 1) if days else None,
        "found_in": dict(where),
    }
