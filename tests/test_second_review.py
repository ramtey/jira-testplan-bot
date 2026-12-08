"""Rule AU: second-model review (src/app/second_review.py).

The reviewer's call is faked; what is tested is what happens to its findings:
fixed in place with the original kept, added as a case, or marked — never
dropped — and a review that could not run is reported as not run.
"""

import asyncio
from types import SimpleNamespace

import pytest

from src.app import second_review as sr
from src.app.config import settings


def _plan(**sections):
    base = {"happy_path": [], "edge_cases": [], "integration_tests": [],
            "security_negative_tests": [], "regression_checklist": [],
            "source_content": [{"type": "text", "text": "TICKET + DIFFS"}]}
    base.update(sections)
    return SimpleNamespace(**base)


def _case(title="Sign in", expected="The button says Sign In Person.", **kw):
    return {"title": title, "steps": ["Open the app", "Tap sign in"], "expected": expected,
            "expected_verified": True, "expected_source": "Login.swift:12", **kw}


def test_parse_drops_only_entries_with_no_kind_or_problem_and_caps():
    raw = {"findings": [
        {"kind": "nonsense", "problem": "x", "evidence": "y"},
        {"kind": "wrong_step", "problem": "  ", "evidence": "y"},
        {"kind": "wrong_step", "case_id": "happy_path:0", "problem": "No such tab.", "evidence": "",
         "fix": {"steps": ["", "Open Settings"], "expected": " "}},
    ] + [{"kind": "unsupported_claim", "case_id": f"edge_cases:{i}", "problem": "p", "evidence": "e"}
         for i in range(20)]}
    out = sr.parse_review(raw)
    assert len(out) == sr.MAX_FINDINGS
    assert out[0]["fix"] == {"steps": ["Open Settings"], "expected": "", "expected_source": ""}
    assert sr.parse_review(None) == [] and sr.parse_review({"findings": "x"}) == []


def test_render_plan_ids_match_apply_ids():
    plan = _plan(happy_path=[_case()], edge_cases=[_case("Edge")], security_negative_tests=[_case("No token")])
    text = sr.render_plan(plan)
    for cid in ("happy_path:0", "edge_cases:0", "security_negative_tests:0"):
        assert f'"id": "{cid}"' in text
    assert "source_content" not in text


def test_build_review_content_keeps_images_and_labels_sources():
    img = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAA"}}
    blocks = sr.build_review_content([img, {"type": "text", "text": "PROMPT"}], '{"cases": []}')
    assert blocks[0] == img
    assert blocks[1]["text"].endswith("PROMPT") and "SOURCES" in blocks[1]["text"]
    assert "THE PLAN UNDER REVIEW" in blocks[2]["text"]


def test_fix_replaces_text_and_keeps_the_original():
    case = _case()
    plan = _plan(happy_path=[case])
    report = {}
    counts = sr.apply_review(plan, [{
        "kind": "contradicts_code", "case_id": "happy_path:0", "ac_id": "",
        "problem": "The label is 'Sign In-Person'.", "evidence": 'Login.swift:12 Text("Sign In-Person")',
        "fix": {"steps": [], "expected": "The button says Sign In-Person.", "expected_source": "Login.swift:12"},
    }], report, model="claude-fable-5-2")
    assert counts == {"fixed": 1, "added": 0, "marked": 0, "unplaced": 0}
    assert case["expected"] == "The button says Sign In-Person."
    assert case["expected_verified"] is True
    assert case["steps"] == ["Open the app", "Tap sign in"]
    assert case["second_review"]["original"]["expected"] == "The button says Sign In Person."
    assert case["grounding_downgrades"][0]["original"] == "The button says Sign In Person."
    assert report["findings"][0]["rule"] == "AU" and report["findings"][0]["action"] == "fixed"


def test_fix_without_a_cited_line_is_not_verified():
    case = _case()
    sr.apply_review(_plan(happy_path=[case]), [{
        "kind": "unsupported_claim", "case_id": "happy_path:0", "ac_id": "", "problem": "p", "evidence": "e",
        "fix": {"steps": [], "expected": "A sign-in screen opens.", "expected_source": "the ticket"}}], {})
    assert case["expected_verified"] is False
    assert case["expected_source"] == "Login.swift:12"


def test_finding_without_a_fix_is_marked_never_dropped():
    case = _case()
    report = {}
    counts = sr.apply_review(_plan(edge_cases=[case]), [{
        "kind": "unsupported_claim", "case_id": "edge_cases:0", "ac_id": "",
        "problem": "No source names a 30-second timeout.", "evidence": "AC2 says only 'times out'"}], report)
    assert counts["marked"] == 1
    assert case["expected"].startswith("Disputed by a second review (rule AU): No source names a 30-second timeout. —")
    assert case["expected_verified"] is False
    assert case["grounding_downgrades"][0]["claim"].startswith("rule AU: disputed")
    assert report["findings"][0]["action"] == "marked"
    # Marked once: a regeneration that restates the marker is not prefixed again.
    sr.apply_review(_plan(edge_cases=[case]), [{
        "kind": "unsupported_claim", "case_id": "edge_cases:0", "ac_id": "", "problem": "again", "evidence": ""}], {})
    assert case["expected"].count("(rule AU)") == 1


def test_wrong_step_mark_keeps_expected_verified():
    case = _case()
    sr.apply_review(_plan(happy_path=[case]), [{
        "kind": "wrong_step", "case_id": "happy_path:0", "ac_id": "", "problem": "No Settings tab.", "evidence": ""}], {})
    assert case["expected_verified"] is True


def test_passed_case_is_marked_not_rewritten():
    case = _case(title="Sign in with email")
    report = {}
    sr.apply_review(_plan(happy_path=[case]), [{
        "kind": "contradicts_code", "case_id": "happy_path:0", "ac_id": "", "problem": "p", "evidence": "e",
        "fix": {"steps": [], "expected": "Something else.", "expected_source": "a.ts:1"}}], report,
        protected_titles=frozenset({"Sign in with email"}))
    assert "Something else." not in case["expected"]
    assert "(rule AU)" in case["expected"]
    assert "already passed" in report["findings"][0]["reason"]


def test_missed_ac_adds_a_case_or_lists_the_gap():
    plan = _plan(happy_path=[_case()])
    report = {}
    counts = sr.apply_review(plan, [
        {"kind": "missed_ac", "case_id": "", "ac_id": "SK-1-AC3", "problem": "Export is untested.",
         "evidence": "AC3: user can export", "new_case": {
             "section": "edge_cases", "title": "Export the list", "steps": ["Open list", "Tap Export"],
             "expected": "A CSV downloads.", "covers_acs": ["SK-1-AC3"], "expected_source": "export.ts:40"}},
        {"kind": "missed_ac", "case_id": "", "ac_id": "SK-1-AC4", "problem": "Audit log untested.", "evidence": "AC4"},
    ], report)
    assert counts["added"] == 1 and counts["unplaced"] == 1
    added = plan.edge_cases[-1]
    assert added["title"] == "Export the list" and added["covers_acs"] == ["SK-1-AC3"]
    assert added["expected_verified"] is True and added["second_review"]["added"] is True
    assert {"title", "priority", "steps", "expected", "surface", "credentials",
            "expected_verified", "how_to_verify"} <= added.keys()
    gap = report["findings"][1]
    assert gap["title"] == "SK-1-AC4" and gap["action"] == "marked"


def test_unknown_case_id_is_listed_on_the_plan():
    report = {}
    counts = sr.apply_review(_plan(), [{
        "kind": "wrong_step", "case_id": "happy_path:9", "ac_id": "", "problem": "p", "evidence": "e"}], report)
    assert counts["unplaced"] == 1
    assert "named no case" in report["findings"][0]["reason"]


def test_ids_resolve_against_the_plan_the_reviewer_saw():
    # An added case must not shift which case a later finding names.
    first, second = _case("A"), _case("B")
    plan = _plan(happy_path=[first, second])
    sr.apply_review(plan, [
        {"kind": "missed_ac", "case_id": "", "ac_id": "AC9", "problem": "p", "evidence": "e",
         "new_case": {"title": "New", "steps": ["s"], "expected": "x", "covers_acs": ["AC9"]}},
        {"kind": "wrong_step", "case_id": "happy_path:1", "ac_id": "", "problem": "q", "evidence": ""},
    ], {})
    assert "(rule AU)" in second["expected"] and "(rule AU)" not in first["expected"]


class _FakeLLM:
    model = "claude-opus-5-5"

    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, []

    async def review_test_plan(self, source_content, plan_text):
        self.calls.append((source_content, plan_text))
        if self.error:
            raise self.error
        return self.result


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setattr(settings, "second_review_enabled", True)
    monkeypatch.setattr(settings, "second_review_model", "claude-fable-5-2")


def test_flag_off_does_nothing(monkeypatch):
    monkeypatch.setattr(settings, "second_review_enabled", False)
    llm, prov = _FakeLLM(result={"findings": []}), {}
    asyncio.run(sr.run_second_review(llm, _plan(happy_path=[_case()]), prov))
    assert llm.calls == [] and prov == {}


def test_run_records_summary_and_findings(enabled):
    case = _case()
    llm = _FakeLLM(result={"model": "claude-fable-5-2", "findings": [
        {"kind": "wrong_step", "case_id": "happy_path:0", "ac_id": "", "problem": "p", "evidence": "e"}]})
    prov = {}
    asyncio.run(sr.run_second_review(llm, _plan(happy_path=[case]), prov, label="SK-1"))
    assert llm.calls[0][0] == [{"type": "text", "text": "TICKET + DIFFS"}]
    assert prov["second_review"] == {"model": "claude-fable-5-2", "fixed": 0, "added": 0, "marked": 1,
                                     "unplaced": 0, "findings": 1, "by_kind": {"wrong_step": 1}}
    assert prov["plan_recheck"]["findings"][0]["rule"] == "AU"
    assert "critics_unavailable" not in prov


@pytest.mark.parametrize("llm,plan_kw,why", [
    (_FakeLLM(error=RuntimeError("529 overloaded")), {}, "529 overloaded"),
    (SimpleNamespace(model="claude-opus-5-5"), {}, "no second-model review"),
    (_FakeLLM(result={"findings": []}), {"source_content": None}, "sources were not kept"),
])
def test_review_that_did_not_run_is_reported(enabled, llm, plan_kw, why):
    prov = {}
    asyncio.run(sr.run_second_review(llm, _plan(happy_path=[_case()], **plan_kw), prov))
    assert why in prov["second_review"]["error"]
    assert any("rule AU" in g and "could not run" in g for g in prov["critics_unavailable"])


def test_same_model_as_generator_is_refused(enabled, monkeypatch):
    monkeypatch.setattr(settings, "second_review_model", "claude-opus-5-5")
    llm, prov = _FakeLLM(result={"findings": []}), {}
    asyncio.run(sr.run_second_review(llm, _plan(happy_path=[_case()]), prov))
    assert llm.calls == [] and "generator's own model" in prov["second_review"]["error"]


def test_tool_schema_is_a_valid_report_tool():
    schema = sr.REPORT_PLAN_REVIEW_TOOL["input_schema"]
    item = schema["properties"]["findings"]["items"]
    assert set(item["properties"]["kind"]["enum"]) == set(sr.KINDS)
    assert item["required"] == ["kind", "problem", "evidence"]
