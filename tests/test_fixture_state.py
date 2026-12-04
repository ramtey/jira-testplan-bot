"""Rule AS: fixture steps and test data start from the app's real state.

The regression is SK-3123 (plan 866 v1, sanitized in tests/fixtures/sk3123):
Miscellaneous Fees opens with two account-default fees, fee names need at
least 2 characters, and the Additional details section renders only when
``additional.length > 0``.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

from src.app import fixture_state as fs
from src.app.plan_recheck import recheck_before_save
from src.app.source_facts import SourceFile, SourceIndex

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "sk3123"
INPUTS = json.loads((FIXTURE / "inputs.json").read_text())
REPO = INPUTS["repository"]
REPO_DIR = FIXTURE / "repo"


def _index() -> SourceIndex:
    idx = SourceIndex()
    for p in REPO_DIR.rglob("*"):
        if p.is_file():
            path = str(p.relative_to(REPO_DIR))
            idx.files[(REPO, path)] = SourceFile(REPO, path, "h" * 40, p.read_text())
    return idx


def _plan(**sections) -> SimpleNamespace:
    base = {s: [] for s in fs.CASE_SECTIONS}
    base.update(copy.deepcopy(INPUTS["observed_cases"]))
    base.update(sections)
    return SimpleNamespace(**base)


def _ar(report: dict) -> list[dict]:
    return [f for f in report.get("findings", []) if f["rule"] == "AS"]


# ---------------------------------------------------------------------------
# SK-3123 as observed
# ---------------------------------------------------------------------------

def test_sk3123_happy_path_row_indexes_and_count_are_marked():
    plan, report = _plan(), {}
    fs.check_fixture_state(plan, report, _index())
    hp0 = plan.happy_path[0]
    assert hp0["steps"][2].startswith("Unverified row reference (rule AS)")
    assert hp0["steps"][3].startswith("Unverified row reference (rule AS)")
    assert not hp0["steps"][1].startswith("Unverified")  # "add twice" names no position
    assert hp0["expected"].startswith("Unverified count (rule AS)")
    assert "No row 1 remains" in hp0["expected"]  # kept, not rewritten
    assert hp0["expected_verified"] is False
    assert any("rule AS" in d["claim"] for d in hp0["grounding_downgrades"])


def test_sk3123_exact_count_expected_is_marked():
    plan, report = _plan(), {}
    fs.check_fixture_state(plan, report, _index())
    ec0 = plan.edge_cases[0]
    assert ec0["expected"].startswith("Unverified count (rule AS)")


def test_sk3123_one_letter_fee_names_break_the_code_min_length():
    plan, report = _plan(), {}
    fs.check_fixture_state(plan, report, _index())
    ec = plan.edge_cases[1]
    assert ec["steps"][1].startswith("Test data breaks validation (rule AS)")
    assert "Fee name must be at least 2 characters" in ec["steps"][1]
    assert "line-items-schema.ts:5" in ec["steps"][1]
    assert ec["steps"][2].startswith("Unverified row reference (rule AS)")  # "B (row 1)"


def test_sk3123_one_letter_names_without_code_are_marked_unchecked():
    plan, report = _plan(), {}
    fs.check_fixture_state(plan, report, None)
    step = plan.edge_cases[1]["steps"][1]
    assert step.startswith("Test data not checked against validation (rule AS)")
    assert "'A' is one character" in step


def test_sk3123_additional_details_section_names_the_render_condition():
    plan, report = _plan(), {}
    fs.check_fixture_state(plan, report, _index())
    step = plan.edge_cases[2]["steps"][0]
    assert step.startswith("Unverified section (rule AS)")
    assert "`additional.length > 0`" in step
    assert "desktop-calculator-form.tsx:11" in step


def test_sk3123_render_condition_false_in_scope_makes_the_case_not_applicable():
    plan = _plan()
    plan.edge_cases[2]["fixture_facts"] = INPUTS["fixture_facts_after_fix"]["edge_cases:2"]
    report = {}
    fs.check_fixture_state(plan, report, _index())
    ec = plan.edge_cases[2]
    assert ec["expected"].startswith("Not applicable (rule AS)")
    assert ec["not_applicable"]
    assert ec["expected_verified"] is False


def test_sk3123_runs_inside_recheck_before_save():
    plan, report = _plan(), {}
    recheck_before_save(plan, report, repo_evidence=[], index=_index())
    titles = {f["title"] for f in _ar(report)}
    assert "Add and remove Miscellaneous Fees on a new Buyer Net Sheet" in titles
    assert "Remove a middle fee" in titles
    assert "Line items in Additional details" in titles
    # The header-actions case names no list positions, values or sections.
    assert "Forms-file-backed calculation header actions" not in titles


# ---------------------------------------------------------------------------
# The fixed shape passes untouched
# ---------------------------------------------------------------------------

FIXED_HP0 = {
    "title": "Add and remove a Miscellaneous Fee on a new Buyer Net Sheet",
    "surface": "web_ui",
    "preconditions": "Signed in; open a new Buyer Net Sheet. Note the fees Miscellaneous Fees already lists "
                     "(account defaults, e.g. Pest Inspection $100 and Home Inspection $325).",
    "steps": [
        "Expand Miscellaneous Fees and note the existing rows.",
        "Tap calc-line-items-customFees-add-button once; a blank row appears as the last row.",
        "In that row enter name 'Survey Fee' amount 150.",
        "Tap ⊖ on the 'Survey Fee' row.",
        "Tap Done.",
    ],
    "expected": "Miscellaneous Fees lists the same fees it started with; 'Survey Fee' is gone and the trigger "
                "total equals the starting total.",
    "fixture_facts": INPUTS["fixture_facts_after_fix"]["happy_path:0"],
}


def test_fixed_case_relative_to_the_starting_list_is_not_marked():
    plan = _plan(happy_path=[copy.deepcopy(FIXED_HP0)], edge_cases=[])
    report = {}
    assert fs.check_fixture_state(plan, report, _index()) == 0
    assert plan.happy_path[0]["steps"] == FIXED_HP0["steps"]


def test_absolute_rows_are_fine_once_a_step_clears_the_list():
    case = {"title": "Reorder", "surface": "web_ui",
            "steps": ["Remove all existing fees.", "Add two fees 'Survey Fee' and 'Courier Fee'.",
                      "Drag row 1 above row 0."],
            "expected": "Exactly 2 fees remain, Courier Fee first."}
    plan = _plan(happy_path=[case], edge_cases=[])
    assert fs.check_fixture_state(plan, {}, None) == 0


def test_absolute_rows_are_fine_when_the_list_is_cited_empty():
    case = {"title": "First fee", "surface": "web_ui",
            "steps": ["Add a fee.", "Fill row 0 name 'Survey Fee' amount 150."],
            "expected": "Only one fee is shown.",
            "fixture_facts": [{"kind": "list_start", "target": "fees", "fact": "empty",
                               "source": "acme/x:src/form.tsx:12"}]}
    plan = _plan(happy_path=[case], edge_cases=[])
    assert fs.check_fixture_state(plan, {}, None) == 0


def test_uncited_empty_start_does_not_count():
    case = {"title": "First fee", "surface": "web_ui",
            "steps": ["Add a fee.", "Fill row 0 name 'Survey Fee'."], "expected": "Saved.",
            "fixture_facts": [{"kind": "list_start", "target": "fees", "fact": "empty", "source": "unverified"}]}
    plan = _plan(happy_path=[case], edge_cases=[])
    assert fs.check_fixture_state(plan, {}, None) == 1


def test_validation_case_may_use_short_values_on_purpose():
    case = {"title": "Fee name minimum length validation", "surface": "web_ui", "category": "boundary",
            "steps": ["Add a fee and enter name 'A'.", "Tap Done."],
            "expected": "The row shows 'Fee name must be at least 2 characters' and Done is blocked."}
    plan = _plan(happy_path=[], edge_cases=[case])
    assert fs.check_fixture_state(plan, {}, _index()) == 0


def test_cited_validation_fact_checks_lengths_and_ranges():
    case = {"title": "Add a fee", "surface": "web_ui",
            "steps": ["Add a fee with name 'X' amount 50.", "Set the fee amount 2000000."],
            "expected": "Saved.",
            "fixture_facts": [
                {"kind": "validation", "target": "fee name", "fact": "min length 2 characters",
                 "source": "acme/x:src/schema.ts:4"},
                {"kind": "validation", "target": "fee amount", "fact": "between 0 and 1000000",
                 "source": "acme/x:src/schema.ts:5"}]}
    plan = _plan(happy_path=[case], edge_cases=[])
    fs.check_fixture_state(plan, {}, None)
    assert "shorter than the minimum" in case["steps"][0]
    assert "outside" in case["steps"][1] and "2000000" in case["steps"][1]


def test_quoted_names_and_backend_cases_are_not_indexes():
    named = {"title": "Rename", "surface": "web_ui",
             "steps": ["Rename the 'Pest Inspection' fee to 'Row 2 Fee'."], "expected": "Saved."}
    http = {"title": "API", "surface": "backend_http",
            "steps": ["POST /fees with row 0 missing name"], "expected": "Exactly 2 items are returned."}
    plan = _plan(happy_path=[named, http], edge_cases=[])
    assert fs.check_fixture_state(plan, {}, None) == 0


def test_sk3123_stored_shape_with_rule_p_prefix_is_still_marked():
    """Plan 866 as stored: rule P's prefix holds an apostrophe ("…'s inputs"), and
    the only list edits are an add-button and an indexed remove test id."""
    case = {"title": "Miscellaneous Fees controls", "surface": "web_ui",
            "steps": ["Tap `calc-line-items-customFees-toggle` to expand the section.",
                      "Unverified — not checked against Web app (acme/calc-web)'s inputs (rule P): Tap "
                      "`calc-line-items-customFees-add-button` twice. Fill row 0 name 'Pest Inspection' amount 100 "
                      "and row 1 name 'Home Inspection' amount 325.",
                      "Tap `calc-line-item-remove-0`."],
            "expected": "Row 0 now holds 'Home Inspection'. No row 1 remains."}
    plan = _plan(happy_path=[case], edge_cases=[])
    fs.check_fixture_state(plan, {}, None)
    assert case["steps"][1].startswith("Unverified row reference (rule AS)")
    assert "row 0" in case["steps"][1] and "(rule P)" in case["steps"][1]
    assert case["steps"][2].startswith("Unverified row reference (rule AS)")
    assert case["expected"].startswith("Unverified count (rule AS)")


def test_read_only_lists_and_temporal_whens_are_out_of_scope():
    """Seen on stored plans: capped lists, idempotency counts, and "when the form is shown"."""
    recent = {"title": "Recent Activity", "surface": "web_ui",
              "steps": ["Open Home.", "Scroll Recent Activity."],
              "expected": "Exactly 10 rows are shown; row 1 is the estimate you just edited."}
    once = {"title": "Second deletion request", "surface": "web_ui",
            "steps": ["Request deletion twice."], "expected": "Exactly one document exists for the account."}
    when = {"title": "Font scale", "surface": "mobile",
            "steps": ["When the Buyer Net Sheet form is shown, tap the ⓘ."], "expected": "The tooltip is on screen."}
    plan = _plan(happy_path=[recent, once, when], edge_cases=[])
    assert fs.check_fixture_state(plan, {}, None) == 0


def test_rerun_does_not_double_mark():
    plan = _plan()
    fs.check_fixture_state(plan, {}, _index())
    once = copy.deepcopy(plan.__dict__)
    fs.check_fixture_state(plan, {}, _index())
    assert plan.__dict__ == once
