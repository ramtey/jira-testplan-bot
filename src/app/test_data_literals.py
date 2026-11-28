"""Rule AN: test data whose exact characters are the point of a case stays literal.

SK-3219 (plan 798 v1): a redaction pass after the generator replaced every
email-shaped value with ``<test-account>``. The edge case "Create Transaction
email boundary table" then read

    | <test-account> | rejected (TLD of 1 letter) |
    | <test-account> | accepted |

— identical inputs, opposite expected results — and ``o'<test-account>`` no
longer said which domain. The unit-test table in ``code_review_checks``
became rows that cannot be written as code. The tester invented the values, so
a pass proved only what they guessed.

The redaction pass now keeps synthetic and malformed addresses
(``llm_client._is_synthetic_email``). This module does not trust that, or the
generator: before save it reads every case's ``test_data`` table and every
``suggested_test`` and flags

* **duplicate input** — two rows with the same input text and different
  expected results (any case);
* **bare placeholder** — an input that is only a placeholder token
  (``<test-account>``, ``<email>``) in a boundary or validation case;
* **placeholder in a unit test** — a ``suggested_test`` input holding a
  placeholder token, which cannot compile.

A flagged case is marked not runnable in place (like rule X) and recorded on
the case (``grounding_downgrades``) and in the re-check report, so the
grounding re-read and quarantine see it. Nothing is reordered.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

CASE_SECTIONS = ("happy_path", "edge_cases", "integration_tests", "security_negative_tests", "needs_spec_cases")
UNIT_TEST_SECTIONS = ("code_review_checks",)

MARKER = "Not runnable as written (rule AN): {what} —"
UNIT_MARKER = "Not compilable as written (rule AN): {what} —"

_PLACEHOLDER_RE = re.compile(r"<[A-Za-z][\w-]*>")
_ARROW_RE = re.compile(r"\s*(?:→|->|=>|⇒)\s*")
_QUOTED_RE = re.compile(r"'([^']*)'|\"([^\"]*)\"|`([^`]*)`")
_SEPARATOR_ROW_RE = re.compile(r"^\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)*\|?\s*$")
_EXPECTED_HEADER_RE = re.compile(
    r"expect|result|outcome|verdict|should|\bthen\b|\bafter\b|accepted\?|rejected\?|valid\?", re.I)
_VALIDATION_TITLE_RE = re.compile(r"\b(?:validat\w*|boundary|invalid|format)\b", re.I)
_VALIDATION_CATEGORIES = frozenset({"boundary", "error_handling", "validation", "input_validation"})


def _strip_input(cell: str) -> str:
    """The input as the tester types it: outer whitespace off, and one pair of
    outer quotes or backticks off with the whitespace inside them kept."""
    s = cell.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "'\"`":
        return s[1:-1]
    return s


def _norm_expected(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def _cells(line: str) -> list[str]:
    return [c.strip() for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))]


def _table_rows(text: str) -> list[tuple[list[str], str]]:
    """(input cells, expected) per markdown table body row.

    The expected column is the one whose header names a result (Expected,
    Result, Outcome, After …); every other column is part of the input, so
    ``| flag | env | Expected |`` rows differ by env. With no such header the
    whole row is input: ``| Field | Value |`` lists are not checked for
    duplicates, only for placeholders.
    """
    rows: list[tuple[list[str], str]] = []
    header: list[str] | None = None
    expected_cols: set[int] = set()
    in_body = False
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            header, in_body = None, False
            continue
        if _SEPARATOR_ROW_RE.match(line):
            in_body = header is not None
            if header:
                expected_cols = {i for i, h in enumerate(header) if _EXPECTED_HEADER_RE.search(h)}
            continue
        if not in_body:
            header = _cells(line)
            continue
        cells = _cells(line)
        if len(cells) < 2:
            continue
        inputs = [c for i, c in enumerate(cells) if i not in expected_cols]
        expected = " | ".join(c for i, c in enumerate(cells) if i in expected_cols)
        rows.append((inputs, expected))
    return rows


def _arrow_rows(text: str) -> list[tuple[list[str], str]]:
    """(input, expected) from ``a, 'b' → false; 'c' → true`` lists.

    Segments split on ';' and newlines. Quoted items on the left of the arrow
    are inputs each; with none quoted, the whole left side (after a ``Label:``
    prefix) is one input.
    """
    rows: list[tuple[list[str], str]] = []
    for seg in re.split(r"[;\n]", text):
        if seg.lstrip().startswith("|"):
            continue
        parts = _ARROW_RE.split(seg, maxsplit=1)
        if len(parts) != 2:
            continue
        left, right = parts
        right = re.split(r"(?<=[.!?])\s+[A-Z]", right, maxsplit=1)[0]
        quoted = [next(g for g in m.groups() if g is not None) for m in _QUOTED_RE.finditer(left)]
        if quoted:
            rows.extend(([f"'{q}'"], right) for q in quoted)
        else:
            left = left.rsplit(": ", 1)[-1]
            if left.strip():
                rows.append(([left], right))
    return rows


def _rows(text: str) -> list[tuple[list[str], str]]:
    return _table_rows(text) + _arrow_rows(text)


def find_problems(text: str, *, validation: bool, unit_test: bool = False) -> list[str]:
    """Rule AN problems in one test_data / suggested_test text, one line each."""
    if not isinstance(text, str) or not text.strip():
        return []
    problems: list[str] = []
    by_input: dict[str, set[str]] = {}
    order: list[str] = []
    for raw_cells, expected in _rows(text):
        values = [_strip_input(c) for c in raw_cells]
        if not any(v.strip() for v in values):
            continue
        value = " | ".join(values)
        if value not in by_input:
            by_input[value] = set()
            order.append(value)
        if expected.strip():
            by_input[value].add(_norm_expected(expected))
        for v in values:
            if unit_test and _PLACEHOLDER_RE.search(v):
                msg = f"input {v!r} holds a placeholder, not a literal value"
            elif validation and _PLACEHOLDER_RE.fullmatch(v):
                msg = f"input {v!r} is only a placeholder; the exact value is what this case tests"
            else:
                continue
            if msg not in problems:
                problems.append(msg)
    for value in order:
        if len(by_input[value]) > 1:
            problems.append(f"input {value!r} appears in {len(by_input[value])} rows with different "
                            "expected results")
    return problems


def _is_validation_case(case: dict) -> bool:
    if (case.get("category") or "").lower() in _VALIDATION_CATEGORIES:
        return True
    return bool(_VALIDATION_TITLE_RE.search(case.get("title") or ""))


def _items(test_plan: Any, sections: Iterable[str]):
    for section in sections:
        for i, case in enumerate(getattr(test_plan, section, None) or []):
            if isinstance(case, dict):
                yield section, i, case


def check_test_data_literals(test_plan: Any, report: dict) -> int:
    """Mark every case whose test data cannot be run as written (rule AN). Returns cases marked."""
    from .plan_recheck import _record

    n = 0
    for section, _, case in _items(test_plan, CASE_SECTIONS):
        problems = find_problems(case.get("test_data") or "", validation=_is_validation_case(case))
        if not problems or "(rule AN)" in (case.get("expected") or ""):
            continue
        what = "; ".join(problems)
        case["expected"] = f"{MARKER.format(what=what)} {(case.get('expected') or '').strip()}".strip()
        _record(report, case, section, "AN", "marked", what)
        n += 1
    for section, _, item in _items(test_plan, UNIT_TEST_SECTIONS):
        suggested = item.get("suggested_test") or ""
        problems = find_problems(suggested, validation=True, unit_test=True)
        if not problems or "(rule AN)" in suggested:
            continue
        what = "; ".join(problems)
        item["suggested_test"] = f"{UNIT_MARKER.format(what=what)} {suggested.strip()}"
        _record(report, item, section, "AN", "marked", what)
        n += 1
    return n
