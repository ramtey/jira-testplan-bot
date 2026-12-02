"""Rule AP: a unit_test_gap is checked against every test in the file.

SK-3234 plan 813 v1, integration_tests:0: the case cited the ``it.each``
table in aiEntryPlacement.test.ts and said "the table has no rows for an
unmeasured row or label, or for a pill that fills the row exactly". The next
three tests in the same file assert exactly those boundaries (entryWidth
null, rowWidth 0, 150 + 150 = 300), and all of them pass in CI. The coverage
critic had been shown the table alone.

The fixture is the test file as it stands at agent-calculator d572a3a: pure
layout code, no data, tokens or hosts.
"""

from __future__ import annotations

import copy
import pathlib

import pytest

from src.app import evidence_checks as ev
from src.app.models import TestPlan

FIXTURE = pathlib.Path(__file__).parent / "fixtures" / "sk3234_unit_test_gap" / "aiEntryPlacement.test.ts"
TEST_FILE = "apps/expo/src/components/navigation/aiEntryPlacement.test.ts"
SOURCES = {TEST_FILE: FIXTURE.read_text()}
RUNS = {TEST_FILE: {"status": "runs", "why": ".github/workflows/ci.yml runs turbo test"}}

TABLE = "places a %s row of width %d with a %dpt pill %s"
NO_LABEL = "keeps the pill inline while it shows no label"
UNMEASURED = "keeps the pill inline until the row has been measured"
EXACT_FILL = "keeps a pill that exactly fills the remaining space inline"
SIBLINGS = (NO_LABEL, UNMEASURED, EXACT_FILL)

GAP_813 = ("The table has no rows for an unmeasured row or label, or for a pill that fills the row "
           "exactly, so neither of those stays-inline claims is asserted.")


def _case_813(**over) -> dict:
    case = {
        "title": "[Unit] resolveAiEntryPlacement: the largest-text pill goes to its own row in a compact row "
                 "and stays inline in regular and wide rows",
        "priority": "medium",
        "steps": ["Run the expo package's tests in CI.",
                  "Check that aiEntryPlacement.test.ts passes, including its it.each table."],
        "expected": "Compact row: default-size pill inline, largest-text pill ownRow. Regular and wide rows: "
                    "both pills inline. An unmeasured row or label stays inline, and a pill that fills the "
                    "row exactly stays inline.",
        "test_data": "Table rows in " + TEST_FILE,
        "surface": "cli",
        "covered_by_unit_test": False,
        "unit_test_ref": f"{TEST_FILE} › {TABLE}",
        "coverage_evidence": "expect(placement).toBe(expected);",
        "unit_test_gap": GAP_813,
    }
    case.update(over)
    return case


def _plan(case: dict) -> TestPlan:
    return TestPlan(happy_path=[], edge_cases=[], regression_checklist=[], integration_tests=[case])


class _SeeingCritic:
    """Stands in for the coverage critic: calls the case fully covered only
    when every boundary test is in front of it, as a literal reader would.
    Before rule AP the critic saw the table alone and said "partial"."""

    def __init__(self):
        self.messages = []

    async def verify_unit_coverage(self, items):
        msg = ev.build_coverage_critic_message(items)
        self.messages.append(msg)
        out = {}
        for it in items:
            if all(f"{TEST_FILE} › {n}" in msg for n in SIBLINGS):
                out[it["case_id"]] = {"verdict": "full", "missing": "", "covering_tests": [
                    {"ref": f"{TEST_FILE} › {TABLE}", "assertion": "expect(placement).toBe(expected);"},
                    *({"ref": f"{TEST_FILE} › {n}", "assertion": 'expect(placement).toBe("inline");'}
                      for n in SIBLINGS)]}
            else:
                out[it["case_id"]] = {"verdict": "partial", "missing": GAP_813, "covering_tests": []}
        return out


# ── finding the tests ────────────────────────────────────────────────────────

def test_every_test_in_the_file_is_listed_including_the_each_table():
    assert ev.list_test_names(SOURCES[TEST_FILE]) == [TABLE, *SIBLINGS]


def test_the_siblings_of_the_cited_table_are_the_three_boundary_tests():
    siblings, unshown = ev.collect_sibling_tests([(TEST_FILE, TABLE)], SOURCES)
    assert [s["name"] for s in siblings] == list(SIBLINGS)
    assert unshown == []
    assert "entryWidth: null" in siblings[0]["body"]
    assert "rowWidth: 0," in siblings[1]["body"]
    assert "occupiedWidth: 150" in siblings[2]["body"]


def test_several_refs_parse_and_join():
    ref = f"{TEST_FILE} › {TABLE}; {TEST_FILE} › {NO_LABEL}"
    assert ev.parse_unit_test_refs(ref) == [(TEST_FILE, TABLE), (TEST_FILE, NO_LABEL)]
    assert ev.parse_unit_test_refs([f"{TEST_FILE} › {TABLE}", f"{TEST_FILE} › {UNMEASURED}"]) == \
        [(TEST_FILE, TABLE), (TEST_FILE, UNMEASURED)]
    assert ev.join_unit_test_refs(["a › x", "a › x", "b › y"]) == "a › x; b › y"


# ── the regression: plan 813's case ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_sk3234_gap_is_dropped_and_the_case_is_fully_covered_by_the_sibling_tests():
    """Plan 813 as saved: a model-written gap on the it.each table. The re-check
    finds the three boundary tests, the critic sees them, and the case comes
    out covered with all four tests as refs and no gap."""
    case = _case_813()
    plan = _plan(case)
    report: list[dict] = []
    items = ev.collect_gap_rechecks(plan, SOURCES, (), report)
    assert [i["case_id"] for i in items] == ["integration_tests:0"]
    assert {s["name"] for s in items[0]["siblings"]} == set(SIBLINGS)

    critic = _SeeingCritic()
    verdicts = await critic.verify_unit_coverage(items)
    ev.apply_gap_verdicts(items, verdicts, SOURCES, RUNS, report)

    assert "unit_test_gap" not in case
    assert case["covered_by_unit_test"] is True
    refs = ev.split_unit_test_refs(case["unit_test_ref"])
    assert refs == [f"{TEST_FILE} › {n}" for n in (TABLE, *SIBLINGS)]
    assert 'expect(placement).toBe("inline");' in case["coverage_evidence"]
    assert any(d["claim"].startswith("rule AP") for d in case["grounding_downgrades"])
    assert [(f["rule"], f["action"]) for f in report] == [("AP", "fixed")]
    assert "fully covered by" in report[0]["reason"]


@pytest.mark.asyncio
async def test_sk3234_claimed_coverage_survives_because_the_critic_sees_the_siblings():
    """The path plan 813 actually took: the generator claimed the table covered
    the case, and the critic, shown the table alone, demoted it with the gap
    above. The critic now sees every test in the file."""
    case = _case_813(covered_by_unit_test=True)
    case.pop("unit_test_gap")
    plan = _plan(case)
    demoted, surviving = ev.enforce_unit_test_coverage(plan, SOURCES, RUNS)
    assert demoted == [] and len(surviving) == 1
    msg = ev.build_coverage_critic_message(surviving)
    for n in SIBLINGS:
        assert f"{TEST_FILE} › {n}" in msg

    critic = _SeeingCritic()
    demoted = ev.apply_coverage_verdicts(surviving, await critic.verify_unit_coverage(surviving), SOURCES, RUNS)
    assert demoted == []
    assert case["covered_by_unit_test"] is True and not case.get("unit_test_gap")
    assert ev.split_unit_test_refs(case["unit_test_ref"]) == [f"{TEST_FILE} › {n}" for n in (TABLE, *SIBLINGS)]


@pytest.mark.asyncio
async def test_sk3234_through_the_evidence_pass():
    """run_evidence_checks end to end with the saved case: no gap, refs to the siblings."""
    from src.app.services.test_plan_generator import run_evidence_checks

    case = _case_813()
    plan = _plan(case)
    repo_evidence = [{"repo": "org/app", "ref": "d572a3a", "error": None, "test_sources": dict(SOURCES),
                      "truncated": [], "build": {"suites": copy.deepcopy(RUNS), "findings": []},
                      "platform": "ios", "app_version": None, "capabilities": None, "commands": None,
                      "ticket_base": None}]
    critic = _SeeingCritic()
    out = await run_evidence_checks(critic, plan, repo_evidence=repo_evidence, deploy_state=None,
                                    requirements=[], dev_info={"pull_requests": []}, when="2026-12-01 00:00 UTC")
    assert out["critic_gap"] is None
    assert len(critic.messages) == 1
    assert "unit_test_gap" not in case and case["covered_by_unit_test"] is True
    assert set(ev.split_unit_test_refs(case["unit_test_ref"])) >= {f"{TEST_FILE} › {n}" for n in SIBLINGS}
    assert [f["rule"] for f in out["unit_test_gap_recheck"]] == ["AP"]


# ── what the re-check must not do ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_covering_test_whose_assertion_is_not_in_it_is_ignored():
    case = _case_813()
    plan = _plan(case)
    items = ev.collect_gap_rechecks(plan, SOURCES)
    verdicts = {"integration_tests:0": {"verdict": "full", "missing": "", "covering_tests": [
        {"ref": f"{TEST_FILE} › {UNMEASURED}", "assertion": 'expect(placement).toBe("ownRow");'}]}}
    ev.apply_gap_verdicts(items, verdicts, SOURCES, RUNS)
    assert case["unit_test_gap"] == GAP_813 and case["covered_by_unit_test"] is False


def test_a_claim_no_sibling_mentions_keeps_its_gap_without_a_critic_call():
    case = _case_813(unit_test_gap="The test never asserts the VoiceOver label on the pill.")
    assert ev.collect_gap_rechecks(_plan(case), SOURCES) == []
    assert case["unit_test_gap"] == "The test never asserts the VoiceOver label on the pill."


def test_an_unread_test_file_makes_the_gap_unverified_not_confirmed():
    case = _case_813()
    report: list[dict] = []
    assert ev.collect_gap_rechecks(_plan(case), {}, (), report) == []
    assert case["unit_test_gap"].startswith("gap not verified:")
    assert TEST_FILE in case["unit_test_gap"]
    assert report[0]["action"] == "marked"


def test_a_truncated_file_with_no_candidate_says_only_the_cited_test_was_read():
    head = SOURCES[TEST_FILE].split('  it("keeps the pill inline while')[0]
    case = _case_813()
    items = ev.collect_gap_rechecks(_plan(case), {TEST_FILE: head}, {TEST_FILE})
    assert items == []
    assert case["unit_test_gap"].startswith(f"gap not verified: only {TEST_FILE} › {TABLE} was read")


@pytest.mark.asyncio
async def test_a_ui_case_is_not_promoted_but_no_longer_says_the_claims_are_missing():
    case = _case_813(surface="mobile")
    items = ev.collect_gap_rechecks(_plan(case), SOURCES)
    ev.apply_gap_verdicts(items, await _SeeingCritic().verify_unit_coverage(items), SOURCES, RUNS)
    assert case["covered_by_unit_test"] is False
    assert case["unit_test_gap"].startswith("not missing from the unit tests")
    assert f"{TEST_FILE} › {UNMEASURED}" in case["unit_test_ref"]


@pytest.mark.asyncio
async def test_covering_tests_ci_does_not_run_are_not_proof():
    case = _case_813()
    items = ev.collect_gap_rechecks(_plan(case), SOURCES)
    ev.apply_gap_verdicts(items, await _SeeingCritic().verify_unit_coverage(items), SOURCES,
                          {TEST_FILE: {"status": "not_run", "why": "no workflow runs jest"}})
    assert case["covered_by_unit_test"] is False
    assert "not run in CI" in case["unit_test_gap"]


def test_a_multi_ref_claim_is_checked_against_each_test():
    case = _case_813(covered_by_unit_test=True,
                     unit_test_ref=f"{TEST_FILE} › {TABLE}; {TEST_FILE} › {EXACT_FILL}",
                     coverage_evidence='expect(placement).toBe(expected);\nexpect(placement).toBe("inline");')
    case.pop("unit_test_gap")
    demoted, surviving = ev.enforce_unit_test_coverage(_plan(case), SOURCES, RUNS)
    assert demoted == [] and surviving[0]["test_ref"].count("›") == 2
    assert EXACT_FILL not in {s["name"] for s in surviving[0]["siblings"]}

    bad = _case_813(covered_by_unit_test=True, unit_test_ref=f"{TEST_FILE} › {TABLE}; {TEST_FILE} › no such test")
    demoted, _ = ev.enforce_unit_test_coverage(_plan(bad), SOURCES, RUNS)
    assert "no test named" in demoted[0]["reason"]


def test_code_written_demotion_reasons_are_not_re_checked():
    case = _case_813(unit_test_gap="could not confirm CI runs x (no workflow); not treated as proof")
    assert ev.collect_gap_rechecks(_plan(case), SOURCES) == []


def test_numbers_with_units_are_key_values():
    assert {"151", "150", "300"} <= ev._key_tokens("a 151pt pill beside 150pt in a 300pt row")


def test_a_partial_verdict_naming_only_the_cited_test_leaves_the_gap_alone():
    case = _case_813()
    items = ev.collect_gap_rechecks(_plan(case), SOURCES)
    report = ev.apply_gap_verdicts(items, {"integration_tests:0": {
        "verdict": "partial", "missing": "reworded", "covering_tests": [
            {"ref": f"{TEST_FILE} › {TABLE}", "assertion": "expect(placement).toBe(expected);"}]}},
        SOURCES, RUNS, [])
    assert case["unit_test_gap"] == GAP_813 and report == []
