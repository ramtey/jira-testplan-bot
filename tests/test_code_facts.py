"""Rule AR: a label, name, route, testID or enum value is never "setup" (SK-2017 plan 864)."""

from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.app import code_facts as cf
from src.app.deployed_env_checks import check_setup

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "sk2017"
INPUTS = json.loads((FIXTURE / "inputs.json").read_text())
REPO = INPUTS["repository"]
REPO_FILES = {str(p.relative_to(FIXTURE / "repo")): p.read_text()
              for p in (FIXTURE / "repo").rglob("*") if p.is_file()}
WEB_MAP = "apps/web/src/app/settings/lib/pdf-templates.ts"
EXPO_MAP = "apps/expo/src/utils/pdf-templates.ts"


class FakeGitHub:
    """Code search and file reads from the fixture; never the network."""

    def __init__(self, files: dict[str, str], *, search_error: Exception | None = None):
        self.files = files
        self.search_error = search_error
        self.searches: list[str] = []

    async def search_code_hits(self, query, scope, max_hits=8):
        self.searches.append(f"{query} {scope}")
        if self.search_error:
            raise self.search_error
        term = query.strip('"')
        return [{"repo": REPO, "path": p, "fragments": []} for p, t in self.files.items() if term in t][:max_hits]

    async def fetch_files_at_ref(self, repo, ref, paths, max_bytes=300_000):
        return {p: self.files[p] for p in paths if p in self.files}


def _plan() -> SimpleNamespace:
    obs = copy.deepcopy(INPUTS["observed_cases"])
    return SimpleNamespace(
        happy_path=[obs["happy_path:0"], obs["happy_path:1"]], edge_cases=[obs["edge_cases:0"]],
        integration_tests=[], security_negative_tests=[], regression_checklist=[], risks_and_gaps=[],
        shared_preconditions=copy.deepcopy(INPUTS["shared_preconditions"]))


def _line_of(path: str, needle: str) -> int:
    return next(i for i, line in enumerate(REPO_FILES[path].splitlines(), 1) if needle in line)


def _all_cases(plan):
    return plan.happy_path + plan.edge_cases


def _resolve(plan, github):
    report: dict = {}
    summary = asyncio.run(cf.resolve_code_fact_blocks(plan, report, repos=[REPO], github=github))
    check_setup(plan, report)  # rule AF, as the save-time re-check runs it
    return report, summary


# --- classification ---------------------------------------------------------------------

@pytest.mark.parametrize("need", [
    "The display name of template-1 in the template chooser",
    "The display name of template-1 is unconfirmed (owner: calculator engineering).",
    "the testID of the share button",
    "the label on the Use template button",
    "the route for the preview screen",
    "which template card is template-1 in the chooser",
])
def test_code_fact_needs(need):
    assert cf.is_code_fact(need)


@pytest.mark.parametrize("need", [
    "a second brokerage account",
    "a deactivated user",
    "an account with no subscription",
    "LaunchDarkly flag requireOnboardingName on for the test account",
    "a transaction record named Smith in Closed status",
    "credentials for the admin role",
    # Stored plans (2026-12-03 scan of plans 640-880): "copy" and mixed needs are data, not labels.
    "Readable copy of the marketing doc",
    "A chat showing suggestions with a copy icon",
    "File B owned by another user, shared with the tester, holding a signed copy",
    "Blocked until forms.documents.copyLibrary is provisioned and the test connection holds it",
    "Grantee setup and the route are unconfirmed.",
    "No-profile test user, plus the route paths confirmed from API_ROUTES.",
])
def test_provisioning_needs_stay_setup(need):
    assert not cf.is_code_fact(need)


def test_search_terms_pick_the_id_not_ordinary_words():
    assert cf.search_terms("The display name of template-1 in the chooser") == ["template-1"]
    assert cf.search_terms("label of `choose-template-use-button`")[0] == "choose-template-use-button"


# --- reading a label --------------------------------------------------------------------

def test_label_below_a_keyed_entry():
    hits = cf.find_labels(REPO_FILES[WEB_MAP], "template-1")
    assert hits == [(_line_of(WEB_MAP, 'label: "Template 1"'), "Template 1")]


def test_label_on_the_same_line():
    assert cf.find_labels(REPO_FILES[EXPO_MAP], "template-1") == [
        (_line_of(EXPO_MAP, '"template-1": { label'), "Template 1")]


def test_label_beside_an_id_field_and_a_direct_map():
    src = 'const T = [\n  {\n    id: "tab-reports",\n    title: "Reports",\n  },\n];\nconst M = { "k-1": "One" };\n'
    assert cf.find_labels(src, "tab-reports") == [(4, "Reports")]
    assert cf.find_labels(src, "k-1") == [(7, "One")]


def test_an_id_list_has_no_label():
    assert cf.find_labels(REPO_FILES["packages/api-types/src/shared/pdfTemplates.ts"], "template-1") == []


# --- SK-2017: the three blocked cases -----------------------------------------------------

def test_sk2017_blocks_released_with_the_label_cited():
    plan = _plan()
    report, summary = _resolve(plan, FakeGitHub(REPO_FILES))
    assert summary["found"] == 3 and summary["unverified"] == 0
    for case in _all_cases(plan):
        assert not case.get("blocked_by_setup"), case["title"]
        assert not case.get("required_setup")
        assert "BLOCKED BY SETUP" not in case["preconditions"]
        # The mobile case cites the mobile client's map.
        cite = f"{REPO}:{EXPO_MAP}:{_line_of(EXPO_MAP, '\"template-1\": { label')}"
        assert f'template-1 is shown as "Template 1" ({cite}' in case["preconditions"]
        assert any('template-1 ("Template 1")' in s for s in case["steps"])
        fact = case["code_facts"][0]
        assert fact["value"] == "Template 1" and fact["source"] == cite
    assert not [f for f in report["findings"] if f["rule"] == "AF"]
    assert len([f for f in report["findings"] if f["rule"] == "AR" and f["action"] == "fixed"]) == 3
    s2 = plan.shared_preconditions[0]["text"]
    assert "confirm it with engineering" not in s2 and '"Template 1"' in s2


def test_sk2017_found_in_another_client_when_the_target_client_has_no_map():
    """The case is mobile; only the web settings lib defines the label. Search every client."""
    files = {p: t for p, t in REPO_FILES.items() if p != EXPO_MAP}
    plan = _plan()
    _resolve(plan, FakeGitHub(files))
    cite = f"{REPO}:{WEB_MAP}:{_line_of(WEB_MAP, 'label: \"Template 1\"')}"
    for case in _all_cases(plan):
        assert not case.get("blocked_by_setup")
        assert case["code_facts"][0]["source"] == cite


def test_test_files_are_never_a_label_source():
    files = {p: t for p, t in REPO_FILES.items() if p not in (EXPO_MAP, WEB_MAP)}
    plan = _plan()
    _resolve(plan, FakeGitHub(files))
    case = plan.happy_path[0]
    assert "Not the label" not in json.dumps(case)
    assert case["code_facts"][0]["value"] is None


def test_not_in_any_repo_stays_runnable_with_the_label_unverified():
    files = {p: t for p, t in REPO_FILES.items() if p not in (EXPO_MAP, WEB_MAP)}
    plan = _plan()
    report, summary = _resolve(plan, FakeGitHub(files))
    assert summary["unverified"] == 3
    for case in _all_cases(plan):
        assert not case.get("blocked_by_setup")
        assert "BLOCKED BY SETUP" not in case["preconditions"]
        assert case["preconditions"].startswith("Label unverified (rule AR)")
        assert "maps \"template-1\" to a label" in case["preconditions"]
        assert any("template-1 (label unverified)" in s for s in case["steps"])
    assert not [f for f in report["findings"] if f["rule"] == "AF"]


def test_a_search_that_could_not_run_is_not_stated_as_absent():
    plan = _plan()
    _resolve(plan, FakeGitHub(REPO_FILES, search_error=RuntimeError("rate limited")))
    case = plan.happy_path[0]
    assert not case.get("blocked_by_setup")
    assert "could not finish" in case["preconditions"]
    assert "maps" not in case["preconditions"]
    assert case["code_facts"][0]["search_error"]


def test_one_search_per_term_across_cases():
    gh = FakeGitHub(REPO_FILES)
    _resolve(_plan(), gh)
    assert len(gh.searches) == 1


# --- the save-time guard (rule 4) and what stays blocked ------------------------------------

def test_guard_releases_a_code_fact_block_with_no_search_behind_it():
    plan = _plan()
    report: dict = {}
    check_setup(plan, report)  # the async step never ran
    for case in _all_cases(plan):
        assert not case.get("blocked_by_setup")
        assert "no repo search ran" in case["preconditions"]
        assert "BLOCKED BY SETUP" not in case["preconditions"]
    assert {f["rule"] for f in report["findings"]} == {"AR"}


def test_provisioning_is_still_blocked_and_kept_beside_a_released_label():
    case = {
        "title": "Second brokerage sees the template-1 PDF", "surface": "mobile",
        "preconditions": "Signed in.", "steps": ["Pick the template-1 card."], "expected": "PDF opens.",
        "required_setup": [
            {"need": "The display name of template-1", "status": "unconfirmed"},
            {"need": "A second brokerage account", "status": "unconfirmed", "how_to_get": "QA data owner"},
        ],
        "blocked_by_setup": "The display name of template-1 is unconfirmed; A second brokerage account is unconfirmed",
    }
    plan = SimpleNamespace(happy_path=[case], edge_cases=[], integration_tests=[], security_negative_tests=[])
    report: dict = {}
    asyncio.run(cf.resolve_code_fact_blocks(plan, report, repos=[REPO], github=FakeGitHub(REPO_FILES)))
    check_setup(plan, report)
    assert case["blocked_by_setup"] == "A second brokerage account is unconfirmed"
    assert [s["need"] for s in case["required_setup"]] == ["A second brokerage account"]
    assert case["preconditions"].startswith("BLOCKED BY SETUP (rule AF): A second brokerage account")
    assert '"Template 1"' in case["preconditions"]
    assert [f["rule"] for f in report["findings"]] == ["AR", "AF"]


def test_no_code_fact_no_change():
    case = {"title": "t", "steps": ["s"], "preconditions": "p",
            "required_setup": [{"need": "a deactivated user", "status": "unconfirmed"}]}
    plan = SimpleNamespace(happy_path=[case], edge_cases=[], integration_tests=[], security_negative_tests=[])
    gh = FakeGitHub(REPO_FILES)
    summary = asyncio.run(cf.resolve_code_fact_blocks(plan, {}, repos=[REPO], github=gh))
    assert summary["released"] == [] and gh.searches == []
