"""Rule AT: prod remediations are confirmed from read-only evidence, never run by the tester (SK-3218)."""

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.app.prod_remediation import (
    MARK,
    check_prod_remediation,
    find_owner,
    find_remediations,
    is_prod_env,
    observation_title,
    write_step,
)

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "sk3218" / "inputs.json").read_text())
V1_CASE = FIXTURE["observed_cases"]["integration_tests:2"]
DEV_INFOS = [{"pull_requests": [{"author": "dev-agent", "title": "x"}]}]


def _ticket(**over):
    t = {"description": FIXTURE["description"], "comments": FIXTURE["comments"], "dev_infos": DEV_INFOS,
         "assignee": "qa-agent"}
    t.update(over)
    return t


def _plan(**sections):
    base = {k: [] for k in ("happy_path", "edge_cases", "integration_tests", "security_negative_tests",
                            "needs_spec_cases")}
    base.update({k: copy.deepcopy(v) for k, v in sections.items()})
    return SimpleNamespace(**base)


@pytest.mark.parametrize("env,expected", [
    ("ss-prod-east — https://integrations.example.invalid", True),
    ("prod-east — https://jobs.example.invalid", True),
    ("prod", True),
    ("production (us-east)", True),
    ("staging — https://staging.example.invalid", False),
    ("integ-east", False),
    ("pre-prod", False),
    ("non-prod staging", False),
    ("product catalog sandbox", False),
    ("", False),
    (None, False),
])
def test_is_prod_env(env, expected):
    assert is_prod_env(env) is expected


@pytest.mark.parametrize("step", [
    "Requeue each job (set status to pending, or retryCount 0 with nextRetryAt cleared).",
    "Check the jobs, then requeue each one.",
    "Set status to pending on job a01 in prod Mongo.",
    "db.jobs.updateOne({_id: 1}, {$set: {status: 'pending'}})",
    "Delete the test record from the prod table.",
    "Replay the failed webhooks from the DLQ.",
    "Run the backfill script against prod.",
    "UPDATE jobs SET status = 'pending' WHERE id = 1",
])
def test_write_steps(step):
    assert write_step(step)


@pytest.mark.parametrize("step", [
    "Confirm dev-agent requeued the jobs.",
    "Re-read each job after the requeue.",
    "For each job, check that status is completed.",
    "Open the partner listing and look at its documents.",
    "Do not edit fileName.",
    "Replay the walkthrough video.",
    "Run pnpm test in apps/jobs-api.",
    "Upload a document to the listing.",
    f"Not a tester step {MARK}: dev-agent performs this change on prod.",
    # Prod UI and API steps from stored plans (SK-2841, SK-2921) that the first matcher misread.
    "On each device, complete the reset in the browser with a valid new password, then sign in to the app with it.",
    "Unverified — not checked against the reset page's inputs (rule P): Enter each rejected row from test_data in "
    "both 'New password' and 'Confirm password' and attempt 'Reset password'. Record the message.",
    "Replay the verifyOtp request and record the status and body.",
    "Inspect the rendered page: confirm the heading 'Reset your password' and the 'New password' fields are present.",
    "Unverified — not checked against the web_ui surface's inputs (rule P): Record the exact action needed to enable "
    "prod alerting (who unpauses, and whether it is done by editing the rules file).",
    "Delete the second row in the fees list.",
    # Eval run 2: the step-grounding marker in front of a read-only step.
    "Unverified — label per ticket, not found in code (“pending” is not a string in job-service.ts; searched 3 "
    "file(s)): Find dev-agent's ticket or PR comment saying when the requeue ran and which fields it reset "
    "(status → 'pending').",
])
def test_read_steps(step):
    assert not write_step(step)


def test_find_remediations_on_the_sk3218_shape():
    items = find_remediations(FIXTURE["description"], FIXTURE["comments"])
    # The description's work item; the comment restating it is the same item, and the test retry in the
    # other comment ("we changed … and requeued it once") is history, not a work item.
    assert len(items) == 1
    assert items[0]["text"].startswith("Requeue the 4 stuck jobs after v2.4.1 ships")
    assert items[0]["count"] == 4
    assert len(items[0]["ids"]) == 4


def test_find_remediations_needs_prod_and_existing_data():
    assert find_remediations("Add a replay button to the walkthrough player.", []) == []
    assert find_remediations("Requeue the 4 stuck jobs after release.", []) == []  # no prod named anywhere
    assert find_remediations("In prod, add a Requeue button to the jobs page.", []) == []
    items = find_remediations("Backfill the missing listing ids for existing records in prod after it ships.", [])
    assert len(items) == 1


def test_owner_is_pr_author_then_assignee():
    assert find_owner(DEV_INFOS, "qa-agent") == ("dev-agent", "PR author")
    assert find_owner([{"development_info": {"pull_requests": [{"author": "dev-b"}]}}]) == ("dev-b", "PR author")
    assert find_owner([{"pull_requests": [{"author": None}]}], "assignee-a") == ("assignee-a", "ticket assignee")
    owner, how = find_owner([], None)
    assert "unidentified" in how and owner


def test_observation_title():
    assert observation_title("[Smoke] Requeue the 4 stuck prod jobs after v2 ships", "dev-agent") == \
        "[Smoke] Confirm dev-agent requeued the 4 stuck prod jobs after v2 ships"
    assert observation_title("Prod jobs are fixed", "dev-agent") == "Confirm dev-agent did this: prod jobs are fixed"
    assert observation_title("Confirm dev-agent requeued them", "x") == "Confirm dev-agent requeued them"


def test_v1_requeue_case_becomes_a_read_only_observation_case():
    plan, report = _plan(integration_tests=[V1_CASE]), {}
    assert check_prod_remediation(plan, report, _ticket()) == 1
    case = plan.integration_tests[0]
    assert case["title"] == "[Smoke] Confirm dev-agent requeued the 4 stuck prod jobs (a01–a04) after v2.4.1 ships"
    assert not [s for s in case["steps"] if write_step(s)]
    assert not any("set status" in s for s in case["steps"])
    # The write is recorded for the owner, never as a step, and marked unverified (rule 4).
    assert "set status to pending" in case["remediation"]["write_path"]
    assert case["remediation"]["write_path_verified"] is False
    assert "was not verified" in case["expected"]
    # Owner and deploy dependency (rule 2).
    assert case["remediation_owner"] == "dev-agent" and case["remediation"]["owner_source"] == "PR author"
    assert case["depends_on_deploy_check"] is True
    assert case["preconditions"].startswith(f"Depends on the prod deploy check {MARK}")
    assert "write access" not in case["credentials"].lower().replace("no prod write access", "")
    # Count every affected record, not only the ticket's 4 (rule 3).
    counts = [s for s in case["steps"] if "count every record" in s]
    assert len(counts) == 1 and "not only the ids the ticket names" in counts[0]
    assert "not only the 4 the ticket names" in case["expected"]
    assert case["remediation"]["failure_signature_unverified"] is True
    # The four named ids get a read-only status + log step.
    assert any("named record" in s and "000000000000000000000a04" in s for s in case["steps"])
    assert case["expected_verified"] is False
    assert report["findings"][0]["rule"] == "AT" and report["findings"][0]["action"] == "fixed"
    assert case["grounding_downgrades"][-1]["claim"].startswith("rule AT")
    assert report["prod_remediation"]["cases_added"] == []


def test_rewrite_is_idempotent():
    plan, report = _plan(integration_tests=[V1_CASE]), {}
    check_prod_remediation(plan, report, _ticket())
    once = copy.deepcopy(plan.integration_tests[0])
    assert check_prod_remediation(plan, {}, _ticket()) == 0
    assert plan.integration_tests[0] == once


def test_signature_from_the_generator_drives_the_count_step():
    case = copy.deepcopy(V1_CASE)
    case["remediation"] = {"failure_signature": {"message": "Error processing document upload job",
                                                 "field": "fileName", "value": "starts with 'St. Louis'"},
                           "window": "the last 30 days",
                           "write_path_source": "acme/upload-jobs:apps/jobs-api/src/repositories/base-job-repository.ts:18"}
    plan = _plan(integration_tests=[case])
    check_prod_remediation(plan, {}, _ticket())
    out = plan.integration_tests[0]
    count = next(s for s in out["steps"] if "count every record" in s)
    assert "in the last 30 days" in count and "Error processing document upload job" in count
    assert "fileName" in count and "did not identify" not in count
    assert out["remediation"]["write_path_verified"] is True
    assert "was not verified" not in out["expected"]
    assert "failure_signature_unverified" not in out["remediation"]


def test_existing_count_step_is_not_duplicated():
    case = copy.deepcopy(V1_CASE)
    case["steps"].append("In prod logs, count every job that failed with the same error since Nov 5.")
    plan = _plan(integration_tests=[case])
    check_prod_remediation(plan, {}, _ticket())
    assert sum("count every" in s for s in plan.integration_tests[0]["steps"]) == 1


def test_staging_write_cases_are_left_alone():
    staging = FIXTURE["observed_cases"]["edge_cases:0"]
    plan, report = _plan(edge_cases=[staging]), {}
    check_prod_remediation(plan, report, _ticket(description="", comments=[]))
    assert plan.edge_cases[0] == staging and not report.get("findings")


def test_unknown_env_with_a_prod_datastore_step_is_rewritten():
    case = {"title": "Reset the stuck job", "steps": ["Set status to pending on job a01 in uploads-prod.upload-jobs."],
            "expected": "The job completes."}
    plan, report = _plan(edge_cases=[case]), {}
    assert check_prod_remediation(plan, report, _ticket(description="", comments=[])) == 1
    out = plan.edge_cases[0]
    assert out["title"] == "Confirm dev-agent reset the stuck job"
    assert not [s for s in out["steps"] if write_step(s)]
    assert "the environment is not stated" in report["findings"][0]["reason"]


def test_prod_read_only_case_is_untouched():
    case = {"title": "Prod smoke: the listing shows the document", "environment": "ss-prod-east",
            "steps": ["Open the listing in prod.", "Look at its documents."], "expected": "One document."}
    plan, report = _plan(happy_path=[case]), {}
    check_prod_remediation(plan, report, _ticket(description="", comments=[]))
    assert plan.happy_path[0] == case and not report.get("findings")


def test_missing_remediation_case_is_added_from_the_ticket():
    plan, report = _plan(happy_path=[FIXTURE["observed_cases"]["happy_path:0"]]), {}
    assert check_prod_remediation(plan, report, _ticket()) == 1
    assert len(plan.happy_path) == 1  # nothing reordered
    added = plan.integration_tests[-1]
    assert added["title"] == "Confirm dev-agent requeued the 4 stuck jobs after v2.4.1 ships"
    assert added["observation_only"] and added["depends_on_deploy_check"]
    assert any("count every record" in s for s in added["steps"])
    assert not [s for s in added["steps"] if write_step(s)]
    assert report["prod_remediation"]["cases_added"] == [added["title"]]


def test_no_case_added_when_one_already_covers_the_remediation():
    confirm = {"title": "Confirm dev-agent requeued the stuck jobs", "environment": "prod-east",
               "steps": ["Find dev-agent's comment saying when the requeue ran.",
                         "In prod logs, count every job that failed with the same error since the first failure."],
               "expected": "All counted jobs completed."}
    plan, report = _plan(integration_tests=[confirm]), {}
    assert check_prod_remediation(plan, report, _ticket()) == 0
    assert len(plan.integration_tests) == 1


def test_recheck_before_save_runs_rule_at_first():
    from src.app.plan_recheck import recheck_before_save

    plan = _plan(integration_tests=[V1_CASE])
    plan.regression_checklist, plan.risks_and_gaps, plan.shared_preconditions = [], [], []
    report = {}
    recheck_before_save(plan, report, ticket=_ticket())
    assert report["findings"][0]["rule"] == "AT"
    assert not [s for s in plan.integration_tests[0]["steps"] if write_step(s)]
