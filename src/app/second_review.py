"""Rule AU: a second, different model reviews the finished plan.

Every other check in the pipeline is either code or the generator's own model
grading its own work. A model that wrote "the button says Sign In Person" will
usually agree with itself when asked again. This pass hands the plan, and the
exact sources the generator was given (ticket, ACs, diffs, read files,
images), to a different model (``settings.second_review_model``) and asks for
four kinds of problem only:

* ``unsupported_claim`` — the case asserts something no source states;
* ``wrong_step`` — a step or command a tester cannot perform as written;
* ``contradicts_code`` — the expected result disagrees with the code shown;
* ``missed_ac`` — an acceptance criterion no case tests.

It runs right after generation, before the critic chain, so whatever it
changes is checked by every critic, re-check and re-read that follows — the
existing rewrite path, not a new one. What it finds is applied here:

* a finding with a fix the sources support is applied in place (the old text
  is kept on the case and in its grounding notes), or, for a missed AC, a new
  case is appended;
* everything else — no fix, an unknown case id, a case QA already passed — is
  marked on the case (Expected prefixed, ``grounding_downgrades`` entry) or,
  with no case to carry it, listed in ``source_provenance.plan_recheck``.

Nothing the reviewer reports is dropped silently, and a review that could not
run is listed in ``critics_unavailable`` rather than read as a clean one.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

RULE = "AU"
KINDS = ("unsupported_claim", "wrong_step", "contradicts_code", "missed_ac")
REVIEW_SECTIONS = ("happy_path", "edge_cases", "integration_tests", "security_negative_tests")
NEW_CASE_SECTIONS = ("happy_path", "edge_cases", "integration_tests")
MAX_FINDINGS = 15
MARKER = "Disputed by a second review (rule AU): {problem} —"
_MARKER_TAG = "(rule AU)"
_KIND_LABEL = {
    "unsupported_claim": "claim no source supports",
    "wrong_step": "step a tester cannot perform as written",
    "contradicts_code": "expected result contradicts the code",
    "missed_ac": "acceptance criterion no case tests",
}
_FILE_LINE_RE = re.compile(r"[\w./-]+\.[A-Za-z]{1,6}:\d+")
# Case fields the reviewer sees. The rest (rule metadata) is the generator's
# bookkeeping; leaving it out keeps the review lean.
_SHOWN_FIELDS = ("title", "preconditions", "steps", "expected", "test_data", "covers_acs",
                 "surface", "credentials", "expected_verified", "expected_source", "how_to_verify")

REVIEW_SYSTEM_PROMPT = """You are an independent second reviewer of a manual QA test plan that another model wrote. You are given exactly the sources that model was given — the ticket, its acceptance criteria, comments, pull-request diffs, files read from the repositories, and any images — followed by the plan it produced. A tester will run this plan as written, so find the problems that would mislead or block them.

Report only these four kinds of problem:
- unsupported_claim: a case states a label, message, value, limit, rule or behaviour that nothing in the sources states. The plan inventing a detail is the problem, even when it is plausible.
- wrong_step: a step or command a tester cannot perform as written — a control, screen, route, endpoint, CLI command, flag or field that the sources show differently or that does not exist, a wrong order, or a required setup the steps leave out.
- contradicts_code: the expected result disagrees with what the code shown actually does.
- missed_ac: an acceptance criterion that no case tests, or a part of a compound criterion that no case tests.

How to report:
- Quote the evidence verbatim from the sources and say where it is: the file path and line when shown, the AC id, or the comment. A finding without evidence from the sources is not a finding.
- Sources that say nothing about a claim do not contradict it. Report that as unsupported_claim, never contradicts_code.
- A case that already marks its expected result as an assumption (expected_verified false) is only a finding when the sources contradict it.
- Leave out style, wording, priority, test design preferences, extra cases you would like, and anything outside the four kinds.
- Give a fix only when the sources show what is correct: for a case, the complete corrected steps and/or expected result, written for a tester; for missed_ac, one new case. When the correct version cannot be read from the sources, leave the fix out and the finding is shown to the tester as is.
- At most 15 findings, most serious first. An empty list is a good answer for a sound plan.

Call the report_plan_review tool once with your findings."""

_FIX_SCHEMA = {
    "type": "object",
    "description": "Complete replacements, only where the sources show what is correct. Omit a field to keep it.",
    "properties": {
        "steps": {"type": "array", "items": {"type": "string"}},
        "expected": {"type": "string"},
        "expected_source": {"type": "string",
                            "description": "The <file>:<line> the corrected expected result is read from."},
    },
}
_NEW_CASE_SCHEMA = {
    "type": "object",
    "description": "missed_ac only: one case that tests the criterion, in the plan's case shape.",
    "properties": {
        "section": {"type": "string", "enum": list(NEW_CASE_SECTIONS)},
        "title": {"type": "string"},
        "preconditions": {"type": "string"},
        "steps": {"type": "array", "items": {"type": "string"}},
        "expected": {"type": "string"},
        "test_data": {"type": "string"},
        "covers_acs": {"type": "array", "items": {"type": "string"}},
        "surface": {"type": "string"},
        "credentials": {"type": "string"},
        "how_to_verify": {"type": "string"},
        "expected_source": {"type": "string"},
    },
    "required": ["title", "steps", "expected", "covers_acs"],
}
REPORT_PLAN_REVIEW_TOOL = {
    "name": "report_plan_review",
    "description": "Report the problems found in the test plan (an empty list when there are none).",
    "input_schema": {
        "type": "object",
        "properties": {
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "kind": {"type": "string", "enum": list(KINDS)},
                        "case_id": {"type": "string",
                                    "description": "The plan's case id, e.g. 'edge_cases:2'. Empty for missed_ac."},
                        "ac_id": {"type": "string", "description": "missed_ac: the criterion's id as the sources give it."},
                        "problem": {"type": "string", "description": "One or two sentences a tester understands."},
                        "evidence": {"type": "string",
                                     "description": "Verbatim quote from the sources, and where it is."},
                        "fix": _FIX_SCHEMA,
                        "new_case": _NEW_CASE_SCHEMA,
                    },
                    "required": ["kind", "problem", "evidence"],
                },
            },
        },
        "required": ["findings"],
    },
}


# ---- input -----------------------------------------------------------------

def _review_index(test_plan: Any) -> dict[str, tuple[str, int, dict]]:
    index: dict[str, tuple[str, int, dict]] = {}
    for section in REVIEW_SECTIONS:
        for i, case in enumerate(getattr(test_plan, section, None) or []):
            if isinstance(case, dict):
                index[f"{section}:{i}"] = (section, i, case)
    return index


def render_plan(test_plan: Any) -> str:
    """The plan as the reviewer sees it: one JSON object per case, keyed by id."""
    cases = []
    for case_id, (_, _, case) in _review_index(test_plan).items():
        shown = {k: case[k] for k in _SHOWN_FIELDS if case.get(k) not in (None, "", [])}
        cases.append({"id": case_id, **shown})
    return json.dumps({"cases": cases}, ensure_ascii=False, indent=1)


def build_review_content(source_content: list, plan_text: str) -> list[dict]:
    """The generator's own content blocks, then the plan under review."""
    blocks = [b for b in (source_content or []) if isinstance(b, dict)]
    return [
        *blocks[:-1],
        {"type": "text", "text": "=== SOURCES THE PLAN WAS WRITTEN FROM ===\n\n"
                                 + str((blocks[-1] if blocks else {}).get("text") or "")},
        {"type": "text", "text": "=== THE PLAN UNDER REVIEW ===\n\n" + plan_text
                                 + "\n\nReview the plan against the sources above and call report_plan_review."},
    ]


# ---- output ----------------------------------------------------------------

def _text(v: Any) -> str:
    return v.strip() if isinstance(v, str) else ""


def _steps(v: Any) -> list[str]:
    return [s.strip() for s in v if isinstance(s, str) and s.strip()] if isinstance(v, list) else []


def parse_review(raw: Any) -> list[dict]:
    """Validated findings. A malformed entry is dropped here only when it has
    no kind or no problem — there is nothing to show a tester for it."""
    findings = (raw or {}).get("findings") if isinstance(raw, dict) else None
    out: list[dict] = []
    for f in findings if isinstance(findings, list) else []:
        if not isinstance(f, dict) or f.get("kind") not in KINDS or not _text(f.get("problem")):
            continue
        item = {"kind": f["kind"], "case_id": _text(f.get("case_id")), "ac_id": _text(f.get("ac_id")),
                "problem": _text(f["problem"]), "evidence": _text(f.get("evidence"))}
        fix = f.get("fix") if isinstance(f.get("fix"), dict) else {}
        fix = {"steps": _steps(fix.get("steps")), "expected": _text(fix.get("expected")),
               "expected_source": _text(fix.get("expected_source"))}
        if fix["steps"] or fix["expected"]:
            item["fix"] = fix
        nc = f.get("new_case") if isinstance(f.get("new_case"), dict) else None
        if nc and _text(nc.get("title")) and _steps(nc.get("steps")) and _text(nc.get("expected")):
            item["new_case"] = nc
        out.append(item)
        if len(out) >= MAX_FINDINGS:
            break
    return out


# ---- apply -----------------------------------------------------------------

def _record(report: dict, *, section: str, title: str, action: str, reason: str) -> None:
    report.setdefault("findings", []).append(
        {"section": section, "title": (title or "")[:140], "rule": RULE, "action": action, "reason": reason})


def _reason(f: dict) -> str:
    why = f"{_KIND_LABEL[f['kind']]}: {f['problem']}"
    return f"{why} (evidence: {f['evidence'][:300]})" if f["evidence"] else why


def _note(case: dict, claim: str, f: dict, original: str | None = None) -> None:
    entry = {"claim": f"rule {RULE}: {claim}"[:200], "reason": _reason(f)[:400]}
    if original is not None:
        entry["original"] = original
    case.setdefault("grounding_downgrades", []).append(entry)


def _mark(case: dict, f: dict) -> None:
    exp = case.get("expected") or ""
    if _MARKER_TAG not in exp:
        case["expected"] = f"{MARKER.format(problem=f['problem'][:300])} {exp}".strip()
    if f["kind"] in ("unsupported_claim", "contradicts_code"):
        case["expected_verified"] = False
    _note(case, f"disputed — {_KIND_LABEL[f['kind']]}", f)


def _apply_fix(case: dict, f: dict, model: str) -> None:
    fix = f["fix"]
    original = {"steps": list(case.get("steps") or []), "expected": case.get("expected") or ""}
    if fix["steps"]:
        case["steps"] = fix["steps"]
        _note(case, "replaced Steps", f, original=" | ".join(original["steps"])[:600])
    if fix["expected"]:
        case["expected"] = fix["expected"]
        verified = bool(_FILE_LINE_RE.search(fix["expected_source"]))
        case["expected_verified"] = verified
        if verified:
            case["expected_source"] = fix["expected_source"]
        _note(case, "replaced Expected", f, original=original["expected"][:600])
    case["second_review"] = {"kind": f["kind"], "problem": f["problem"], "evidence": f["evidence"],
                             "model": model, "original": original}


def _new_case(f: dict, model: str) -> tuple[str, dict]:
    nc = f["new_case"]
    source = _text(nc.get("expected_source"))
    case = {
        "title": _text(nc["title"]),
        "priority": "medium",
        "preconditions": _text(nc.get("preconditions")),
        "steps": _steps(nc["steps"]),
        "expected": _text(nc["expected"]),
        "test_data": _text(nc.get("test_data")),
        "covers_acs": _steps(nc.get("covers_acs")) or ([f["ac_id"]] if f["ac_id"] else []),
        "surface": _text(nc.get("surface")) or "manual_only",
        "credentials": _text(nc.get("credentials")),
        "how_to_verify": _text(nc.get("how_to_verify")),
        "expected_verified": bool(_FILE_LINE_RE.search(source)),
        "expected_source": source,
        "second_review": {"kind": "missed_ac", "problem": f["problem"], "evidence": f["evidence"],
                          "model": model, "added": True},
    }
    section = nc.get("section") if nc.get("section") in NEW_CASE_SECTIONS else "happy_path"
    return section, case


def apply_review(test_plan: Any, findings: list[dict], report: dict, *,
                 protected_titles: frozenset[str] = frozenset(), model: str = "") -> dict:
    """Apply each finding: fix it, add the missing case, or mark it. Returns counts."""
    from .case_disposition import _protected

    index = _review_index(test_plan)  # ids as the reviewer saw them, before any append
    counts = {"fixed": 0, "added": 0, "marked": 0, "unplaced": 0}
    for f in findings:
        if f["kind"] == "missed_ac":
            if "new_case" in f:
                section, case = _new_case(f, model)
                items = getattr(test_plan, section, None)
                if items is None:
                    items = []
                    setattr(test_plan, section, items)
                items.append(case)
                _note(case, "added for a criterion no case tested", f)
                _record(report, section=section, title=case["title"], action="fixed",
                        reason=f"added a case for {f['ac_id'] or 'an acceptance criterion'}: {_reason(f)}")
                counts["added"] += 1
            else:
                _record(report, section="acceptance criteria", title=f["ac_id"] or "an acceptance criterion",
                        action="marked", reason=_reason(f))
                counts["unplaced"] += 1
            continue
        hit = index.get(f["case_id"])
        if hit is None:
            _record(report, section="plan", title=f["case_id"] or "a case", action="marked",
                    reason=f"{_reason(f)} — the review named no case in this plan, so nothing was changed")
            counts["unplaced"] += 1
            continue
        section, _, case = hit
        if "fix" in f and not _protected(case, protected_titles):
            _apply_fix(case, f, model)
            _record(report, section=section, title=case.get("title") or "", action="fixed",
                    reason=f"rewritten from the sources: {_reason(f)}")
            counts["fixed"] += 1
        else:
            _mark(case, f)
            why = "QA already passed this case, so it was not rewritten" if "fix" in f else \
                "the sources do not show the correct version, so it is marked for the tester"
            _record(report, section=section, title=case.get("title") or "", action="marked",
                    reason=f"{_reason(f)} — {why}")
            counts["marked"] += 1
    return counts


async def run_second_review(llm: Any, test_plan: Any, provenance: dict, *,
                            protected_titles: frozenset[str] = frozenset(), label: str = "") -> None:
    """Rule AU. Records ``provenance["second_review"]``; a review that could not
    run goes to ``critics_unavailable``, never reads as a clean one."""
    from .config import settings

    if not settings.second_review_enabled:
        return
    summary: dict[str, Any] = {"model": settings.second_review_model}
    provenance["second_review"] = summary
    gap = None
    review = getattr(llm, "review_test_plan", None)
    if review is None:
        gap = "this LLM provider has no second-model review"
    elif not getattr(test_plan, "source_content", None):
        gap = "the generator's sources were not kept"
    elif settings.second_review_model == getattr(llm, "model", None):
        gap = "SECOND_REVIEW_MODEL is the generator's own model"
    if gap is None:
        try:
            result = await review(test_plan.source_content, render_plan(test_plan))
        except Exception as e:  # noqa: BLE001 — any failure is a review that did not happen
            logger.warning("second review for %s failed", label, exc_info=True)
            gap = str(e)[:200] or type(e).__name__
        else:
            summary["model"] = result.get("model") or summary["model"]
            findings = result.get("findings") or []
            report = provenance.setdefault("plan_recheck", {})
            summary.update(apply_review(test_plan, findings, report,
                                        protected_titles=protected_titles, model=summary["model"]))
            summary["findings"] = len(findings)
            summary["by_kind"] = {k: n for k in KINDS if (n := sum(f["kind"] == k for f in findings))}
            logger.info("second review for %s (%s): %s", label, summary["model"], summary)
    if gap:
        summary["error"] = gap
        provenance.setdefault("critics_unavailable", []).append(
            f"the second-model review (rule AU) could not run ({gap}), so the plan was not checked by a second model")
