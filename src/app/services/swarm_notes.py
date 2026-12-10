"""Remove in-band bot annotations from stored plan text for Swarm."""

import re
from typing import Any

from ..risk_profiles import _TAG_RE

# Notes from the critics can contain file:line citations, quoted labels with
# colons, and nested parentheses (e.g. a surface name containing a repo).
_PAREN_CONTENT = r"(?:[^()]|\((?:[^()]|\([^()]*\))*\))*"
_PAREN = rf"\({_PAREN_CONTENT}\)"
_COLON_DETAIL = rf'''(?:[^()"“:\n]|:(?!\s|$)|{_PAREN}|"[^"\n]*"|“[^”\n]*”)*?'''
_RISK_TAG = re.compile(rf"{_TAG_RE.pattern}[ \t]?")

# These suffixes have their own delimiters. A route citation can itself have
# brackets, for example a regex character class or a dynamic route filename.
_NOTES = tuple(re.compile(p) for p in (
    r"\s*\[Route \(rule AQ\): (?:[^\[\]]|\[[^\[\]]*\])*\]",
    rf"\s*\(alternate entry, rule AQ: {_PAREN_CONTENT}\)",
    rf"\s*\(from the explorer['’]s note\b{_PAREN_CONTENT}\)",
    rf"\s*\(Unverified — not a whole name in the code; it has {_PAREN_CONTENT}\)",
    rf"\s*\(Untraced: {_PAREN_CONTENT}\)",
    r"\s+Unverified — these steps do not reach it \(rule Q\): [\s\S]*$",
    r"\s+Unverified \(rule AK\): [^\n]*?these sequential steps may not reach it\.",
    r"\bUnverified: whether [^;\n]*;[ \t]*",
    r"\bBLOCKED BY SETUP \(rule AF\):[\s\S]*? — run once it exists\.\s?",
    r"\b(?:Precondition:[ \t]*)?Build check passed\b[^.\n()]*(?:\([^()]*\))?\.\s?",
    r"\bDeployment \(rule AF\): [\s\S]*?The build check at the top of the plan decides "
    r"whether this environment runs the change; this case is not blocked on it\.\s?",
    rf'\bLabel from code \(rule AR\): [^\n]*? is shown as "[^"\n]*" {_PAREN}'
    r'(?:; "[^"\n]*" in \S+?)*\.\s?',
    r"\bLabel unverified \(rule AR\): [\s\S]*?This is not setup: run the case, assert the "
    r"outcome, and record the label you see\.\s?",
    r" \(label unverified\)",
    r"\s+(?:Covered by [^\n]*? \(rule AM: a tester cannot cause this from outside; read that test's result in "
    r"CI, or run it\)|Asserted by [^\n]*? \(rule AM: a tester cannot cause this from outside\)|"
    r"Manual — needs [^\n]*? \(rule AM\): a tester cannot cause this from outside and no test asserting "
    r"it was found; run only with [^\n]*?, otherwise skip)\.",
    rf"\s*\(rule AM: {_PAREN_CONTENT}\)",
    # Numbered AQ preconditions are appended critic commentary. An unnumbered
    # AQ precondition holds the replacement case's runnable setup.
    r"(?:^|\s+)Route precondition for step \d+ \(rule AQ\):[\s\S]*?"
    r"(?=\s+Route precondition \(rule AQ\):|\Z)",
    r"\bRoute precondition \(rule AQ\):[ \t]?",
    r"\bPre-existing behaviour, not changed by this ticket:[ \t]?",
    r"\s+Chain \(found by re-check, rule AO\):[^\n]*$",
))

# The colon following a rule or a known label is part of the annotation.
# Match the actual labels rather than treating arbitrary prose before a colon
# as a note. After a label, the rest of the step/expectation is unchanged.
_LABEL = re.compile(
    rf"(?<!\w)(?:"
    rf"(?:⚠️\s*)?Unverified\s+—\s+(?:"
    rf"assumption(?: {_PAREN})?|label per ticket, not found in code(?: {_PAREN})?"
    rf"|not found in the cited code(?: {_PAREN})?"
    rf"|(?:not checked against |the surface check says |keyboard focus path was not checked|"
    rf"no line shown that reports this|command or identifier does not match the build config|"
    rf"this claim about CI names no CI file){_PAREN_CONTENT}?\(rule (?:P|R|Y|M)\))"
    rf"|From testing note [\w, -]+ {_PAREN}"
    rf"|(?:Not performable on |Not observable on ){_PAREN_CONTENT}?\(rule P\)"
    rf"|(?:Platform-dependent — |Check scope — |Not counted — |Not reachable in the running app — |"
    rf"Contradicted by the CI config — |Unconfirmed — this says CI does not run something|"
    rf"Not applicable: |Only on ){_PAREN_CONTENT}?\(rule (?:G|J|L|M|N)\)"
    rf"|Re-traced from the code \(rule Q\)|Before this change \(rule T, re-read from the old code\)"
    rf"|No test asserts this \(rule S\) — from reading the code(?: {_PAREN})?"
    rf"|(?:Unverified route|Route not cited|Not runnable as written) \(rule AQ\) — {_COLON_DETAIL}"
    rf"|No route \(rule AQ\) — (?:step \d+: )?{_COLON_DETAIL}"
    rf"|(?:Unverified row reference|Unverified count|Test data breaks validation|"
    rf"Test data not checked against validation|Not applicable|Unverified section) "
    rf"\(rule AS\) — {_COLON_DETAIL}"
    rf"|Not observable as written \(rule AK\): this Expected only names internal code paths — "
    rf"record the response, the stored data and any log line instead"
    rf"):(?=\s|$)\s?"
)

_EXPLANATION = re.compile(
    r"(?<!\w)(?:"
    r"(?:Contradicted by the code \(rule Q\)|Unverified before-behaviour \(rule T\)|"
    r"Not runnable as written \(rule X\)|Route not checked against the router \(rule AA\)|"
    r"Route not found where the plan cites it \(rule AA\)|Response field not confirmed \(rule AB\)|"
    r"Not visible from outside \(rule AB\)|Unverified on a deployed environment \(rule AC\)|"
    r"Cannot tell rejection from route-not-found \(rule AI\)|"
    r"Count depends on the deployment layout \(rule AD\)|(?:Unverified|Contradicted by the repo's files) "
    r"\(rule AG\)|Wrong deployment for these logs \(rule AJ\)|Confirm the deployment first \(rule AJ\)|"
    r"Build check names the wrong deployment \(rule AJ\)|Answered first by the auth layer \(rule AM\)|"
    r"Order of checks unverified \(rule AM\)|Not compilable as written \(rule AN\)|"
    r"Disputed by a second review \(rule AU\)|Exact message unverified \(rule Q, first rejecting check\)):[^\n]*? —"
    r"|Not reachable in the running app — nothing a tester can do produces this condition, so this case "
    r"cannot pass or fail on the change \(rule L\):[^\n]*? —"
    r"|Unverified — command or identifier does not match the build config \(rule Y\):[^\n]*? —(?=[^\n]*\bSteps:)"
    r"|Endpoint path (?:unverified|disputed) \(rule AI\):[^\n]*? — confirm [^\n]*?(?:before grading this case|this case) —"
    r"|Only a unit test can check this, but no test is named \(rule AE\) —"
    r"|Per-pod limit \(rule AD\):[^\n]*? Single-pod prediction, not the pass criterion:"
    r")\s?"
)

_REGRESSION_PRIORITY = re.compile(r"^[ \t]*[🔴🟡🟢][\ufe0f]?[ \t]?")
_AO_PREFIX = re.compile(r"^(?:Untraced|Not at risk from this change) \(rule AO\):[^\n]*? —[ \t]?")
_RISK_CONTEXT = re.compile(
    r"\s+(?:[—-]\s+)?\b(?:at risk via|Chain:\s+(?=[^\n]*(?:\.\w+:\d+| → ))|Untraced:)\s*.*?"
    r"(?=\s+(?:Runs as:|Auth:|Steps:))", re.I | re.S
)

# The last check also catches unfamiliar formats, including older drafts.
ANNOTATION_MARKERS = (
    ("rule annotation", re.compile(r"\brule\s+[A-Z]{1,2}\s*[):,]")),
    ("unverified note", re.compile(r"\bUnverified\s*[—:]")),
    ("untraced note", re.compile(r"\bUntraced\b", re.I)),
    ("risk explanation", re.compile(r"\bat risk via\b", re.I)),
    ("caller chain", re.compile(r"\bChain:\s+(?=[^\n]*(?:\.\w+:\d+| → ))")),
    ("explorer note", re.compile(r"\bexplorer['’]s note\b", re.I)),
    ("risk dot", re.compile(r"[🔴🟡🟢]")),
    ("risk profile", _TAG_RE),
    ("testing note", re.compile(r"\bFrom testing note\b")),
    ("unverified label", re.compile(r"\(label unverified\)")),
    ("build precondition", re.compile(r"\bBuild check passed\b")),
    ("scope note", re.compile(r"\bPre-existing behaviour, not changed by this ticket:")),
)


def strip_notes(text: Any) -> Any:
    """Remove recognized annotations without rewriting the case."""
    if not isinstance(text, str):
        return text
    cleaned = _RISK_TAG.sub("", text)
    for pattern in _NOTES:
        cleaned = pattern.sub("", cleaned)
    cleaned = _EXPLANATION.sub("", cleaned)
    cleaned = _LABEL.sub("", cleaned)
    return cleaned


def strip_regression_notes(text: str) -> str:
    """Rule AO's risk and caller-chain prose sits before the runnable fields."""
    text = _REGRESSION_PRIORITY.sub("", strip_notes(text))
    text = _AO_PREFIX.sub("", text)
    # Limit this edit to the header, where the plan schema puts the risk prose.
    before_steps, separator, steps = text.partition("Steps:")
    if separator:
        before_steps = _RISK_CONTEXT.sub("", before_steps + separator).removesuffix(separator)
    return before_steps + separator + steps
