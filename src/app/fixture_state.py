"""Rule AS: fixture steps and test data start from the app's real state.

SK-3123 (plan 866 v1, sanitized in tests/fixtures/sk3123) wrote list steps as
if every list starts empty and test data without reading the field's
validation:

* happy_path:0 "Tap the add button twice. Fill row 0 name 'Pest Inspection'
  amount 100 and row 1 name 'Home Inspection' amount 325", Expected "No row 1
  remains" after removing row 0. The new Buyer Net Sheet opens with the
  Miscellaneous Fees list already holding those two fees (account defaults),
  so the steps added blank rows 2 and 3, which block Done ("Fee name must be
  at least 2 characters"), and two rows remained.
* edge_cases:2 "Add 3 fees: A $10, B $20, C $30. Tap ⊖ on B (row 1)". With two
  default fees B is row 3; and one-character names fail the field's own
  min-length check.
* edge_cases:3 assumed an "Additional details and closing costs" section that
  the form renders only when ``additional.length > 0`` — false for every
  calculator in scope.

A correct product then looks broken, or the tester deviates from the steps.

What this pass does (code only, before save, from plan_recheck)
---------------------------------------------------------------
For every graded case that is not an HTTP/CLI case:

* **Absolute row references** — a step or Expected that names a list row by
  number ("row 0", "(row 1)", a ``…-item-name-2`` test id, "the second fee")
  or asserts an absolute count ("no row 1 remains", "2 fees remain") is marked
  "Unverified row reference (rule AS)", unless the case cites the list's
  starting state as empty (``fixture_facts`` kind ``list_start``, fact
  "empty", with ``file:line``) or an earlier step clears the list.
* **Test data vs validation** — a literal value (quoted, or the bare
  one-letter names of "A $10, B $20") shorter than the field's minimum length,
  longer than its maximum, or outside its numeric range is marked "Test data
  breaks validation (rule AS)". Limits come from the case's ``fixture_facts``
  (kind ``validation``) or from "at least N characters" messages in the files
  read for this plan. A one-character value with no known limit is marked as
  unchecked. Cases whose Expected is the validation error are left alone.
* **Conditional sections** — a step or precondition gated on a section being
  shown ("if the Additional details section is shown") needs a
  ``render_condition`` fact citing ``file:line``. One whose condition does not
  hold for the screens in scope makes the case "Not applicable (rule AS)";
  one that was not checked is marked "Unverified section (rule AS)", naming
  the render condition when the files read for this plan show it.

Marks are in place (like rules AN and AQ): the step or Expected is prefixed,
``expected_verified`` goes false for a marked Expected, and the case and the
re-check report record why, so the grounding re-read and quarantine see it.
Nothing is reordered or dropped here.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

CASE_SECTIONS = ("happy_path", "edge_cases", "integration_tests", "security_negative_tests", "needs_spec_cases")
#: Surfaces where "row" means something other than a list a user edits on screen.
_SKIPPED_SURFACES = frozenset({"backend_http", "cli"})

ROW_MARKER = ("Unverified row reference (rule AS) — {why}; refer to rows by name or as "
              "\"the row you added\" / \"the last row\":")
COUNT_MARKER = ("Unverified count (rule AS) — {why}; assert the rows by name relative to the "
                "starting list, not an absolute count or index:")
DATA_MARKER = "Test data breaks validation (rule AS) — {why}:"
DATA_UNCHECKED_MARKER = ("Test data not checked against validation (rule AS) — {why}; use a realistic "
                         "value (a multi-word name, a typical amount):")
SECTION_NA_MARKER = "Not applicable (rule AS) — {why}:"
SECTION_UNVERIFIED_MARKER = "Unverified section (rule AS) — {why}:"
_AR_MARKED_RE = re.compile(r"\(rule AS\)")

_NUM_WORDS = {"zero": 0, "no": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
              "seven": 7, "eight": 8, "nine": 9, "ten": 10, "a single": 1, "single": 1}
_ORDINALS = r"first|second|third|fourth|fifth|1st|2nd|3rd|4th|5th"
_ITEM = (r"(?:rows?|line[- ]items?|items?|entr(?:y|ies)|fees?|contacts?|recipients?|signers?|"
         r"lines?|documents?|attachments?|records?)")
#: A quoted literal. An apostrophe inside a word ("the app's inputs") opens nothing.
_QUOTED_SPAN_RE = re.compile(r"(?<!\w)'[^'\n]*'(?!\w)|\"[^\"\n]*\"|“[^”\n]*”|(?<!\w)‘[^’\n]*’(?!\w)")

#: "row 0", "row #2", "row index 1", "fee 3" (but not "fee 3 characters").
_INDEX_RE = re.compile(
    r"\b(?:row|line[- ]item|item|entry|fee)\s*(?:#|no\.?\s*|number\s+|index\s+)?(\d+)\b"
    r"(?!\s*(?:characters?|chars?|digits?|%|px|\$|dollars?))", re.I)
#: "index 2", "at index 0".
_BARE_INDEX_RE = re.compile(r"\bindex\s+(\d+)\b", re.I)
#: Test ids that carry a list position: calc-line-item-name-2, fee-row-0.
_TESTID_INDEX_RE = re.compile(r"\b[\w-]*(?:item|row|fee|entry)[\w-]*?-(\d+)\b", re.I)
#: "the first fee", "second row" — but not "the first fee you added".
_ORD_ITEM = r"(?:rows?|line[- ]items?|items?|entr(?:y|ies)|fees?)"
_ORDINAL_RE = re.compile(
    rf"\b(?:the\s+)?(?:{_ORDINALS})\s+(?:{_ORD_ITEM})\b(?!\s+(?:you|that\s+you|just)\s+(?:added|created|entered))",
    re.I)
#: "no row 1 remains", "row 2 is gone".
_NO_ROW_RE = re.compile(r"\bno\s+(?:row|item|entry|fee|line[- ]item)\s*#?\d+\b", re.I)
_COUNT_WORD = r"(?:\d+|" + "|".join(k for k in _NUM_WORDS if k not in ("no",)) + r")"
#: "2 fees remain", "only one row is shown", "the list shows three items", "exactly 2 rows".
_COUNT_RE = re.compile(
    rf"\b(?:only|exactly|just)\s+{_COUNT_WORD}\s+{_ITEM}\b"
    rf"|\b{_COUNT_WORD}\s+{_ITEM}\s+(?:remains?|are\s+(?:left|shown|listed|visible|displayed)|"
    rf"is\s+(?:left|shown|listed|visible|displayed)|left\b|in\s+(?:the|total)\b|total\b)"
    rf"|\b(?:list|section|table)\s+(?:now\s+)?(?:shows|has|contains|lists)\s+{_COUNT_WORD}\s+{_ITEM}\b",
    re.I)
#: A step that adds to or removes from a list: only such cases depend on its starting rows.
_EDIT_RE = re.compile(
    rf"\b(?:add(?:s|ed|ing)?|remov(?:e[sd]?|ing)|delet(?:e[sd]?|ing)|insert(?:s|ed)?|duplicat(?:e[sd]?|ing)|"
    rf"append(?:s|ed)?)\b[^.;]{{0,40}}?\b(?:{_ITEM})\b"
    r"|\b[\w-]*(?:add|remove|delete)[\w-]*?-(?:button|\d+)\b|\badd\s+button\b|[⊖⊕]|\+\s*Add\b|\bAdd\s+(?:\d+|one|two|three|another|a|an)\s+\w",
    re.I)
#: A step that fixes the starting count itself.
_CLEAR_RE = re.compile(
    r"\b(?:remove|delete|clear)\s+(?:all|every|each|any(?:\s+existing)?)\b|\bclear\s+(?:the|this)\s+list\b"
    r"|\bempty\s+the\s+list\b|\buntil\s+(?:the\s+list\s+is\s+empty|no\s+\w+\s+(?:remain|are\s+left))"
    r"|\bstart(?:ing)?\s+(?:with|from)\s+an?\s+empty\b",
    re.I)

#: name 'X', named "X", enter 'X', title: 'X'.
_FIELD_LITERAL_RE = re.compile(
    r"\b(?P<field>[A-Za-z][\w ]{0,30}?)?\s*(?:name[sd]?|title|label|called|enter(?:s|ed)?|type[sd]?|fill(?:s|ed)?"
    r"(?:\s+in)?|value|=|:)\s*(?:of\s+|as\s+|with\s+)?['\"“‘](?P<val>[^'\"”’\n]{0,60})['\"”’]",
    re.I)
#: "A $10, B $20" — one-letter names given with an amount.
_LETTER_AMOUNT_RE = re.compile(r"(?<![\w$'\"])(?P<val>[A-Z])\s*(?:[:=(,]\s*)?\$\s?\d")
#: "amount 100", "$325".
_AMOUNT_RE = re.compile(r"(?:\b(?:amount|price|cost|value|fee)\s*(?:of\s+)?\$?\s*|\$\s?)(-?\d[\d,]*(?:\.\d+)?)\b", re.I)
_NAME_CTX_RE = re.compile(r"\b(?:name[sd]?|title|label|called)\b", re.I)
_EXPECTS_ERROR_RE = re.compile(
    r"\b(?:error|invalid|at\s+least|too\s+(?:short|long)|required|must\s+be|reject\w*|not\s+allowed|"
    r"highlight\w*|cannot\s+(?:save|continue)|blocked|disabled|validation)\b", re.I)
_VALIDATION_TITLE_RE = re.compile(r"\b(?:validat\w*|boundary|invalid|min(?:imum)?\s+length|too\s+short)\b", re.I)

_MIN_LEN_RE = re.compile(r"(?:min(?:imum)?(?:[\s_-]*length)?|minLength|at\s+least|\.min\()\s*[:=(]?\s*(\d+)", re.I)
_MAX_LEN_RE = re.compile(r"(?:max(?:imum)?(?:[\s_-]*length)?|maxLength|at\s+most|no\s+more\s+than|\.max\()"
                         r"\s*[:=(]?\s*(\d+)", re.I)
_RANGE_RE = re.compile(r"(?:between|from)\s+\$?(-?\d[\d,]*(?:\.\d+)?)\s+(?:and|to)\s+\$?(-?\d[\d,]*(?:\.\d+)?)", re.I)
_CHARS_RE = re.compile(r"\bcharacters?\b|\bchars?\b|\blength\b|minLength|maxLength", re.I)
#: A validation message in code: "Fee name must be at least 2 characters".
_CODE_MIN_MSG_RE = re.compile(
    r"['\"`](?P<msg>[^'\"`\n]{0,80}?at\s+least\s+(?P<n>\d+)\s+characters?[^'\"`\n]{0,40})['\"`]", re.I)

#: "if the X section is shown", "when X is visible", "(if present)".
_COND_SECTION_RE = re.compile(
    r"\bif\s+(?:the\s+|an?\s+|any\s+)?[\"'“‘]?(?P<label>[^.;\"'”’\n]{3,80}?)[\"'”’]?\s*"
    r"(?P<kind>section|panel|area|block|details|accordion|group|list)?\s*(?:is|are)\s+"
    r"(?:shown|visible|present|displayed|rendered|available|expanded|there)\b",
    re.I)
_SECTION_WORDS_RE = re.compile(r"\b(?:section|panel|area|block|details|accordion|group|list)\b", re.I)
_FILE_LINE_RE = re.compile(r"[\w./()\[\]@+-]+\.\w+:\d+")
_FALSE_RE = re.compile(r"^\s*(?:false|no|never|not\s+in\s+scope|does\s+not\s+hold)\b", re.I)
_TRUE_RE = re.compile(r"^\s*(?:true|yes|always|holds)\b", re.I)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def _cases(test_plan: Any) -> Iterable[tuple[str, int, dict]]:
    for section in CASE_SECTIONS:
        for i, case in enumerate(getattr(test_plan, section, None) or []):
            if isinstance(case, dict):
                yield section, i, case


def _in_scope(case: dict) -> bool:
    return case.get("surface") not in _SKIPPED_SURFACES and not case.get("covered_by_unit_test")


def _unquoted(text: str) -> str:
    """The text with quoted literals blanked, so a fee named 'Row 2' is not an index."""
    return _QUOTED_SPAN_RE.sub(lambda m: " " * len(m.group(0)), text)


def _facts(case: dict, kind: str) -> list[dict]:
    return [f for f in case.get("fixture_facts") or []
            if isinstance(f, dict) and (f.get("kind") or "").strip().lower() == kind]


def _cites(f: dict) -> bool:
    return bool(_FILE_LINE_RE.search(str(f.get("source") or "")))


def _prefix(text: str, marker: str) -> str:
    return f"{marker} {(text or '').strip()}".strip()


def _num(s: str) -> float | None:
    try:
        return float(s.replace(",", ""))
    except (TypeError, ValueError):
        return None


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{3,}", (text or "").lower())
            if w not in {"the", "and", "for", "field", "input", "value", "list", "row", "rows", "must",
                         "least", "most", "characters", "character", "than", "more", "with"}}


# ---------------------------------------------------------------------------
# 1–2. Absolute row indexes and counts
# ---------------------------------------------------------------------------

def row_references(text: object) -> list[str]:
    """The absolute row indexes/ordinals one step names, as written."""
    if not isinstance(text, str) or _AR_MARKED_RE.search(text):
        return []
    plain = _unquoted(text)
    hits = [m.group(0) for r in (_INDEX_RE, _BARE_INDEX_RE, _ORDINAL_RE) for m in r.finditer(plain)]
    hits += [m.group(0) for m in _TESTID_INDEX_RE.finditer(text)]
    return hits


def count_assertions(text: object) -> list[str]:
    """Absolute counts or index absences an Expected asserts."""
    if not isinstance(text, str) or _AR_MARKED_RE.search(text):
        return []
    plain = _unquoted(text)
    hits = [m.group(0) for m in _NO_ROW_RE.finditer(plain)] + [m.group(0) for m in _COUNT_RE.finditer(plain)]
    hits += row_references(text)
    return hits


def _start_is_fixed(case: dict, before_step: int | None = None) -> str | None:
    """Why absolute positions are safe in this case, or None."""
    for f in _facts(case, "list_start"):
        if _cites(f) and re.match(r"^\s*(?:empty|\[\]|0\b|none\b|no\s+(?:rows|items))", str(f.get("fact") or ""), re.I):
            return f"starts empty ({f.get('source')})"
    steps = case.get("steps") or []
    limit = len(steps) if before_step is None else before_step - 1
    for s in steps[:max(limit, 0)]:
        if isinstance(s, str) and _CLEAR_RE.search(s):
            return "an earlier step clears the list"
    return None


def _start_why(case: dict) -> str:
    prefilled = [f for f in _facts(case, "list_start")
                 if re.search(r"prefill|pre-fill|default|seed|existing|non-?empty|already", str(f.get("fact") or ""), re.I)]
    if prefilled:
        f = prefilled[0]
        src = f" ({f.get('source')})" if f.get("source") else ""
        return f"the list starts with {f.get('fact')}{src}"
    return "the list's starting rows were not checked (it may hold account or brokerage defaults)"


def edits_a_list(case: dict) -> bool:
    return any(isinstance(s, str) and _EDIT_RE.search(_unquoted(s)) for s in case.get("steps") or [])


def check_row_references(case: dict) -> list[str]:
    """Mark absolute row references in steps and absolute counts in Expected. Returns reasons.

    Only in cases that add to or remove from a list: a read-only list (search
    results, a log, a capped "10 most recent") is out of this rule's scope."""
    reasons: list[str] = []
    if not edits_a_list(case):
        return reasons
    steps = case.get("steps") or []
    why = _start_why(case)
    flagged_steps = []
    for n, s in enumerate(steps, 1):
        refs = row_references(s)
        if not refs or _start_is_fixed(case, n):
            continue
        steps[n - 1] = _prefix(s, ROW_MARKER.format(why=why))
        flagged_steps.append((n, refs))
    for n, refs in flagged_steps:
        reasons.append(f"step {n} names list rows by position ({', '.join(dict.fromkeys(refs))}); {why}")
    for field in ("expected", "how_to_verify"):
        text = case.get(field)
        hits = count_assertions(text)
        if not hits or _start_is_fixed(case):
            continue
        case[field] = _prefix(text, COUNT_MARKER.format(why=why))
        if field == "expected":
            case["expected_verified"] = False
        reasons.append(f"{field.replace('_', ' ')} asserts absolute positions/counts "
                       f"({', '.join(dict.fromkeys(hits))}); {why}")
    return reasons


# ---------------------------------------------------------------------------
# 3. Literal test data vs the field's validation
# ---------------------------------------------------------------------------

def _limits_from_facts(case: dict) -> list[dict]:
    out = []
    for f in _facts(case, "validation"):
        fact = str(f.get("fact") or "")
        lim = {"target": str(f.get("target") or ""), "source": str(f.get("source") or ""), "fact": fact}
        if _CHARS_RE.search(fact) or re.search(r"\.min\(|\.max\(", fact):
            m = _MIN_LEN_RE.search(fact)
            if m:
                lim["min_len"] = int(m.group(1))
            m = _MAX_LEN_RE.search(fact)
            if m:
                lim["max_len"] = int(m.group(1))
        m = _RANGE_RE.search(fact)
        if m:
            lim["min_num"], lim["max_num"] = _num(m.group(1)), _num(m.group(2))
        if len(lim) > 3:
            out.append(lim)
    return out


def _limits_from_code(index) -> list[dict]:
    """"at least N characters" messages in the files read for this plan."""
    files = getattr(index, "files", None)
    if not isinstance(files, dict):
        return []
    out = []
    for src in files.values():
        text = getattr(src, "text", "") or ""
        for m in _CODE_MIN_MSG_RE.finditer(text):
            line = text.count("\n", 0, m.start()) + 1
            out.append({"target": m.group("msg"), "min_len": int(m.group("n")),
                        "source": f"{getattr(src, 'path', '?')}:{line}", "fact": m.group("msg"), "from_code": True})
    return out


def _literals(text: str) -> list[tuple[str, str]]:
    """(value, context before it) for each literal a step types."""
    out = []
    for m in _FIELD_LITERAL_RE.finditer(text):
        out.append((m.group("val"), text[max(0, m.start() - 60):m.start("val")]))
    for m in _LETTER_AMOUNT_RE.finditer(_unquoted(text)):
        out.append((m.group("val"), text[max(0, m.start() - 60):m.start()] + " name"))
    return out


def _applies(lim: dict, context: str) -> bool:
    target = _words(lim["target"])
    if not target:
        return True
    ctx = _words(context)
    return bool(target & ctx)


def check_test_values(case: dict, code_limits: list[dict]) -> list[str]:
    """Mark steps/test data whose literal values break the field's validation. Returns reasons."""
    expected = case.get("expected") or ""
    if _EXPECTS_ERROR_RE.search(expected) and (
            _VALIDATION_TITLE_RE.search(case.get("title") or "")
            or (case.get("category") or "").lower() in {"boundary", "validation", "input_validation", "error_handling"}
            or _EXPECTS_ERROR_RE.search(case.get("title") or "")):
        return []  # The error is what this case tests.
    limits = _limits_from_facts(case)
    reasons: list[str] = []
    places: list[tuple[str, int | None]] = [("steps", n) for n in range(len(case.get("steps") or []))]
    places.append(("test_data", None))
    for field, n in places:
        text = case["steps"][n] if field == "steps" else case.get("test_data")
        if not isinstance(text, str) or not text.strip() or _AR_MARKED_RE.search(text):
            continue
        broken, unchecked = [], []
        for value, ctx in _literals(text):
            got = _violation(value, ctx, limits) or _violation(value, ctx, code_limits, from_code=True)
            if got:
                broken.append(got)
            elif (len(value.strip()) == 1 and value.strip().isalpha() and _NAME_CTX_RE.search(ctx[-40:])
                  and not any(_applies(lim, ctx) and "min_len" in lim for lim in limits + code_limits)):
                unchecked.append(f"'{value}' is one character")
        for m in _AMOUNT_RE.finditer(_unquoted(text)):
            v = _num(m.group(1))
            ctx = text[max(0, m.start() - 60):m.end()]
            for lim in limits:
                if "min_num" in lim and v is not None and _applies(lim, ctx) and (
                        (lim["min_num"] is not None and v < lim["min_num"])
                        or (lim["max_num"] is not None and v > lim["max_num"])):
                    broken.append(f"{m.group(1)} is outside {lim['target'] or 'the field'}'s range "
                                  f"{lim['fact']} ({lim['source'] or 'source not cited'})")
        if not broken and not unchecked:
            continue
        broken = list(dict.fromkeys(broken))
        marker = (DATA_MARKER.format(why="; ".join(broken)) if broken
                  else DATA_UNCHECKED_MARKER.format(why="; ".join(dict.fromkeys(unchecked)) +
                                                    " and the field's validation was not checked"))
        new = _prefix(text, marker)
        if field == "steps":
            case["steps"][n] = new
            where = f"step {n + 1}"
        else:
            case["test_data"] = new
            where = "test data"
        reasons.append(f"{where}: " + ("; ".join(broken) if broken else
                                       "; ".join(dict.fromkeys(unchecked)) + ", validation not checked"))
    return reasons


def _violation(value: str, ctx: str, limits: list[dict], *, from_code: bool = False) -> str | None:
    v = value.strip()
    for lim in limits:
        if not _applies(lim, ctx):
            continue
        src = lim["source"] or "source not cited"
        if "min_len" in lim and len(v) < lim["min_len"]:
            what = f"\"{lim['fact']}\"" if from_code else f"{lim['target'] or 'the field'} needs at least {lim['min_len']} characters"
            return f"'{v}' is shorter than the minimum ({what}, {src})"
        if "max_len" in lim and len(v) > lim["max_len"]:
            return f"'{v[:20]}…' is longer than {lim['target'] or 'the field'}'s maximum of {lim['max_len']} ({src})"
    return None


# ---------------------------------------------------------------------------
# 4. Sections gated on a render condition
# ---------------------------------------------------------------------------

def conditional_sections(case: dict) -> list[tuple[str, int | None, str]]:
    """(field, step index or None, section label) for each "if X is shown" gate."""
    out = []
    places = [("preconditions", None), ("title", None)]
    places += [("steps", i) for i in range(len(case.get("steps") or []))]
    for field, i in places:
        text = case["steps"][i] if field == "steps" else case.get(field)
        if not isinstance(text, str) or _AR_MARKED_RE.search(text):
            continue
        for m in _COND_SECTION_RE.finditer(text):
            label = m.group("label").strip()
            if m.group("kind") or _SECTION_WORDS_RE.search(label):
                out.append((field, i, label))
    return out


def find_render_condition(index, label: str) -> tuple[str, str] | None:
    """(file:line, condition) of the conditional render that wraps ``label`` in the files read."""
    files = getattr(index, "files", None)
    if not isinstance(files, dict) or not label:
        return None
    needle = re.sub(r"\s+", " ", label.strip().strip("\"'“”")).lower()
    for src in files.values():
        lines = (getattr(src, "text", "") or "").splitlines()
        for n, line in enumerate(lines):
            if needle not in re.sub(r"\s+", " ", line).lower():
                continue
            for k in range(n, max(-1, n - 12), -1):
                m = (re.search(r"\{\s*([^{}]+?)\s*&&\s*(?:\(|<|$)", lines[k])
                     or re.search(r"\bif\s*\(([^)]+)\)", lines[k])
                     or re.search(r"\{\s*([^{}?]+?)\s*\?\s*(?:\(|<|$)", lines[k]))
                if m:
                    return f"{getattr(src, 'path', '?')}:{k + 1}", m.group(1).strip()
    return None


def check_conditional_sections(case: dict, index=None) -> tuple[list[str], bool]:
    """Mark section-gated steps; returns (reasons, case is not applicable)."""
    gates = conditional_sections(case)
    if not gates:
        return [], False
    reasons: list[str] = []
    facts = _facts(case, "render_condition")
    not_applicable = False
    for field, i, label in gates:
        fact = next((f for f in facts if _cites(f) and (_words(label) & _words(str(f.get("target") or ""))
                                                         or not f.get("target"))), None)
        holds = str((fact or {}).get("holds_in_scope") or "")
        if fact and _TRUE_RE.match(holds):
            continue
        if fact and _FALSE_RE.match(holds):
            why = (f"\"{label}\" renders only when {fact.get('fact') or 'its condition holds'} "
                   f"({fact.get('source')}), which does not hold for the screens in scope")
            not_applicable = True
        else:
            found = find_render_condition(index, label)
            if found:
                why = (f"\"{label}\" renders only when `{found[1]}` ({found[0]}); check that it holds for the "
                       "screens in scope before running this")
            else:
                why = f"the render condition of \"{label}\" was not checked in the code"
        if not_applicable and fact and _FALSE_RE.match(holds):
            case["expected"] = _prefix(case.get("expected") or "", SECTION_NA_MARKER.format(why=why))
            case["expected_verified"] = False
            case["not_applicable"] = why
        elif field == "steps":
            case["steps"][i] = _prefix(case["steps"][i], SECTION_UNVERIFIED_MARKER.format(why=why))
        else:
            case[field] = _prefix(case.get(field) or "", SECTION_UNVERIFIED_MARKER.format(why=why))
        reasons.append(why)
        if not_applicable:
            break
    return reasons, not_applicable


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def check_fixture_state(test_plan: Any, report: dict, index=None) -> int:
    """Rule AS, before save: marks in place. Returns the number of cases marked."""
    from .plan_recheck import _record

    code_limits = _limits_from_code(index)
    n = 0
    for section, _, case in _cases(test_plan):
        if not _in_scope(case):
            continue
        reasons, na = check_conditional_sections(case, index)
        if not na:
            reasons += check_row_references(case)
            reasons += check_test_values(case, code_limits)
        if not reasons:
            continue
        n += 1
        for r in reasons:
            _record(report, case, section, "AS", "marked", r[:300], claim="fixture state")
    return n
