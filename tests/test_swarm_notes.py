import pytest

from src.app import (
    build_commands, code_facts, deployed_env_checks, deployment_roles, endpoint_paths, first_rejection,
    fixture_state, navigation_routes, observable_expected, plan_recheck, platform_capabilities,
    reachability_checks, request_layers, scope_checks, second_review, surface_inputs, test_data_literals,
)
from src.app.services import swarm_handoff


@pytest.mark.parametrize(("annotated", "clean"), [
    (
        r"Press Enter. [Route (rule AQ): only when /^[1-9]\d*$/ is matched and signed in "
        "(from the explorer's note; I did not read __root.tsx myself). — files-ui:src/routes/[id].tsx:23] "
        "Check the address bar.",
        "Press Enter. Check the address bar.",
    ),
    (
        "Navigation happens (background-load-target.ts:1). Unverified — assumption: "
        "the fill page shows its error state. Record what renders.",
        "Navigation happens (background-load-target.ts:1). the fill page shows its error state. Record what renders.",
    ),
    (
        "Open the tab. (from the explorer’s note; the root route was not read) Check the title.",
        "Open the tab. Check the title.",
    ),
    (
        "Precondition: S1 and S2 passed. Route precondition for step 1 (rule AQ): A signed-in tab. "
        "Setup already covers that. Route precondition for step 2 (rule AQ): Owns envelope ENV_ID.",
        "Precondition: S1 and S2 passed.",
    ),
    (
        "Precondition: S1 passed. Route precondition for step 1 (rule AQ): Setup already covers it. "
        "Route precondition (rule AQ): Sign in with a new account.",
        "Precondition: S1 passed. Sign in with a new account.",
    ),
    (
        "Open Envelopes (alternate entry, rule AQ: the usual route needs onboarding (already completed); "
        "entry: files.tsx:23)",
        "Open Envelopes",
    ),
    (
        "The t value is a dummy. Unverified: whether auth-js reacts at runtime; if it signs you out, omit t=.",
        "The t value is a dummy. if it signs you out, omit t=.",
    ),
    (
        "Read the page (Unverified — not a whole name in the code; it has LoadingDialog).",
        "Read the page.",
    ),
    (
        "From testing note 42 (“Save (as draft)” not checked against the linked code): Tap Save.",
        "Tap Save.",
    ),
    (
        "Unverified — label per ticket, not found in code (Save: draft (form.tsx:3)): Tap Save.",
        "Tap Save.",
    ),
    (
        "Unverified — not found in the cited code (Save (form.tsx:3)): Tap Save.",
        "Tap Save.",
    ),
    (
        "Unverified — the surface check says web (acme/web) cannot do this (it has no key (F4)) "
        "but cited no file it read (rule P): Use the keyboard.",
        "Use the keyboard.",
    ),
    (
        "Re-traced from the code (rule Q): The corrected result is shown. "
        "Unverified — these steps do not reach it (rule Q): Retry — there is no retry in these steps.",
        "The corrected result is shown.",
    ),
    (
        "Unverified before-behaviour (rule T): the old code was unavailable — The heading changes.",
        "The heading changes.",
    ),
    (
        "No test asserts this (rule S) — from reading the code (app.test.ts:5): The heading changes.",
        "The heading changes.",
    ),
    (
        "Route not cited (rule AQ) — no routing code (file:line) and gating condition were given for this navigation: "
        "Open /forms.",
        "Open /forms.",
    ),
    (
        "Unverified route (rule AQ) — not checked against src/router.tsx:23: Open /forms.",
        "Open /forms.",
    ),
    (
        "Unverified row reference (rule AS) — the list is empty; refer to rows by name or as "
        '"the row you added" / "the last row": Open the newest row.',
        "Open the newest row.",
    ),
    (
        "Runs as: agent. Auth: a valid session. (rule AM: the route needs credentials — auth.ts:43; "
        "without them it answers 401 before the check this case is about runs.)",
        "Runs as: agent. Auth: a valid session.",
    ),
    (
        "[Forms risk profile · T1d] Allowlisted bulk-fill link to another account's envelope id",
        "Allowlisted bulk-fill link to another account's envelope id",
    ),
    (
        "  Check both names (Read: only). Use the exact text.\n  Keep this indent.  ",
        "  Check both names (Read: only). Use the exact text.\n  Keep this indent.  ",
    ),
    (
        "Unverified — assumption:   Keep this indent.  ",
        "  Keep this indent.  ",
    ),
])
def test_scrub_preserves_tester_text(annotated, clean):
    assert swarm_handoff.strip_notes(annotated) == clean
    assert swarm_handoff.annotation_scan({"text": clean}, "") == []


@pytest.mark.parametrize("prefix", [
    build_commands.COMMAND_MARKER,
    code_facts.FOUND_NOTE.format(term="saveButton", value="Save", cite="buttons.ts:1"),
    code_facts.UNVERIFIED_NOTE.format(need="button", why="no linked file names it"),
    deployed_env_checks.DEPLOY_RELEASED_NOTE.format(claim="Deploy location was unknown."),
    deployed_env_checks.EDGE_UNPINNED_MARKER,
    deployed_env_checks.FIELD_MARKER.format(why="the response fields were not read"),
    deployed_env_checks.LIMIT_PER_POD_MARKER.format(why="the counter is in memory."),
    deployed_env_checks.LIMIT_UNKNOWN_MARKER.format(why="the replica count is unknown"),
    deployed_env_checks.NOT_VISIBLE_MARKER.format(why="the field is internal"),
    deployed_env_checks.REPO_CLAIM_MARKER.format(verdict="Unverified", why="build files were not read"),
    deployed_env_checks.ROUTE_NOT_FOUND_MARKER.format(why="no <file>:<line> cited"),
    deployed_env_checks.ROUTE_UNCHECKED_MARKER.format(route="GET /health", searched="routes.ts:5"),
    deployed_env_checks.UNIT_ONLY_MARKER,
    deployment_roles.BUILD_MARKER.format(why="a different container holds the change"),
    deployment_roles.LOG_CONFIRM_MARKER.format(why="the container is not named"),
    deployment_roles.LOG_MARKER.format(why="logs come from the worker"),
    endpoint_paths.DISPUTED_MARKER.format(why="client and docs name different routes"),
    endpoint_paths.UNVERIFIED_MARKER.format(why="the router was not read"),
    first_rejection.MARKER.format(why="the first check was not read"),
    fixture_state.COUNT_MARKER.format(why="previous row count is unknown"),
    fixture_state.DATA_MARKER.format(why='the fixture says "low: value"'),
    fixture_state.DATA_UNCHECKED_MARKER.format(why="validation was not read"),
    fixture_state.SECTION_NA_MARKER.format(why="the flag is off"),
    fixture_state.SECTION_UNVERIFIED_MARKER.format(why="the flag is unknown"),
    navigation_routes.NO_ROUTE_MARKER.format(why="step 2: the app has no button (router.ts:23)"),
    navigation_routes.UNRESOLVED_MARKER.format(why="no key binding (F4)"),
    observable_expected.UNOBSERVABLE_MARKER,
    plan_recheck.BEFORE_RETRACED_LABEL,
    plan_recheck.CONTRADICTED_MARKER.format(why="the old result was wrong"),
    plan_recheck.RUNNABLE_MARKER.format(what="no steps"),
    plan_recheck.SIGNAL_MARKER,
    platform_capabilities.NA_MARKER.format(reason="available only on a tablet"),
    platform_capabilities.ONLY_ON_MARKER.format(device="iPad", reason="split view"),
    reachability_checks.CI_CONTRADICTED_MARKER.format(why="CI runs the test"),
    reachability_checks.CI_UNCITED_MARKER,
    reachability_checks.CI_UNCONFIRMED_MARKER.format(why="no config was cited"),
    reachability_checks.UNREACHABLE_MARKER + " there is no entrypoint —",
    request_layers.AUTH_FIRST_MARKER.format(where="auth.ts:6", status=401),
    request_layers.ORDER_MARKER.format(route="/health"),
    scope_checks.KNOWN_FAILURE_MARKER,
    scope_checks.PLATFORM_MARKER,
    scope_checks.PRE_EXISTING_LABEL,
    scope_checks.SCOPE_MARKER.format(repo="acme/web"),
    second_review.MARKER.format(problem="the heading was not observed"),
    surface_inputs.NOT_OBSERVABLE_MARKER.format(client="web", why="no heading (read the toast)"),
    surface_inputs.NOT_PERFORMABLE_MARKER.format(client="web", why="the feature is mobile"),
    surface_inputs.UNCHECKED_FOCUS_MARKER,
    test_data_literals.UNIT_MARKER.format(what="there is no fixture"),
])
def test_known_annotator_prefixes(prefix):
    text = "Open the tab."
    assert swarm_handoff.strip_notes(f"{prefix} {text}") == text


def test_regression_title_has_no_risk_prose_but_keeps_runnable_fields():
    source = ("🟡 Legacy /envelopes/<id>/fill still redirects — at risk via background-load.tsx:23. "
              "Chain: background-load.tsx:23 → legacy redirect (Untraced: missing hop). "
              "Runs as: signed-in agent. Steps: 1. Open /background-load. 2. Check the address bar. "
              "Expected: Ends on the fill page. Check: address bar. "
              "Chain (found by re-check, rule AO): caller.ts:2 (redirect) → route.ts:23.")
    case = swarm_handoff.case_entry({"id": "regression_checklist:1", "case": source}, "Forms integ")
    assert case == {
        "id": "regression_checklist:1",
        "title": ("Legacy /envelopes/<id>/fill still redirects Runs as: signed-in agent. "
                  "Steps: 1. Open /background-load. 2. Check the address bar. "
                  "Expected: Ends on the fill page. Check: address bar."),
        "steps": ["Open /background-load.", "Check the address bar."],
        "expected": "Ends on the fill page. Check: address bar.",
        "account_label": "Forms integ",
    }
    assert swarm_handoff.annotation_scan({"cases": [case]}, "") == []


@pytest.mark.parametrize("prefix", [
    "🔴 ",
    "🟡 ",
    "🟢 ",
    "Untraced (rule AO): call path was not read — ",
    "Not at risk from this change (rule AO): caller uses another function — ",
])
def test_regression_priority_and_ao_labels(prefix):
    source = prefix + "Reopen the form. Steps: 1. Open a record. Expected: The form opens."
    case = swarm_handoff.case_entry({"id": "regression_checklist:0", "case": source}, "Forms integ")
    assert case["title"] == source.removeprefix(prefix)
    assert case["steps"] == ["Open a record."]
    assert case["expected"] == "The form opens."


@pytest.mark.parametrize("marker", [
    "(rule ZZ)", "Unverified —", "Untraced", "at risk via", "explorer's note", "🟢", "🟡", "🔴",
])
def test_guard_catches_each_marker_in_both_payloads(marker):
    assert len(swarm_handoff.annotation_scan({"cases": [{"steps": [marker]}]}, marker)) == 2
