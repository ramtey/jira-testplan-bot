"""Rule AV: where the code and the ticket disagree, as a short table at the top.

The 5-ticket benchmark on 2026-12-31
(``~/uat-walkthroughs/t4-tooling-vs-raw-agent-benchmark/report.md``) found
that a raw agent's most useful habit was to open its plan with a table of
places where the code differs from the ticket: a flag that is off by default,
a fix that only ships in the mobile build, a route the ticket relies on that is
not in the service, an AC that was already implemented. The bot often knew
these things too, but scattered them across risks, gaps and case notes, where
a tester reads them after they have already started.

This module keeps that table honest:

* ``clean_rows`` keeps only complete rows (``jira_says``, ``code_shows``,
  ``code_source``, ``qa_impact``) and at most ``MAX_ROWS`` of them. Zero rows is
  the expected answer for most tickets, and no heading is rendered for it.
* ``check_code_ticket_disagreements`` drops every row whose ``code_source``
  does not name a file the generator actually read (the same readable-path set
  step grounding uses). A "code shows" claim with no read file behind it is the
  exact failure the evidence rules exist to stop, and at the top of the plan it
  would be the first thing a tester believes.

The field sits outside every case section, so it never changes the progress
key (``h-e-i-r-c-s``), a case id, or the coverage review that compares cases
between plan versions.
"""

from __future__ import annotations

import re
from typing import Any

FIELD = "code_ticket_disagreements"
MAX_ROWS = 4
HEADING = "Where Code & Ticket Disagree"
COLUMNS = ("Jira says", "Code shows", "QA impact")

_REQUIRED = ("jira_says", "code_shows", "code_source", "qa_impact")
_LINE_SUFFIX_RE = re.compile(r":\d+(?:-\d+)?$")
# A source may carry a repo prefix ("acme/api:src/x.ts:12") or a trailing
# aside ("src/x.ts:12 — the default"). The path is the first token.
_ASIDE_RE = re.compile(r"\s+(?:—|-|\().*$")


def _text(value: Any) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def clean_rows(raw: Any) -> list[dict]:
    """Complete rows only, capped at ``MAX_ROWS``. Anything else becomes ``[]``."""
    if not isinstance(raw, list):
        return []
    rows: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        row = {k: _text(item.get(k)) for k in _REQUIRED}
        if not all(row.values()):
            continue
        kind = _text(item.get("kind"))
        if kind:
            row["kind"] = kind
        rows.append(row)
        if len(rows) == MAX_ROWS:
            break
    return rows


def source_path(source: str) -> str:
    """The file path in a ``code_source`` such as ``repo:src/x.ts:12 — note``."""
    text = _ASIDE_RE.sub("", _text(source)).strip("` ")
    text = _LINE_SUFFIX_RE.sub("", text)
    # "acme/api:src/x.ts" → "src/x.ts"; a Windows-style drive letter never
    # reaches us, so the last colon-separated part is the path.
    if ":" in text:
        text = text.rsplit(":", 1)[-1]
    return text.strip().lstrip("./")


def source_was_read(source: str, code_paths: set[str]) -> bool:
    """Whether ``source`` names a file in ``code_paths`` (suffix match allowed)."""
    path = source_path(source)
    if not path or "/" not in path and "." not in path:
        return False
    return any(p == path or p.endswith("/" + path) for p in code_paths)


def check_code_ticket_disagreements(test_plan: Any, code_paths: set[str]) -> list[dict]:
    """Clean ``test_plan.code_ticket_disagreements`` in place; return dropped rows.

    Each dropped row is ``{"jira_says", "code_source", "reason"}`` for the
    plan's provenance, so a reviewer can see that a row existed and why it is
    not shown.
    """
    raw = getattr(test_plan, FIELD, None)
    if not raw:
        setattr(test_plan, FIELD, None)
        return []
    complete = clean_rows(raw)
    dropped: list[dict] = []
    if isinstance(raw, list):
        n_complete = sum(1 for r in raw if isinstance(r, dict) and all(_text(r.get(k)) for k in _REQUIRED))
        n_incomplete = len(raw) - n_complete
        if n_incomplete:
            dropped.append({"reason": "incomplete", "count": n_incomplete})
        if n_complete > MAX_ROWS:
            dropped.append({"reason": "over_limit", "count": n_complete - MAX_ROWS})
    kept: list[dict] = []
    for row in complete:
        if source_was_read(row["code_source"], code_paths):
            kept.append(row)
        else:
            dropped.append({"reason": "source_not_read", "jira_says": row["jira_says"],
                            "code_source": row["code_source"]})
    setattr(test_plan, FIELD, kept or None)
    return dropped


# --- rendering (Python side; the browser and Jira use frontend/src/utils/markdown.js) ---


def _cell(value: str) -> str:
    return _text(value).replace("|", "\\|")


def rows_of(plan: dict) -> list[dict]:
    """Rows to render from a stored plan body. A plan saved before rule AV has none."""
    return clean_rows((plan or {}).get(FIELD)) if isinstance(plan, dict) else []


def _table(rows: list[dict]) -> str:
    out = ["| " + " | ".join(COLUMNS) + " |", "|" + "|".join("---" for _ in COLUMNS) + "|"]
    for r in rows:
        code = f"{_cell(r['code_shows'])} (`{_cell(r['code_source'])}`)"
        out.append(f"| {_cell(r['jira_says'])} | {code} | {_cell(r['qa_impact'])} |")
    return "\n".join(out) + "\n"


def markdown_table(plan: dict) -> str:
    """The section as markdown, or ``""`` (no heading) when there are no rows.

    Byte for byte what ``formatTestPlanAsMarkdown`` writes for it.
    """
    rows = rows_of(plan)
    if not rows:
        return ""
    return f"## ⚖️ {HEADING} ({len(rows)})\n\n{_table(rows)}\n"


def jira_text(plan: dict) -> str:
    """The section as Jira comment text, or ``""`` when there are no rows.

    Byte for byte what ``formatTestPlanAsJira`` writes for it; the table
    becomes an ADF table in ``jira_client.markdown_to_adf``.
    """
    rows = rows_of(plan)
    if not rows:
        return ""
    return f"⚖️ {HEADING.upper()} ({len(rows)})\n\n{_table(rows)}\n{'═' * 44}\n\n"
