"""Rule AO: a regression line is "at risk via X" only if its feature reaches X.

Built from the SK-3219 shape (plan 798 v1, regression_checklist:0), sanitized in
tests/fixtures/sk3219: the PR changes the wrapper ``String.isValidEmail`` to
delegate to ``FieldValidator.validateEmail``, which it does not change. Sign-up
calls the wrapper; Bulk Fill calls ``validateEmail`` directly. Only Sign-up is
at risk. The plan listed Bulk Fill at 🔴 because it cited the changed file.
"""

import asyncio
import copy
import json
from pathlib import Path

from src.app.case_disposition import LOW_CONFIDENCE_KEY, route_out_of_uat
from src.app.models import TestPlan
from src.app.regression_call_paths import (
    NOT_AT_RISK_MARKER,
    UNTRACED_MARKER,
    called_names,
    changed_symbols,
    check_regression_call_paths,
)
from src.app.source_facts import read_source_index

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "sk3219"
INPUTS = json.loads((FIXTURE / "inputs.json").read_text())
REPO_DIR = FIXTURE / "repo"
REPO_FILES = {str(p.relative_to(REPO_DIR)): p.read_text() for p in REPO_DIR.rglob("*") if p.is_file()}

WRAPPER = "App/Models/Extensions/String+Additions.swift"
EDIT_VM = "App/Features/Contacts/EditContactFormViewModel.swift"
SIGNUP = "App/Features/Signup/SignupFormViewModel.swift"
BULK = "App/Features/BulkFill/Contacts/ContactsFieldView.swift"
RUN = " Steps: 1. Open the form. 2. Enter 'a@b' and submit. Expected: 'Enter a valid email address' is shown. " \
      "Check: the error under the email field."

# Feature A: calls the changed wrapper, with the chain.
SIGNUP_LINE = (f"🔴 Sign-up email validation — at risk via {WRAPPER}:8-9 (isValidEmail). "
               f"Chain: {SIGNUP}:6 → {WRAPPER}:8.{RUN}")
# Feature B, as plan 798 wrote it: cites the changed file, no chain, already marked as an assumption.
BULK_LINE = (f"🔴 Unverified — assumption (no code shows this): Bulk Fill contacts email validation — at risk via "
             f"{WRAPPER}:8-9, which now uses the same FieldValidator.validateEmail rule.{RUN}")
# The changed file is the feature's own code.
EDIT_LINE = f"🟡 Edit contact email validation — at risk via {EDIT_VM}:5 (validate).{RUN}"


class FakeGitHub:
    def __init__(self, unreadable=()):
        self.unreadable = set(unreadable)
        self.fetched: list[str] = []

    async def fetch_files_at_ref(self, repo, ref, paths, max_bytes=300_000):
        self.fetched += list(paths)
        return {p: REPO_FILES[p] for p in paths if p in REPO_FILES and p not in self.unreadable}

    async def list_tree(self, repo, ref):
        return sorted(REPO_FILES)


def _dev_info() -> dict:
    pr = copy.deepcopy(INPUTS["pull_request"])
    pr["files_changed"] = [{"filename": f, "status": "modified", "patch": p} for f, p in INPUTS["patches"].items()]
    return {"pull_requests": [pr]}


def _run(lines, *, github=None, protected=frozenset(), index="build"):
    github = github or FakeGitHub()
    dev = _dev_info()
    if index == "build":
        index = asyncio.run(read_source_index(github, dev["pull_requests"]))
    plan = TestPlan(happy_path=[], edge_cases=[], regression_checklist=list(lines))
    report: dict = {}
    result = asyncio.run(check_regression_call_paths(plan, [dev], report, index=index, github=github,
                                                     protected_titles=protected))
    routed = route_out_of_uat(plan, dev_infos=[dev], protected_titles=protected)
    return plan, routed, result, report


# --- the SK-3219 regression -----------------------------------------------------------

def test_only_the_feature_that_calls_the_changed_wrapper_is_at_risk():
    plan, routed, result, report = _run([SIGNUP_LINE, BULK_LINE, EDIT_LINE])

    assert plan.regression_checklist == [SIGNUP_LINE, EDIT_LINE]
    low = routed[LOW_CONFIDENCE_KEY]
    assert len(low) == 1
    assert "Bulk Fill" in low[0]["line"]
    assert low[0]["line"].startswith(NOT_AT_RISK_MARKER)
    assert "🔴" not in low[0]["line"]
    assert "uses FieldValidator.validateEmail" in low[0]["why"]
    assert "not changed by this PR" in low[0]["why"]
    assert BULK in low[0]["why"]
    assert result["kept"] == [0, 2] and result["not_at_risk"] == [1]
    assert any(f["rule"] == "AO" and f["action"] == "moved" for f in report["findings"])


def test_a_chain_through_the_direct_caller_of_the_unchanged_helper_is_not_at_risk():
    line = (f"🔴 Bulk Fill contacts email validation — at risk via {WRAPPER}:8 (isValidEmail). "
            f"Chain: {BULK}:7 → {WRAPPER}:8.{RUN}")
    plan, routed, result, _ = _run([line])
    assert plan.regression_checklist == []
    assert result["not_at_risk"] == [0]
    assert "uses FieldValidator.validateEmail, not changed by this PR" in routed[LOW_CONFIDENCE_KEY][0]["why"]


def test_naming_the_unchanged_symbol_as_the_risk_is_not_at_risk():
    line = f"🔴 Bulk Fill contacts email validation — at risk via {WRAPPER}:9 (FieldValidator.validateEmail).{RUN}"
    plan, routed, result, _ = _run([line])
    assert plan.regression_checklist == []
    assert result["not_at_risk"] == [0]
    assert "names validateEmail, which this PR did not change" in routed[LOW_CONFIDENCE_KEY][0]["why"]


def test_untraced_line_leaves_the_checklist_with_the_missing_hop_named_and_no_red():
    line = f"🔴 Login email validation — at risk via {WRAPPER}:8-9.{RUN}"
    plan, routed, result, _ = _run([line])
    assert plan.regression_checklist == []
    assert result["untraced"] == [0]
    moved = routed[LOW_CONFIDENCE_KEY][0]
    assert moved["line"].startswith(UNTRACED_MARKER) and "🔴" not in moved["line"]
    assert "missing hop" in moved["why"] and f"{WRAPPER}:8" in moved["why"] and "isValidEmail" in moved["why"]


def test_no_chain_but_the_area_files_call_the_changed_symbol_gets_the_chain_written_on():
    line = f"🔴 Signup form email validation — at risk via {WRAPPER}:8-9.{RUN}"
    plan, _, result, report = _run([line])
    assert result["chained"] == [0]
    assert len(plan.regression_checklist) == 1
    kept = plan.regression_checklist[0]
    assert kept.startswith("🔴 Signup form")
    assert f"Chain (found by re-check, rule AO): {SIGNUP}:6 (isValidEmail) → {WRAPPER}:8." in kept


def test_a_hop_that_does_not_call_the_next_is_untraced():
    # ContactsFieldView does not call SignupFormViewModel.submit.
    line = (f"🔴 Bulk Fill contacts — at risk via {WRAPPER}:8 (isValidEmail). "
            f"Chain: {BULK}:7 → {SIGNUP}:6 → {WRAPPER}:8.{RUN}")
    plan, routed, result, _ = _run([line])
    assert plan.regression_checklist == []
    assert result["untraced"] == [0]
    assert f"missing hop: {BULK} does not call submit" in routed[LOW_CONFIDENCE_KEY][0]["why"]


def test_the_target_is_the_changed_file_the_chain_ends_at_not_the_first_one_cited():
    # SK-2721 plan 881, regression line "Forms files list still loads": the PR
    # moved mapFormsError out of formsFiles.ts into formsErrors.ts, and the line
    # cited both changed files ("at risk via formsFiles.ts (mapFormsError moved
    # to formsErrors.ts)") with a chain ending at formsErrors.ts. Taking the
    # first cited file as the target appended it after the chain's real end,
    # checked the last hop backwards and moved the line out as Untraced.
    line = (f"🟡 Sign-up email validation — at risk via {EDIT_VM}:5 (validate moved next to {WRAPPER}:8). "
            f"Chain: {SIGNUP}:6 → {WRAPPER}:8.{RUN}")
    plan, routed, result, _ = _run([line])
    assert result["untraced"] == [] and result["not_at_risk"] == []
    assert plan.regression_checklist == [line]
    assert not routed[LOW_CONFIDENCE_KEY]


def test_unreadable_hop_is_unchecked_never_moved():
    plan, _, result, report = _run([SIGNUP_LINE.replace(SIGNUP, "App/Features/Signup/Missing.swift")],
                                   github=FakeGitHub())
    # Not in the tree: unreadable, so kept as written.
    assert len(plan.regression_checklist) == 1
    assert result["unchecked"] == [0]
    assert any("could not be read" in u for u in report["unchecked"])


def test_lines_qa_already_passed_are_never_touched():
    from src.app.services.plan_revision import _norm

    plan, routed, result, _ = _run([BULK_LINE], protected=frozenset({_norm(BULK_LINE)}))
    assert plan.regression_checklist == [BULK_LINE]
    assert routed[LOW_CONFIDENCE_KEY] == []


def test_no_source_index_is_reported_not_passed():
    plan, _, result, report = _run([BULK_LINE], index=None)
    assert any("rule AO" in n for n in report["not_run"])


# --- the parts ------------------------------------------------------------------------

def test_changed_symbols_are_the_enclosing_declarations():
    assert changed_symbols(INPUTS["patches"][WRAPPER], REPO_FILES[WRAPPER]) == {"isValidEmail"}
    assert changed_symbols(INPUTS["patches"][WRAPPER]) == {"isValidEmail"}  # from the patch alone
    assert changed_symbols(INPUTS["patches"][EDIT_VM], REPO_FILES[EDIT_VM]) == {"validate"}


def test_called_names_are_what_the_added_lines_call():
    assert called_names(INPUTS["patches"][WRAPPER]) == {"validateEmail": "FieldValidator.validateEmail"}


# --- found on real plans (stored-plan scan, 2026-11-25) ---------------------------------

def test_a_trailing_closure_call_is_not_a_swift_declaration_and_body_means_the_view():
    view = ("struct ResendView: View {\n    var body: some View {\n        VStack(spacing: 8) {\n"
            "            Text(title)\n        }\n    }\n}\n")
    patch = "@@ -3,3 +3,3 @@ struct ResendView: View {\n         VStack(spacing: 8) {\n-            Text(old)\n" \
            "+            Text(title)\n         }"
    assert changed_symbols(patch, view, "App/ResendView.swift") == {"ResendView"}


def test_callers_of_the_enclosing_function_reach_a_change_in_an_inner_one():
    hook = ("export function useStreamPlan(id) {\n  const retry = () => {\n    start(id)\n  }\n"
            "  return { retry }\n}\n")
    patch = "@@ -2,3 +2,3 @@ export function useStreamPlan(id) {\n   const retry = () => {\n-    begin(id)\n" \
            "+    start(id)\n   }"
    assert changed_symbols(patch, hook, "hooks/useStreamPlan.ts") == {"retry", "useStreamPlan"}


def test_csharp_methods_with_the_brace_on_the_next_line_are_declarations():
    cs = ("public class FilesQueryBuilder\n{\n    public IQueryable<File> BuildGranteeQuery(Guid userId)\n    {\n"
          "        return Files.Where(f => f.Grantee == userId);\n    }\n}\n")
    patch = "@@ -4,3 +4,3 @@ public class FilesQueryBuilder\n     {\n-        return Files;\n" \
            "+        return Files.Where(f => f.Grantee == userId);\n     }"
    assert changed_symbols(patch, cs, "Api/FilesQueryBuilder.cs") == {"BuildGranteeQuery"}


def test_a_file_cited_in_the_aside_is_not_a_named_symbol():
    line = (f"🔴 Sign-up email validation — at risk via {WRAPPER}:8 (caller {SIGNUP}:6). "
            f"Chain: {SIGNUP}:6 → {WRAPPER}:8.{RUN}")
    plan, _, result, _ = _run([line])
    assert result["kept"] == [0] and plan.regression_checklist == [line]


def test_a_one_file_chain_is_believed_unless_the_area_files_use_only_the_sibling():
    own = f"🟡 Contact form email — at risk via {EDIT_VM}:5 (validate). Chain: {EDIT_VM}:5.{RUN}"
    bulk = f"🟡 Bulk Fill contacts email — at risk via {WRAPPER}:8 (isValidEmail). Chain: {WRAPPER}:8.{RUN}"
    plan, routed, result, _ = _run([own, bulk])
    assert plan.regression_checklist == [own]
    assert result["not_at_risk"] == [1]
    assert "uses FieldValidator.validateEmail" in routed[LOW_CONFIDENCE_KEY][0]["why"]


def test_a_commonjs_export_is_a_declaration():
    js = "const slack = require('./slack')\n\nexports.handler = async (event) => {\n  await slack.post(event)\n  return 1\n}\n"
    patch = "@@ -3,3 +3,3 @@\n exports.handler = async (event) => {\n-  await slack.send(event)\n+  await slack.post(event)\n   return 1"
    assert changed_symbols(patch, js, "expire-packages/handler.js") == {"handler"}


def test_a_chain_that_names_no_file_is_untraced():
    line = f"🔴 Login email validation — at risk via {WRAPPER}:8 (isValidEmail). Chain: not traced.{RUN}"
    plan, routed, result, _ = _run([line])
    assert result["untraced"] == [0] and plan.regression_checklist == []
