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
    assert "1 existing test(s) missing" in coverage_problem(old, new)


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
    assert "shared setup was reworded" in coverage_problem(old, new)
    new.pop("shared_preconditions")
    assert "shared setup is missing" in coverage_problem(old, new)


# --- SK-2721: plan 601 (v1) -> plan 881 (v2) after two rework PRs ----------------
# The real regeneration, reduced to its shape. Each kind of change v2 made to
# v1 appears once. The first version of this check reported all 40 cases as
# "changed or missing" and named five that were intact. The hold must instead
# name the two cases v2 really took off the checklist, apart from the reworded
# rest.

def _case(title, expected, steps=("Open the calculation", "Link it to a file"), **extra):
    return {"title": title, "steps": list(steps), "expected": expected, **extra}


def sk2721_v1():
    return {
        "happy_path": [
            _case("Linking a calculation uploads the net sheet PDF before the link completes",
                  "The file holds the PDF when the success state appears."),
            _case("Unlinking a calculation with NO document skips the remove-or-leave sheet",
                  "The unlink proceeds with no prompt."),
        ],
        "edge_cases": [
            _case("Delete failure on Remove PDF surfaces an error and leaves the calculation linked",
                  "An error shows; the calculation stays linked."),
            _case("Concurrent relink during a link returns CONFLICT and the PDF is not orphaned",
                  "CONFLICT 'This calculation changed. Please try again.'"),
            _case("Both unlink buttons are disabled while the disconnect is in flight",
                  "Exactly one disconnect is performed."),
        ],
        "integration_tests": [
            _case("[Backend] connectExternal with the sync flag uploads the PDF and stores formsDocument",
                  "formsDocument holds the documentId.", covered_by_unit_test=True,
                  unit_test_ref="connectExternal.test.ts"),
            _case("[Backend] REST response serializes formsDocument with an ISO updatedAt",
                  "updatedAt is an ISO string.", covered_by_unit_test=True,
                  unit_test_ref="serialize.test.ts"),
        ],
        "security_negative_tests": [
            _case("connectExternal with the sync flag: authenticated user who does not own the calculation",
                  "NOT_FOUND 'Calculation not found'; nothing is uploaded.",
                  request={"route": "calculation.connectExternal", "auth": "user B"}),
        ],
        "regression_checklist": [
            "Linking from the web surface still produces a plain link with no PDF upload.",
        ],
    }


def sk2721_v2():
    v2 = copy.deepcopy(sk2721_v1())
    hp, ec, it, sec = v2["happy_path"], v2["edge_cases"], v2["integration_tests"], v2["security_negative_tests"]
    # Every kept case comes back with code-added rule annotations and new wording.
    hp[0]["steps"] = ["Unverified — not checked against the app's inputs (rule P): open the calculation",
                      "Tap the link icon [Route (rule AQ): only when the flag is on]"]
    hp[0]["expected"] = "The success sheet appears only after the server call returns; the PDF is already on the file."
    hp[0]["surface_check"] = {"status": "unchecked"}
    # A behaviour the rework corrected: reworded, same test.
    hp[1].update(title="Unlinking a calculation with NO tracked document shows the plain disconnect prompt",
                 expected="The plain disconnect prompt appears; the remove-or-leave sheet does not.")
    ec[0]["expected"] = "Exact message unverified (rule Q): an error shows; the calculation stays linked."
    concurrent = ec.pop(1)
    # Renumbered (edge_cases:2 -> edge_cases:1) and otherwise untouched.
    # Quarantine moved the concurrency case out of the checklist.
    v2["needs_spec_cases"] = [{**concurrent, "needs_spec": True, "origin_section": "edge_cases",
                               "needs_spec_reason": "Neither the UI element nor the expected result could be traced."}]
    # A unit-covered case promoted to a manual one, and a unit-covered case
    # routed to code review: neither was a manual test in v1.
    it[0].pop("covered_by_unit_test")
    it[0]["expected"] = "Response field not confirmed (rule AB): formsDocument holds the documentId."
    rest = it.pop(1)
    v2["code_review_checks"] = [{"title": "REST serializer emits formsDocument.updatedAt as an ISO string",
                                 "origin_section": "generator", "why_not_uat": "Test file not shown."}]
    sec[0]["expected"] = ("Endpoint path unverified (rule AI): /trpc/calculation.connectExternal — "
                          "NOT_FOUND 'Calculation not found'. Nothing is rendered or uploaded.")
    sec[0]["request"]["route"] = "/trpc/calculation.connectExternal"
    # The regression line rewritten into the rule-AO shape.
    v2["regression_checklist"] = [
        "Web link stays plain — at risk via apps/web/link-file-request.ts. Chain: dialog → request. "
        "Steps: 1. Link on web. Expected: no PDF on the file.",
    ]
    # Scope the rework PRs added.
    hp.append(_case("Creating a calculation inside a Forms file puts its PDF on the file", "One new PDF."))
    del rest
    return v2


def test_sk2721_hold_names_what_left_the_checklist_not_every_reworded_case():
    problem = coverage_problem(sk2721_v1(), sk2721_v2())
    # The one real removal from the manual checklist is named, with where it went.
    assert "1 left the manual checklist: Concurrent relink" in problem
    assert "edge_cases:1 moved to needs spec" in problem
    # A unit-covered case going to code review was never a manual test.
    assert "REST response serializes" not in problem
    # A regression line rewritten past recognition is reported as unmatched, not as intact.
    assert "1 existing test(s) missing: Linking from the web surface" in problem
    # Kept, corrected and promoted cases are grouped as reworded and still held.
    assert "reworded (same test, new wording" in problem
    assert "5 reworded" in problem
    assert "and 2 more" in problem
    # Neither moved nor unchanged cases are mentioned anywhere.
    assert "Both unlink buttons" not in problem
    assert "lost an assertion" not in problem


def test_sk2721_shape_without_removals_still_holds_on_rewording():
    v2 = sk2721_v2()
    v2["edge_cases"].insert(1, v2.pop("needs_spec_cases")[0])
    for key in ("needs_spec", "origin_section", "needs_spec_reason"):
        v2["edge_cases"][1].pop(key)
    v2["regression_checklist"] = sk2721_v1()["regression_checklist"]
    problem = coverage_problem(sk2721_v1(), v2)
    assert problem.startswith("5 reworded (same test, new wording")
    assert "missing" not in problem and "left the manual checklist" not in problem


def test_renumbered_and_moved_cases_are_not_changes():
    old = sk2721_v1()
    new = copy.deepcopy(old)
    new["edge_cases"].reverse()
    new["happy_path"].append(new["edge_cases"].pop())
    assert coverage_problem(old, new) is None


def test_security_case_that_stops_naming_its_status_lost_an_assertion():
    old = sk2721_v1()
    new = copy.deepcopy(old)
    new["security_negative_tests"][0]["expected"] = "The request succeeds."
    problem = coverage_problem(old, new)
    assert "1 lost an assertion" in problem and "no longer names 404" in problem


def test_status_names_and_numbers_are_the_same_assertion():
    old = sk2721_v1()
    new = copy.deepcopy(old)
    new["security_negative_tests"][0]["expected"] = "404, nothing uploaded."
    assert "lost an assertion" not in coverage_problem(old, new)


def test_manual_case_demoted_to_unit_covered_left_the_checklist():
    old = sk2721_v1()
    new = copy.deepcopy(old)
    new["edge_cases"][2].update(covered_by_unit_test=True, unit_test_ref="x.test.ts")
    assert "now unit-covered only" in coverage_problem(old, new)


def test_counterpart_with_no_steps_or_expected_lost_an_assertion():
    old = sk2721_v1()
    new = copy.deepcopy(old)
    new["edge_cases"][2].update(steps=[], expected="")
    assert "no steps or expected result" in coverage_problem(old, new)
