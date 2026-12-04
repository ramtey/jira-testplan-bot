"""Rule AQ: a navigation step must take a route the app really offers.

The regression is SK-1323 (plan 831 v1, sanitized in tests/fixtures/sk1323):

* happy_path:2 "Continue onboarding until the personal-information step
  appears" after a fresh email sign-up. The onboarding hook opens that step
  only when flag requireOnboardingName is on AND first/last name are missing,
  and email sign-up always saves both names.
* edge_cases:1 "Without leaving the sheets, switch to Create Account" from
  Sign In. Sign In declares onSwitchToSignUp but never uses it. Rule P's critic
  said "cannot do this" without citing a file it read, and the step was kept.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.app import navigation_routes as nr
from src.app import surface_inputs as si
from src.app.case_disposition import route_out_of_uat
from src.app.llm_client import SYSTEM_PROMPT, TEST_CASE_SCHEMA

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "sk1323"
INPUTS = json.loads((FIXTURE / "inputs.json").read_text())
REPO = INPUTS["repository"]
REPO_DIR = FIXTURE / "repo"
FILES = {str(p.relative_to(REPO_DIR)): p.read_text() for p in REPO_DIR.rglob("*") if p.is_file()}

HOOK = "apps/coach/hooks/api/useStartOnboarding.ts"
SIGN_UP = "apps/coach/components/auth/SignUp.tsx"
SIGN_IN = "apps/coach/components/auth/SignIn.tsx"
IDENTIFY = "apps/coach/app/(app)/identify.tsx"
CARD = "apps/coach/components/home/WelcomeMessageCard.tsx"
ALL_READS = tuple((REPO, p) for p in (HOOK, SIGN_UP, SIGN_IN, IDENTIFY, CARD))

PRS = [{**INPUTS["pull_request"],
        "files_changed": [{"filename": f, "patch": p} for f, p in INPUTS["patches"].items()]}]
DEV = [{"pull_requests": PRS}]


def onboarding_case():
    return copy.deepcopy(INPUTS["observed_cases"]["happy_path:2"])


def sheet_switch_case():
    return copy.deepcopy(INPUTS["observed_cases"]["edge_cases:1"])


def plan(happy=(), edge=()):
    return SimpleNamespace(happy_path=list(happy), edge_cases=list(edge), integration_tests=[],
                           security_negative_tests=[], regression_checklist=[], risks_and_gaps=[])


class FakeGitHub:
    async def search_code_hits(self, query, scope):
        return [{"repo": REPO, "path": HOOK, "fragments": ["router.push"]}]

    async def fetch_files_at_ref(self, repo, ref, paths, *a, **k):
        return {p: FILES[p] for p in paths if repo == REPO and p in FILES}


class ScriptedLLM:
    """Reads the files it is told to, then reports the given verdicts."""

    model = "test"

    def __init__(self, verdicts, reads=ALL_READS, error=None, never_reports=False):
        self.verdicts, self.reads, self.error, self.never_reports, self.turn = verdicts, reads, error, never_reports, 0

    def _budget(self, *_a, **_k):
        return 4096

    def _effort_kwargs(self, *_a):
        return {}

    async def _post_messages(self, body, **_kw):
        if self.error:
            raise self.error
        self.turn += 1
        if self.turn == 1 and self.reads:
            return {"content": [{"type": "tool_use", "id": f"r{i}", "name": "read_file",
                                 "input": {"repo": r, "path": p}} for i, (r, p) in enumerate(self.reads)]}
        if self.never_reports:
            return {"content": [{"type": "text", "text": "thinking"}]}
        return {"content": [{"type": "tool_use", "id": "rep", "name": "report_navigation_routes",
                             "input": {"verdicts": self.verdicts}}]}


# --- what the real critic should say about the two observed cases ------------------------------

ONBOARDING_ROUTE = {
    "step": 1, "target": "user-info-personal onboarding step", "status": "conditional",
    "route_source": f"{REPO}:{HOOK}:16-17",
    "quote": 'router.push("/(app)/(protected)/(onboarding)/user-info-personal");',
    "how": "the onboarding hook pushes the name step on app start",
    "conditions": [{"condition": "flag requireOnboardingName on", "kind": "flag", "source": f"{REPO}:{HOOK}:12"},
                   {"condition": "first_name or last_name missing", "kind": "data", "source": f"{REPO}:{HOOK}:16"}],
    "precondition": "flag requireOnboardingName on; an account with no first/last name (Apple sign-in with the name hidden)",
    "tester_can_produce": True,
    "contradicted_by_case": {"why": "the case starts from an email sign-up, which always saves first and last name",
                             "source": f"{REPO}:{SIGN_UP}:30-33"},
    "alternate_entry": {"how": "Open coach-app://user-info-personal on the device", "source": f"{REPO}:apps/coach/app.json:1"},
}
ONBOARDING_REWRITE = {
    "steps": ["With flag requireOnboardingName on, sign in with Apple and choose Hide My Name, so the account has no first/last name.",
              "Wait for onboarding to open the personal-information step. Do not tap anything.",
              "Confirm the first name field is focused automatically, the keyboard is open, and the bar shows a greyed-out up arrow.",
              "Type a first name and tap the down arrow. Confirm the last name field gets focus and its down arrow is greyed out.",
              "Type a last name, tap the up arrow, and confirm first name gets focus with its value intact.",
              "Tap 'Done', then continue to the next step."],
    "preconditions": "flag requireOnboardingName on in the test environment; Apple ID test account never used with the app",
    "navigation_routes": [{"step": 2, "target": "user-info-personal", "source": f"{REPO}:{HOOK}:16-17",
                           "condition": "requireOnboardingName on AND first_name or last_name missing"}],
    "why": "email sign-up always saves the name, so only a name-less account reaches this step",
}
SHEET_SWITCH_ABSENT = {
    "step": 2, "target": "Create Account sheet", "status": "absent", "route_source": f"{REPO}:{SIGN_IN}:17-20",
    "unused_prop": "onSwitchToSignUp", "why": "Sign In renders no Create Account link",
}
SHEET_SWITCH_REWRITE = {
    "steps": ["Open Sign In, type an email, and use the arrows between Email and Password twice.",
              "Close the Sign In sheet, then tap Create Account on the welcome screen and tap its first name field.",
              "Use the down arrow through all four fields.",
              "Watch the sheet while tapping the arrows."],
    "navigation_routes": [{"step": 2, "target": "Create Account sheet", "source": f"{REPO}:{IDENTIFY}:21",
                           "condition": "none — always offered on the welcome screen"}],
    "why": "Sign In has no Create Account link; the welcome screen's button is the only way in",
}


def verdicts_for_both(**over):
    return [
        {"id": "happy_path:0", "client": "the mobile app (acme/coach-app)", "steps": [ONBOARDING_ROUTE],
         "rewrite": ONBOARDING_REWRITE, **over.get("happy", {})},
        {"id": "edge_cases:0", "client": "the mobile app (acme/coach-app)", "steps": [SHEET_SWITCH_ABSENT],
         "rewrite": SHEET_SWITCH_REWRITE, **over.get("edge", {})},
    ]


async def run(p, verdicts, **kw):
    return await nr.run_navigation_route_critic(ScriptedLLM(verdicts, **{k: v for k, v in kw.items()
                                                                         if k in ("reads", "error", "never_reports")}),
                                                FakeGitHub(), p, DEV,
                                                protected_titles=kw.get("protected_titles", frozenset()))


# --- detection -----------------------------------------------------------------------------------

@pytest.mark.parametrize("step, nav", [
    ("Continue onboarding until the personal-information (first/last name) step appears.", True),
    ("Without leaving the sheets, switch to Create Account and tap its first name field.", True),
    ("Switch from Sign In to Create Account.", True),
    ("Open the Create Account bottom sheet and tap the first name field.", True),
    ("Open Settings → Profile and tap the first name field.", True),
    ("Go to the Profile screen.", True),
    ("On the onboarding personal-info step, check that the field is visible.", True),
    ("Sign in with the name-less test account. Onboarding opens the name screen.", True),
    ("Wait for onboarding to open the personal-information step.", True),
    ("Confirm the keyboard shows the bar.", False),
    ("Type a first name and tap the down arrow.", False),
    ("Switch the toggle to On.", False),
    ("Open Sign In, type an email, and use the arrows.", False),
    ("Build check: confirm the build includes the change.", False),
    ("Unverified route (rule AQ) — not checked against x: Go to the Profile screen.", False),
])
def test_navigation_steps_are_detected(step, nav):
    assert nr.is_navigation_step(step) is nav


def test_rule_p_dispute_marker_is_recognised_as_written_by_rule_p():
    # The marker comes from rule P's own code, so the two passes cannot drift apart.
    case = sheet_switch_case()
    case["steps"][1] = case["steps"][1].split("(rule P): ", 1)[1]
    p = plan(edge=[case])
    items = si.collect_surface_items(p)
    si.apply_surface_verdicts(p, items, {"edge_cases:0": {
        "id": "edge_cases:0", "verdict": "not_performable", "client": "the mobile app", "reason": "no link",
        "steps": [{"step": 2, "kind": "action", "performable": False, "why": "SignIn has no Create Account link",
                   "source": f"{REPO}:{SIGN_IN}:40"}]}}, read_files=set())
    assert nr.disputed_steps(case) == {2: "SignIn has no Create Account link"}
    assert nr.strip_dispute(case["steps"][1]).startswith("Without leaving the sheets")


def test_prop_declared_but_unused_is_read_from_the_component_file():
    text = FILES[SIGN_IN]
    assert nr.prop_declared_but_unused(text, "onSwitchToSignUp") is True
    assert nr.prop_declared_but_unused(text, "onSwitchToForgotPassword") is False
    assert nr.prop_declared_but_unused(text, "onSomethingElse") is None


def test_quote_must_be_in_the_file_near_the_cited_line():
    texts = {(REPO, HOOK): FILES[HOOK]}
    good = 'router.push("/(app)/(protected)/(onboarding)/user-info-personal");'
    assert nr.quote_ok(f"{REPO}:{HOOK}:17", good, texts) is True
    assert nr.quote_ok(f"{REPO}:{HOOK}:2", good, texts) is False  # real line, wrong place
    assert nr.quote_ok(f"{REPO}:{HOOK}:17", 'router.push("/settings")', texts) is False
    assert nr.quote_ok(f"{REPO}:{SIGN_IN}:17", good, texts) is None  # not read: unknown, not false


# --- the SK-1323 regression ----------------------------------------------------------------------

@pytest.mark.asyncio
async def test_sk1323_neither_observed_step_is_saved_as_written():
    p = plan(happy=[onboarding_case()], edge=[sheet_switch_case()])
    changes, gap = await run(p, verdicts_for_both())
    assert gap is None
    assert changes["rewritten"] == ["happy_path:0", "edge_cases:0"]

    onboarding = p.happy_path[0]
    assert not any("Continue onboarding until" in s for s in onboarding["steps"])
    assert "requireOnboardingName" in onboarding["preconditions"]
    assert onboarding["navigation_routes"][0]["source"].endswith(f"{HOOK}:16-17")
    assert "first_name or last_name missing" in onboarding["navigation_routes"][0]["condition"]
    assert onboarding["route_check"]["status"] == "rewritten"
    assert onboarding["route_check"]["original_steps"][0].startswith("Continue onboarding until")
    assert "email sign-up, which always saves" in onboarding["route_check"]["reason"]
    # The pass criterion is never the critic's.
    assert onboarding["expected"] == onboarding_case()["expected"]

    switch = p.edge_cases[0]
    assert not any("Without leaving the sheets" in s for s in switch["steps"])
    assert "Close the Sign In sheet" in switch["steps"][1]
    assert "onSwitchToSignUp is declared but never used" in switch["route_check"]["reason"]

    assert {f["rule"] for f in changes["findings"]} == {"AQ"}
    # And the save-time check finds nothing left to flag.
    report: dict = {}
    assert nr.check_navigation_citations(p, report) == 0


@pytest.mark.asyncio
async def test_sk1323_no_reachable_rewrite_means_the_case_leaves_the_checklist():
    p = plan(edge=[sheet_switch_case()])
    changes, _ = await run(p, [{"id": "edge_cases:0", "steps": [SHEET_SWITCH_ABSENT],
                                "drop_reason": "no in-sheet switch exists"}])
    assert changes["routed_out"] == ["edge_cases:0"]
    case = p.edge_cases[0]
    assert case["reachability"]["reachable"] is False
    assert "rule AQ" in case["reachability"]["reason"]
    moved = route_out_of_uat(p, dev_infos=DEV)
    assert moved["moved"] and not p.edge_cases


@pytest.mark.asyncio
async def test_no_verdict_for_a_case_is_not_evidence_that_its_route_is_missing():
    # Live run: the critic reported, but nothing for this case. That is silence, not "no route".
    p = plan(happy=[onboarding_case()], edge=[sheet_switch_case()])
    changes, gap = await run(p, [{"id": "happy_path:0", "steps": [ONBOARDING_ROUTE], "rewrite": ONBOARDING_REWRITE}])
    assert gap is None and changes["rewritten"] == ["happy_path:0"] and not changes["routed_out"]
    assert p.edge_cases[0]["steps"][1].startswith("Not runnable as written (rule AQ)")


@pytest.mark.asyncio
async def test_an_empty_report_is_a_gap():
    p = plan(edge=[sheet_switch_case()])
    changes, gap = await run(p, [])
    assert "no usable verdicts" in gap and not changes["routed_out"]


def test_verdicts_passed_as_a_json_string_are_read():
    raw = {"verdicts": json.dumps([{"id": "happy_path:0", "steps": []}])}
    assert list(nr.parse_route_verdicts(raw)) == ["happy_path:0"]


@pytest.mark.asyncio
async def test_a_disputed_step_with_no_route_found_is_not_kept_as_written():
    # Rule 4: the critic answered but found nothing for the step rule P disputed.
    p = plan(edge=[sheet_switch_case()])
    changes, _ = await run(p, [{"id": "edge_cases:0", "steps": [{"step": 2, "status": "unverified"}]}])
    assert changes["routed_out"] == ["edge_cases:0"]
    assert "surface check says it cannot be done" in p.edge_cases[0]["reachability"]["reason"]


@pytest.mark.asyncio
async def test_a_disputed_step_whose_route_does_exist_is_cleared_and_named():
    case = sheet_switch_case()
    p = plan(edge=[case])
    route = {"step": 2, "target": "Create Account", "status": "unconditional",
             "route_source": f"{REPO}:{IDENTIFY}:21",
             "quote": '<Button onPress={() => setActiveSheet("signUp")}><Text>Create Account</Text></Button>',
             "how": "the welcome screen's Create Account button"}
    changes, _ = await run(p, [{"id": "edge_cases:0", "steps": [route]}])
    assert changes["confirmed"] == ["edge_cases:0"]
    step = p.edge_cases[0]["steps"][1]
    assert step.startswith("Without leaving the sheets") and "rule P" not in step
    assert f"{IDENTIFY}:21" in step


# --- conditional routes ------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_producible_condition_becomes_a_precondition_and_the_step_names_the_route():
    case = onboarding_case()
    case["preconditions"] = "Signed out."
    p = plan(happy=[case])
    route = {k: v for k, v in ONBOARDING_ROUTE.items() if k != "contradicted_by_case"}
    changes, _ = await run(p, [{"id": "happy_path:0", "steps": [route]}])
    assert changes["preconditioned"] == ["happy_path:0"]
    c = p.happy_path[0]
    assert "Route precondition for step 1 (rule AQ): flag requireOnboardingName on" in c["preconditions"]
    assert "only when flag requireOnboardingName on AND first_name or last_name missing" in c["steps"][0]
    assert c["navigation_routes"][0]["condition"].startswith("flag requireOnboardingName on")


@pytest.mark.asyncio
async def test_a_condition_no_tester_can_produce_uses_the_alternate_entry():
    p = plan(happy=[onboarding_case()])
    route = {**{k: v for k, v in ONBOARDING_ROUTE.items() if k != "contradicted_by_case"},
             "tester_can_produce": False, "alternate_entry": {"how": "Open coach-app://user-info-personal",
                                                              "source": f"{REPO}:{CARD}:14"}}
    changes, _ = await run(p, [{"id": "happy_path:0", "steps": [route]}])
    assert changes["alternate_entry"] == ["happy_path:0"]
    step = p.happy_path[0]["steps"][0]
    assert step.startswith("Open coach-app://user-info-personal (alternate entry, rule AQ")
    assert p.happy_path[0]["route_check"]["status"] == "checked"
    assert p.happy_path[0]["navigation_routes"][0]["alternate_entry"]["how"].startswith("Open coach-app://")


@pytest.mark.asyncio
async def test_contradicted_case_without_rewrite_falls_back_to_an_alternate_entry_that_works_with_its_setup():
    p = plan(happy=[onboarding_case()])
    route = {**ONBOARDING_ROUTE, "alternate_entry": {"how": "Open coach-app://user-info-personal",
                                                     "source": f"{REPO}:apps/coach/app.json:1",
                                                     "works_with_case_setup": True}}
    changes, _ = await run(p, [{"id": "happy_path:0", "steps": [route]}],
                           reads=ALL_READS + ((REPO, "apps/coach/app.json"),))
    assert changes["alternate_entry"] == ["happy_path:0"]
    assert p.happy_path[0]["steps"][0].startswith("Open coach-app://user-info-personal (alternate entry")


@pytest.mark.asyncio
async def test_an_alternate_entry_the_case_setup_also_blocks_is_not_used():
    # Live run 1: the critic offered the "Finish your profile" card, which shows only for an
    # empty profile — the same email sign-up that blocks the hook blocks the card.
    p = plan(happy=[onboarding_case()])
    for works in (False, None):
        p = plan(happy=[onboarding_case()])
        alt = {"how": "Tap the home screen's 'Finish your profile' card", "source": f"{REPO}:{CARD}:14"}
        if works is not None:
            alt["works_with_case_setup"] = works
        changes, _ = await run(p, [{"id": "happy_path:0", "steps": [{**ONBOARDING_ROUTE, "alternate_entry": alt}]}])
        assert changes["routed_out"] == ["happy_path:0"], works


# --- what a citation is worth --------------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_route_cited_from_an_unread_file_only_marks_the_step_unverified():
    p = plan(happy=[onboarding_case()])
    changes, _ = await run(p, [{"id": "happy_path:0", "steps": [ONBOARDING_ROUTE]}], reads=((REPO, SIGN_IN),))
    assert changes["unverified"] == ["happy_path:0"]
    c = p.happy_path[0]
    assert c["steps"][0].startswith("Unverified route (rule AQ) — not checked against")
    assert c["expected"] == onboarding_case()["expected"]  # the outcome on the screen under test stays
    assert c["route_check"]["unverified_steps"] == [1]


@pytest.mark.asyncio
async def test_a_quote_that_is_not_in_the_file_does_not_count():
    p = plan(happy=[onboarding_case()])
    route = {**ONBOARDING_ROUTE, "quote": "router.push('/(onboarding)/name')"}
    changes, _ = await run(p, [{"id": "happy_path:0", "steps": [route], "rewrite": ONBOARDING_REWRITE}])
    assert changes["unverified"] == ["happy_path:0"]
    assert not changes["rewritten"]


@pytest.mark.asyncio
async def test_unverified_names_the_file_it_should_have_been_checked_against():
    p = plan(happy=[onboarding_case()])
    await run(p, [{"id": "happy_path:0", "steps": [{"step": 1, "status": "unverified",
                                                    "should_check": f"{REPO}:{HOOK}"}]}])
    assert p.happy_path[0]["steps"][0].startswith(f"Unverified route (rule AQ) — not checked against {REPO}:{HOOK}:")


@pytest.mark.asyncio
async def test_an_absence_claim_the_file_contradicts_is_ignored():
    case = {"title": "Forgot Password from Sign In", "surface": "mobile", "expected": "The sheet opens.",
            "steps": ["Open Sign In and tap Forgot Password? to go to the Forgot Password sheet."]}
    p = plan(happy=[case])
    claim = {"step": 1, "status": "absent", "route_source": f"{REPO}:{SIGN_IN}:43",
             "unused_prop": "onSwitchToForgotPassword", "why": "no link"}
    changes, _ = await run(p, [{"id": "happy_path:0", "steps": [claim], "drop_reason": "no link"}])
    assert not changes["routed_out"] and changes["unverified"] == ["happy_path:0"]


@pytest.mark.asyncio
async def test_a_rewrite_whose_route_was_not_read_is_not_used():
    p = plan(edge=[sheet_switch_case()])
    bad = {**SHEET_SWITCH_REWRITE, "navigation_routes": [
        {"step": 2, "source": f"{REPO}:apps/coach/app/(app)/welcome.tsx:3", "condition": "none"}]}
    changes, _ = await run(p, [{"id": "edge_cases:0", "steps": [SHEET_SWITCH_ABSENT], "rewrite": bad}])
    assert changes["routed_out"] == ["edge_cases:0"] and not changes["rewritten"]


@pytest.mark.asyncio
async def test_a_note_on_a_non_navigation_step_citing_an_unread_file_is_dropped_not_fatal():
    # Live run 2: the rewrite was right, but a note on "Tap Done, then continue" cited an unread file.
    p = plan(happy=[onboarding_case()])
    rw = copy.deepcopy(ONBOARDING_REWRITE)
    rw["navigation_routes"].append({"step": 6, "source": f"{REPO}:apps/coach/app/(app)/(protected)/(onboarding)/"
                                                         "user-info-personal.tsx:22", "condition": "none"})
    changes, _ = await run(p, [{"id": "happy_path:0", "steps": [ONBOARDING_ROUTE], "rewrite": rw}])
    assert changes["rewritten"] == ["happy_path:0"]
    assert [e["step"] for e in p.happy_path[0]["navigation_routes"]] == [2]


@pytest.mark.asyncio
async def test_an_uncited_setup_contradiction_uses_a_backed_rewrite():
    # Live run 3: the critic said email sign-up saves the name but had not read SignUp.tsx.
    p = plan(happy=[onboarding_case()])
    route = {**ONBOARDING_ROUTE, "contradicted_by_case": {"why": "email sign-up saves the name",
                                                          "source": f"{REPO}:{SIGN_UP}"}}
    reads = tuple(r for r in ALL_READS if r[1] != SIGN_UP)
    changes, _ = await run(p, [{"id": "happy_path:0", "steps": [route], "rewrite": ONBOARDING_REWRITE}], reads=reads)
    assert changes["rewritten"] == ["happy_path:0"]


@pytest.mark.asyncio
async def test_an_uncited_setup_contradiction_without_rewrite_is_marked_not_trusted_either_way():
    p = plan(happy=[onboarding_case()])
    route = {**ONBOARDING_ROUTE, "contradicted_by_case": {"why": "email sign-up saves the name",
                                                          "source": f"{REPO}:{SIGN_UP}"}}
    reads = tuple(r for r in ALL_READS if r[1] != SIGN_UP)
    changes, _ = await run(p, [{"id": "happy_path:0", "steps": [route]}], reads=reads)
    c = p.happy_path[0]
    assert changes["unverified"] == ["happy_path:0"] and not changes["routed_out"]
    assert c["steps"][0].startswith("Unverified route (rule AQ)") and "email sign-up saves the name" in c["steps"][0]
    assert "Route precondition for step 1 (rule AQ)" in c["preconditions"]
    assert nr.check_navigation_citations(p, {}) == 0


@pytest.mark.asyncio
async def test_a_case_qa_already_passed_is_only_marked():
    case = sheet_switch_case()
    p = plan(edge=[case])
    changes, _ = await run(p, verdicts_for_both(), protected_titles=frozenset({case["title"]}))
    assert changes["marked"] == ["edge_cases:0"]
    assert p.edge_cases[0]["steps"][1].startswith("No route (rule AQ) — ")
    assert "reachability" not in p.edge_cases[0]


# --- the critic not running is never "no route" ---------------------------------------------------

@pytest.mark.asyncio
async def test_critic_failure_is_a_gap_and_never_drops_a_case():
    p = plan(happy=[onboarding_case()], edge=[sheet_switch_case()])
    changes, gap = await run(p, [], error=RuntimeError("boom"))
    assert "could not run (RuntimeError)" in gap and "rule AQ" in gap
    assert not changes["routed_out"] and not changes["rewritten"]
    assert p.happy_path[0]["steps"][0].startswith("Unverified route (rule AQ)")
    switch = p.edge_cases[0]
    assert switch["steps"][1].startswith("Not runnable as written (rule AQ) — the surface check says")
    assert "rule P" not in switch["steps"][1].split(":", 1)[0]
    assert switch["needs_manual_verification"] is True


@pytest.mark.asyncio
async def test_critic_that_never_reports_is_a_gap():
    p = plan(happy=[onboarding_case()])
    _, gap = await run(p, [], never_reports=True)
    assert gap and "rule AQ" in gap


@pytest.mark.asyncio
async def test_no_linked_prs_is_a_gap():
    p = plan(happy=[onboarding_case()])
    _, gap = await nr.run_navigation_route_critic(ScriptedLLM([]), FakeGitHub(), p, [{"pull_requests": []}])
    assert gap.startswith("no linked PRs")


def test_only_runnable_ui_cases_with_navigation_are_checked():
    api = {"title": "api", "surface": "backend_http", "steps": ["Go to the Profile screen."]}
    unit = {**onboarding_case(), "covered_by_unit_test": True}
    gone = {**onboarding_case(), "reachability": {"reachable": False}}
    no_nav = {"title": "t", "surface": "mobile", "steps": ["Type a name."]}
    items = nr.collect_route_items(plan(happy=[api, unit, gone, no_nav, onboarding_case()]))
    assert [i["id"] for i in items] == ["happy_path:4"]


# --- before save: every navigation step cites its route ------------------------------------------

def test_save_check_flags_navigation_steps_with_no_route_citation():
    case = onboarding_case()
    p = plan(happy=[case])
    report: dict = {}
    assert nr.check_navigation_citations(p, report) == 1
    assert case["steps"][0].startswith("Route not cited (rule AQ)")
    assert report["findings"][0]["rule"] == "AQ" and report["findings"][0]["action"] == "marked"
    # Idempotent.
    assert nr.check_navigation_citations(p, report) == 0


def test_save_check_accepts_a_file_line_citation_with_its_condition():
    case = onboarding_case()
    case["navigation_routes"] = [{"step": 1, "source": f"{REPO}:{HOOK}:16",
                                  "condition": "requireOnboardingName on AND name missing"}]
    assert nr.check_navigation_citations(plan(happy=[case]), {}) == 0
    no_condition = onboarding_case()
    no_condition["navigation_routes"] = [{"step": 1, "source": f"{REPO}:{HOOK}:16", "condition": ""}]
    no_line = onboarding_case()
    no_line["navigation_routes"] = [{"step": 1, "source": "unverified", "condition": "none"}]
    assert nr.check_navigation_citations(plan(happy=[no_condition, no_line]), {}) == 2


def test_recheck_before_save_runs_the_route_citation_check():
    from src.app.plan_recheck import recheck_before_save
    case = {**onboarding_case(), "how_to_verify": "On the device."}
    p = plan(happy=[case])
    report: dict = {}
    recheck_before_save(p, report)
    assert any(f["rule"] == "AQ" for f in report["findings"])


# --- prompt, schema, pipeline ---------------------------------------------------------------------

def test_prompt_and_schema_carry_rule_aq():
    assert "NAVIGATION ROUTE RULE AQ" in SYSTEM_PROMPT
    assert "(AQ)" in SYSTEM_PROMPT
    props = TEST_CASE_SCHEMA.get("properties", TEST_CASE_SCHEMA)
    assert "navigation_routes" in json.dumps(props)


@pytest.mark.asyncio
async def test_plan_service_records_route_changes_and_findings(monkeypatch):
    from src.app.services import plan_service

    async def fake(llm, github, test_plan, dev_infos, **kw):
        return ({"rewritten": ["edge_cases:0"], "findings": [{"rule": "AQ", "action": "fixed", "section": "edge_cases",
                                                               "title": "t", "reason": "r"}],
                 "usage": {"input_tokens": 1}}, "a gap")

    monkeypatch.setattr(plan_service, "run_navigation_route_critic", fake)
    provenance: dict = {}
    await plan_service._check_navigation_routes(None, plan(), DEV, provenance, exploration=None, label="SK-1")
    assert provenance["navigation_routes"]["rewritten"] == ["edge_cases:0"]
    assert provenance["critics_unavailable"] == ["a gap"]
    assert provenance["plan_recheck"]["findings"][0]["rule"] == "AQ"


def test_deploy_step_removal_shifts_navigation_route_steps():
    # evidence_checks drops a model-written deploy step 1; route citations must move up with the steps.
    from src.app import evidence_checks as ev
    case = {**onboarding_case(), "environment": "integ — https://app.example.test",
            "steps": ["Build check: confirm the deployed build includes the change."] + onboarding_case()["steps"],
            "navigation_routes": [{"step": 2, "source": f"{REPO}:{HOOK}:16", "condition": "flag on AND name missing"}]}
    p = plan(happy=[case])
    ev.enforce_deploy_precondition(p, commit="abc1234", top={})
    assert case.get("deploy_check_replaced") is True
    assert case["navigation_routes"][0]["step"] == 1
    assert nr.check_navigation_citations(p, {}) == 0


# --- shared preconditions are part of the case's setup (SK-1323 eval, 2026-12-04) ----------------
# A rule-AR-era eval run wrote the setup once as S3 ("a newly created test
# account … the way to reach this screen was not checked") and the case said
# only "Precondition: S1 and S3 passed". The critic never saw S3's text, so the
# email sign-up that blocks the name step went unchecked.

S3_NEW_ACCOUNT = ("A newly created test account that is on the onboarding personal-info screen (the one with "
                  "'First name' and 'Last name' inputs). Use a new account on a reserved test domain, e.g. "
                  "qa+sk1323-<n>@example.com. The way to reach this screen was not checked in code.")


def shared_plan(case):
    p = plan(happy=[case])
    p.shared_preconditions = [{"id": "S1", "text": "An iOS build containing c0ac4a1 with the software keyboard on."},
                              {"id": "S2", "text": "Signed out, on the Identify screen."},
                              {"id": "S3", "text": S3_NEW_ACCOUNT}]
    return p


def s3_case():
    case = onboarding_case()
    case["preconditions"] = "Precondition: S1 and S3 passed."
    return case


def test_the_critic_is_shown_the_shared_preconditions_a_case_relies_on():
    p = shared_plan(s3_case())
    items = nr.collect_route_items(p)
    assert [sp["id"] for sp in items[0]["shared"]] == ["S1", "S3"]
    msg = nr.build_route_message(items, PRS, None)
    assert "Shared precondition S3 (part of this case's setup): A newly created test account" in msg
    assert "Signed out, on the Identify screen" not in msg  # S2 is not this case's
    assert "shared precondition it relies on" in nr.ROUTE_SYSTEM_PROMPT
    assert "shared_precondition" in json.dumps(nr.REPORT_ROUTES_TOOL)


@pytest.mark.asyncio
async def test_a_route_blocked_by_a_shared_precondition_is_rewritten_without_it():
    p = shared_plan(s3_case())
    route = {**ONBOARDING_ROUTE, "contradicted_by_case": {
        "why": "S3 is a newly created email account, and email sign-up always saves first and last name",
        "source": f"{REPO}:{SIGN_UP}:30-33", "shared_precondition": "S3"}}
    changes, _ = await run(p, [{"id": "happy_path:0", "steps": [route], "rewrite": ONBOARDING_REWRITE}])
    assert changes["rewritten"] == ["happy_path:0"]
    case = p.happy_path[0]
    assert "S3" not in case["preconditions"] and case["preconditions"].startswith("Precondition: S1 passed.")
    assert "Route precondition (rule AQ): flag requireOnboardingName on" in case["preconditions"]
    assert case["route_check"]["dropped_shared_preconditions"] == ["S3"]
    assert "email sign-up always saves" in case["route_check"]["reason"]


@pytest.mark.asyncio
async def test_a_shared_precondition_named_only_in_the_why_is_also_dropped():
    p = shared_plan(s3_case())
    route = {**ONBOARDING_ROUTE, "contradicted_by_case": {
        "why": "S3's new email account always has a name", "source": f"{REPO}:{SIGN_UP}:30-33"}}
    await run(p, [{"id": "happy_path:0", "steps": [route], "rewrite": ONBOARDING_REWRITE}])
    assert p.happy_path[0]["route_check"]["dropped_shared_preconditions"] == ["S3"]


@pytest.mark.parametrize("pre, ids, out", [
    ("Precondition: S1 and S3 passed.", {"S3"}, "Precondition: S1 passed."),
    ("Precondition: S3 passed (top of plan). Signed in.", {"S3"}, "Signed in."),
    ("Precondition: Build check, S2 and S3 passed.", {"S2"}, "Precondition: Build check and S3 passed."),
    ("Precondition: S13 passed.", {"S1"}, "Precondition: S13 passed."),
    ("Precondition: S1 passed.", set(), "Precondition: S1 passed."),
])
def test_drop_shared_refs(pre, ids, out):
    assert nr.drop_shared_refs(pre, ids) == out
