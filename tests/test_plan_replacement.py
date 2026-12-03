import copy

import pytest

from src.app.services.plan_replacement import coverage_problem


def plan():
    return {"happy_path": [{"title": "Save", "steps": ["Save a draft"], "expected": "Draft retained"}],
            "security_negative_tests": [{"title": "Reject another user's draft", "expected": "403"}],
            "regression_checklist": ["Existing drafts still open"]}


def test_additions_and_reordering_preserve_coverage():
    old = plan()
    new = copy.deepcopy(old)
    new["edge_cases"] = new.pop("happy_path") + [{"title": "New scenario"}]
    assert coverage_problem(old, new) is None


@pytest.mark.parametrize("section", ["happy_path", "security_negative_tests", "regression_checklist"])
def test_removing_any_kind_of_test_requires_review(section):
    old = plan()
    new = copy.deepcopy(old)
    del new[section]
    assert "changed or missing" in coverage_problem(old, new)


@pytest.mark.parametrize("field,value", [
    ("steps", ["Only open a draft"]), ("expected", "Page opens"),
    ("expected_result", "Legacy assertion"), ("required_setup", [{"need": "Admin"}]),
    ("preconditions", "Admin only"), ("covered_by_unit_test", True),
])
def test_same_title_does_not_hide_changed_test(field, value):
    old = plan()
    new = copy.deepcopy(old)
    new["happy_path"][0][field] = value
    assert coverage_problem(old, new)


def test_duplicates_cannot_all_match_one_case():
    old = plan()
    new = copy.deepcopy(old)
    old["happy_path"] *= 2
    assert coverage_problem(old, new)


def test_whitespace_and_provenance_are_not_coverage_changes():
    old = plan()
    new = copy.deepcopy(old)
    new["happy_path"][0].update(title=" Save  ", grounded_in="source.py:12")
    assert coverage_problem(old, new) is None


def test_empty_or_invalid_live_plan_is_not_proof():
    assert coverage_problem({}, plan())
    assert coverage_problem([], plan())


def test_shared_setup_cannot_silently_change():
    old = plan()
    old["shared_preconditions"] = [{"id": "setup", "text": "Log in as viewer"}]
    new = copy.deepcopy(old)
    new["shared_preconditions"][0]["text"] = "Log in as admin"
    assert "shared setup" in coverage_problem(old, new)
