"""Rule AN: test data whose exact characters are the point of a case stays literal.

SK-3219 (plan 798 v1): the redaction pass after the generator replaced every
email-shaped value with ``<test-account>``, so the edge case "Create
Transaction email boundary table" had two rows reading ``<test-account>`` with
opposite expected results, and the unit-test table in ``code_review_checks``
could not be written as code. Values here are synthetic (RFC 2606 domains,
``acme`` names); no ticket text, customer data or hostnames.
See src/app/llm_client.py (``_is_synthetic_email``) and src/app/test_data_literals.py.
"""

from __future__ import annotations

from types import SimpleNamespace

from src.app import plan_recheck as pr
from src.app.llm_client import (
    SUBMIT_TEST_PLAN_TOOL,
    SYSTEM_PROMPT,
    _is_synthetic_email,
    _plan_tool_input,
    _scrub_emails,
    _scrub_test_plan_data,
)
from src.app.models import TestPlan as PlanModel
from src.app.test_data_literals import check_test_data_literals, find_problems

# The SK-3219 edge_cases:1 row shape, with the values the case meant.
BOUNDARY_ROWS = [
    ("agent@example.c", "rejected (TLD of 1 letter)"),
    ("agent@example.com", "accepted"),
    ("agent @example.com", "rejected (space inside the address is not trimmed)"),
    ("o'agent@example.com", "rejected (apostrophe is not allowed)"),
    ("agent@example..com", "accepted (shared regex allows it)"),
]
BOUNDARY_TABLE = "| Email | Expected |\n|---|---|\n" + "\n".join(f"| {i} | {e} |" for i, e in BOUNDARY_ROWS)

# What plan 798 v1 actually saved for the same case and the unit-test entry.
COLLAPSED_TABLE = (
    "| Email | Expected |\n|---|---|\n"
    "| <test-account> | rejected (TLD of 1 letter) |\n"
    "| <test-account> | accepted |\n"
    "| agent @example.com | rejected (space inside the address is not trimmed) |\n"
    "| o'<test-account> | rejected (apostrophe is not allowed) |\n"
    "| agent@example..com | accepted (shared regex allows it) |"
)
COLLAPSED_SUGGESTED_TEST = (
    "Add AcmeTests/StringAdditionsTests.swift with an XCTest table: 'agent@', 'agent@example', "
    "'<test-account>' → false; '<test-account>', ' <test-account> ', '<test-account>\\n' → true; "
    "'agent @example.com', \"o'<test-account>\" → false. Assert isValidEmail() for each."
)
LITERAL_SUGGESTED_TEST = (
    "Add AcmeTests/StringAdditionsTests.swift with an XCTest table: 'agent@', 'agent@example', "
    "'agent@example.c' → false; 'agent@example.com', ' agent@example.com ', 'agent@example.com\\n' → true; "
    "'agent @example.com', \"o'agent@example.com\" → false. Assert isValidEmail() for each."
)


def _case(**kw):
    return {"title": "[UI] Create Transaction email boundary table", "priority": "high", "category": "boundary",
            "steps": ["Open Create Transaction", "Enter each email from test_data and tap Next"],
            "expected": "Each row behaves as its Expected column says.",
            "how_to_verify": "The email field shows or does not show the invalid-email error.",
            "surface": "mobile", "credentials": "a test agent account", "expected_verified": False, **kw}


def _table_inputs(test_data: str) -> list[str]:
    return [line.split("|")[1].strip() for line in test_data.splitlines()[2:]]


def _plan(**sections):
    base = {"happy_path": [], "edge_cases": [], "integration_tests": [], "regression_checklist": [],
            "security_negative_tests": [], "code_review_checks": []}
    return SimpleNamespace(**{**base, **sections})


# --- the regression, end to end ---------------------------------------------------------------


def test_sk3219_boundary_table_keeps_five_distinct_literal_inputs_through_redaction_and_recheck():
    """Tool call → redaction pass → TestPlan → save-time re-check: the five rows keep their exact
    inputs, and the re-check finds nothing to mark."""
    content = [{"type": "tool_use", "name": "submit_test_plan", "input": {
        "happy_path": [], "edge_cases": [_case(test_data=BOUNDARY_TABLE)], "regression_checklist": [],
        "code_review_checks": [{"title": "No unit test covers isValidEmail", "why_not_uat": "no test file",
                                "suggested_test": LITERAL_SUGGESTED_TEST}],
    }}]
    data = _scrub_test_plan_data(_plan_tool_input(content))
    assert data["edge_cases"][0]["test_data"] == BOUNDARY_TABLE
    assert data["code_review_checks"][0]["suggested_test"] == LITERAL_SUGGESTED_TEST

    plan = PlanModel(happy_path=[], edge_cases=data["edge_cases"], regression_checklist=[],
                    integration_tests=[], code_review_checks=data["code_review_checks"])
    report: dict = {}
    pr.recheck_before_save(plan, report)

    saved = plan.edge_cases[0]
    inputs = _table_inputs(saved["test_data"])
    assert inputs == [i for i, _ in BOUNDARY_ROWS]
    assert len(set(inputs)) == 5
    assert not any("<" in i for i in inputs)
    assert "(rule AN)" not in saved["expected"]
    assert not [f for f in report.get("findings", []) if f["rule"] == "AN"]
    assert plan.code_review_checks[0]["suggested_test"] == LITERAL_SUGGESTED_TEST


def test_sk3219_collapsed_table_and_unit_test_are_marked_not_runnable():
    """The plan 798 v1 shape, if anything still produces it, does not reach save unmarked."""
    plan = _plan(edge_cases=[_case(test_data=COLLAPSED_TABLE)],
                 code_review_checks=[{"title": "No unit test covers isValidEmail",
                                      "suggested_test": COLLAPSED_SUGGESTED_TEST}])
    report: dict = {}
    assert check_test_data_literals(plan, report) == 2

    case = plan.edge_cases[0]
    assert case["expected"].startswith("Not runnable as written (rule AN):")
    assert "appears in 2 rows with different expected results" in case["expected"]
    assert "is only a placeholder" in case["expected"]
    assert case["grounding_downgrades"][0]["claim"].startswith("rule AN")
    assert plan.code_review_checks[0]["suggested_test"].startswith("Not compilable as written (rule AN):")
    assert {f["section"] for f in report["findings"]} == {"edge_cases", "code_review_checks"}

    # Idempotent: a second pass does not mark again.
    assert check_test_data_literals(plan, {}) == 0


# --- the redaction pass ------------------------------------------------------------------------


def test_synthetic_and_malformed_addresses_are_kept():
    for address in ("agent@example.com", "agent@example.org", "agent@example.net", "agent@example.c",
                    "qa@mail.example.com", "user@test.invalid", "user@acme.test", "user@host.localhost",
                    "agent@acme.c", "agent@acme.123", "agent@-acme.com", ".agent@acme.com", "a..b@acme.com"):
        assert _is_synthetic_email(address), address
        assert _scrub_emails(f"| {address} | rejected |") == f"| {address} | rejected |"


def test_real_addresses_get_distinct_numbered_placeholders():
    seen: dict[str, str] = {}
    a = _scrub_emails("Log in as jane.doe@acme-realty.com", seen)
    b = _scrub_emails("then as JANE.DOE@acme-realty.com and bob@acme-realty.com", seen)
    assert a == "Log in as <test-account-1>"
    assert b == "then as <test-account-1> and <test-account-2>"


def test_real_addresses_numbered_across_the_whole_plan():
    data = _scrub_test_plan_data({
        "happy_path": [_case(test_data="| jane@acme-realty.com | accepted |")],
        "edge_cases": [_case(test_data="| bob@acme-realty.com | accepted |\n| jane@acme-realty.com | accepted |")],
        "regression_checklist": [],
    })
    assert "<test-account-1>" in data["happy_path"][0]["test_data"]
    assert data["edge_cases"][0]["test_data"] == "| <test-account-2> | accepted |\n| <test-account-1> | accepted |"


def test_decorations_around_a_synthetic_address_survive():
    assert _scrub_emails("\"o'agent@example.com\"") == "\"o'agent@example.com\""
    assert _scrub_emails("' agent@example.com '") == "' agent@example.com '"
    assert _scrub_emails("'agent@example.com\\n'") == "'agent@example.com\\n'"


# --- the check ---------------------------------------------------------------------------------


def test_whitespace_around_a_placeholder_is_still_a_distinct_input():
    """Happy-path ' <test-account> ': the spaces are the test and the tester supplies the address."""
    td = "| Email entered | After Next |\n|---|---|\n| agent@ | error |\n| ' <test-account-1> ' | accepted |"
    assert find_problems(td, validation=True) == []


def test_bare_placeholder_flagged_only_in_boundary_or_validation_cases():
    td = "| Email | Expected |\n|---|---|\n| <test-account-1> | accepted |\n| agent@ | rejected |"
    assert find_problems(td, validation=True)
    assert find_problems(td, validation=False) == []

    plan = _plan(happy_path=[_case(title="Share the report", category=None, test_data=td)])
    assert check_test_data_literals(plan, {}) == 0
    plan = _plan(edge_cases=[_case(category="error_handling", test_data=td)])
    assert check_test_data_literals(plan, {}) == 1


def test_inputs_spread_over_several_columns_are_compared_as_one():
    td = ("| Flag | NODE_ENV | Expected |\n|---|---|---|\n"
          "| true | (unset) | 404 |\n| true | integ | 404 |\n| false | integ | 200 |")
    assert find_problems(td, validation=True) == []


def test_tables_with_no_expected_column_are_not_checked_for_duplicates():
    td = "| Field | Value |\n|---|---|\n| temperature | 2.0 |\n| temperature | -1 |"
    assert find_problems(td, validation=True) == []


def test_same_input_same_expected_is_not_a_conflict():
    td = "| Email | Expected |\n|---|---|\n| agent@ | rejected |\n| agent@ | rejected |"
    assert find_problems(td, validation=True) == []


def test_arrow_lists_in_test_data_are_checked_too():
    td = "Emails: agent@example.c → rejected; agent@example.c → accepted"
    assert find_problems(td, validation=True) == [
        "input 'agent@example.c' appears in 2 rows with different expected results"]


def test_generator_is_told_rule_an():
    assert "Rule AN" in SYSTEM_PROMPT
    assert "agent@example.c" in SYSTEM_PROMPT
    assert SUBMIT_TEST_PLAN_TOOL["name"] == "submit_test_plan"
