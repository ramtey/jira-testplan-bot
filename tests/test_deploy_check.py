"""The sign-off deploy check: a fix that is not on the environment a sign-off
depends on is said before the sign-off, by name, and can only be passed over
with an explicit, recorded "proceed anyway".

What these tests hold:

* SK-2435 (plan 879): between 2026-12-09 09:05 and 16:16 UTC integ ran the
  feature build ``featureforms-reskin-climb-c78477f``, which does not contain
  files-ui #528's merge ``e5817ee``. A Pass to UAT then warns with the repo,
  the environment, the commit and what is deployed;
* with the fix on integ (``dev-8669c55``) there is no warning;
* a deploy state that could not be read is "couldn't confirm deploy", never
  "deployed" (memory: transient failure stated as fact);
* Approve & post and the workflow's Pass to UAT refuse to pass under a
  warning until the person says proceed anyway, record who and when, and say
  it in one line of the Jira comment. Nothing moves on its own.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from src.app import deploy_check, workflow_routes
from src.app.build_targets import build_targets
from src.app.config import settings
from src.app.main import app
from src.app.services import plan_service, uat_review, uat_runs
from src.app.services.uat_runs import RunRefused, _build_for
from src.app.services.uat_runs import read_ticket_builds as REAL_READ_TICKET_BUILDS
from tests.test_uat_review import TrackerJira, _finished_run, _transition
from tests.test_uat_runs import api, db  # noqa: F401
from tests.test_workflow_action_endpoint import _jira_stub

FIX = Path(__file__).parent / "fixtures" / "sk2435"
TICKET = json.loads((FIX / "ticket.json").read_text())
RESKIN_LINE = "files-ui fix e5817ee is not on integ (integ runs featureforms-reskin-climb-c78477f)"


def _state(name: str) -> list[dict]:
    return json.loads((FIX / name).read_text())["deploy_state"]


def _builds(deploy_state: list[dict], prs: list[dict] | None = None, **extra) -> dict:
    prs = prs if prs is not None else TICKET["pull_requests"]
    targets = build_targets(prs, None, deploy_state, [])
    return {"issue_type": "Story", "status": "In Testing", "dev_status_unavailable": False,
            "targets": targets, "builds": [_build_for(t, prs) for t in targets],
            "pr_count": len(prs), "deploy_errors": [], **extra}


RESKIN = "deploy_state_reskin_integ.json"
FIXED = "deploy_state_fix_on_integ.json"


@pytest.fixture(autouse=True)
def _integ(monkeypatch):
    monkeypatch.setattr(settings, "uat_test_env", "integ,integ-west")


def _reads(monkeypatch, payload):
    async def read(key, jira=None):
        if isinstance(payload, Exception):
            raise payload
        return payload
    monkeypatch.setattr(uat_runs, "read_ticket_builds", read)


# ---------------------------------------------------------------------------
# The check itself
# ---------------------------------------------------------------------------


def test_sk2435_replay_warns_with_repo_env_commit_and_what_is_deployed():
    r = deploy_check.evaluate(_builds(_state(RESKIN)), "uat")
    assert r["status"] == "warning" and r["needs_confirmation"]
    assert r["families"] == ["integ"]
    assert r["lines"] == [RESKIN_LINE]
    assert r["repos"][0]["envs"]["integ"]["deployed"][0]["tag"] == "featureforms-reskin-climb-c78477f"


def test_everything_deployed_shows_no_warning():
    r = deploy_check.evaluate(_builds(_state(FIXED)), "uat")
    assert r["status"] == "ok" and not r["needs_confirmation"]
    assert r["lines"] == [] and r["notes"] == []
    assert deploy_check.comment_line(r) is None


def test_the_tested_in_chips_choose_the_environments():
    # Tested on integ and staging: staging still runs the old hotfix.
    r = deploy_check.evaluate(_builds(_state(FIXED)), "uat", ["Integ", "Staging"])
    assert r["families"] == ["integ", "staging"]
    assert r["lines"] == ["files-ui fix e5817ee is not on staging (staging runs hotfixv2.56.4-f03c49e)"]


def test_ready_for_release_needs_staging_or_prod():
    r = deploy_check.evaluate(_builds(_state(FIXED)), "release")
    assert r["families"] == ["staging", "prod"]
    assert r["lines"] == ["files-ui fix e5817ee is not on staging or prod "
                          "(staging runs hotfixv2.56.4-f03c49e; prod runs hotfixv2.56.4-f03c49e)"]
    on_staging = [dict(d, included=True, prs=[dict(p, included=True) for p in d["prs"]])
                  if d["env"] == "staging" else d for d in _state(FIXED)]
    assert deploy_check.evaluate(_builds(on_staging), "release")["status"] == "ok"


@pytest.mark.asyncio
async def test_an_unreadable_deploy_state_is_couldnt_confirm_never_deployed(monkeypatch):
    _reads(monkeypatch, ConnectionError("vpn down"))
    r = await deploy_check.check("SK-2435", "uat")
    assert r["status"] == "unconfirmed" and r["needs_confirmation"]
    assert r["lines"] == ["couldn't confirm deploy: the deploy state could not be read (ConnectionError)"]

    # A copy whose values file could not be read, or whose compare failed.
    broken = [dict(d, error="could not read example-org/app-deployments/forms/files-ui/integ-west/values.yaml",
                   tag=None, deployed_commit=None, prs=[dict(p, included=None) for p in d["prs"]])
              if d["env"] == "integ" else d for d in _state(FIXED)]
    r = deploy_check.evaluate(_builds(broken), "uat")
    assert r["status"] == "unconfirmed"
    assert r["lines"] == ["couldn't confirm deploy of files-ui fix e5817ee on integ: could not read "
                          "example-org/app-deployments/forms/files-ui/integ-west/values.yaml"]
    assert not any("deployed" in line.split(":")[0] for line in r["lines"])


def test_dev_status_unavailable_is_unconfirmed():
    r = deploy_check.evaluate(_builds(_state(FIXED), dev_status_unavailable=True), "uat")
    assert r["status"] == "unconfirmed"
    assert "PRs could not be read" in r["lines"][0]


def test_a_repo_with_a_source_but_no_read_is_unconfirmed_not_unchecked():
    # read_ticket_builds says why a configured repo has no entries.
    r = deploy_check.evaluate(_builds([], deploy_errors=["the deploy state of example-org/files-ui "
                                                          "could not be read"]), "uat")
    assert r["status"] == "unconfirmed"
    assert r["lines"] == ["couldn't confirm deploy of files-ui fix e5817ee on integ: the deploy state "
                          "of example-org/files-ui could not be read"]


def test_no_deploy_source_is_said_but_needs_no_confirmation():
    r = deploy_check.evaluate(_builds([]), "uat")
    assert r["status"] == "ok" and not r["needs_confirmation"]
    assert r["notes"] == ["files-ui fix e5817ee: no integ deploy source is recorded, so its deploy was not checked"]


def test_app_store_builds_and_unmerged_prs():
    ios = dict(TICKET["pull_requests"][0], repository="example-org/forms-ios",
               files_changed=[{"filename": "App/Tabs.swift"}])
    r = deploy_check.evaluate(_builds([], prs=[ios]), "uat")
    assert r["status"] == "ok" and r["lines"] == [] and r["repos"][0]["state"] == "not_applicable"

    open_pr = dict(TICKET["pull_requests"][0], status="OPEN", head_sha="abc1234", merge_commit_sha=None)
    r = deploy_check.evaluate(_builds(_state(FIXED), prs=[open_pr]), "uat")
    assert r["status"] == "warning"
    assert r["lines"] == ["files-ui: example-org/files-ui #528 not merged, so the fix is on no environment"]


@pytest.mark.parametrize("label,family", [
    ("integ", "integ"), ("integ-west", "integ"), ("integ.integ-west", "integ"),
    ("integ (skysights-api)", "integ"), ("staging-east", "staging"), ("ss-prod-west", "prod"),
    ("prod", "prod"), ("ds-prod-west", "prod"), ("dev", None), ("qa", None),
])
def test_env_family(label, family):
    assert deploy_check.env_family(label) == family


@pytest.mark.asyncio
async def test_read_ticket_builds_says_why_a_configured_repo_has_no_entries(monkeypatch):
    class Issue:
        issue_type, status, development_info = "Story", "In Testing", {}

    class Jira:
        async def get_issue(self, key):
            return Issue()

    monkeypatch.setattr(uat_runs, "read_ticket_builds", REAL_READ_TICKET_BUILDS)
    monkeypatch.setattr(plan_service, "development_info_to_dict",
                        lambda d: {"pull_requests": TICKET["pull_requests"]})
    monkeypatch.setattr(plan_service, "_discover_deployments", AsyncMock(return_value={
        "deployments_repos": [], "deploy_sources": {}, "pipelines": {}, "errors": []}))
    monkeypatch.setattr(plan_service, "_read_deploy_state", AsyncMock(return_value=[]))
    monkeypatch.setattr(settings, "deploy_state_sources", {"example-org/files-ui": {"integ": "x/y/z"}})
    b = await uat_runs.read_ticket_builds("SK-2435", jira=Jira())
    assert b["deploy_errors"] == ["the deploy state of example-org/files-ui could not be read"]
    assert deploy_check.evaluate(b, "uat")["status"] == "unconfirmed"


# ---------------------------------------------------------------------------
# Approve & post in the UAT review
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_approve_pass_to_uat_under_a_warning_is_refused_until_proceed_anyway(db, monkeypatch):
    run = await _finished_run(db, monkeypatch)
    _reads(monkeypatch, _builds(_state(RESKIN)))
    deploy_check.clear_cache()
    jira, moves = TrackerJira(), []

    with pytest.raises(RunRefused) as refused:
        await uat_review.approve(db, run, next_step="pass-to-uat", notes=None,
                                 jira=jira, transition=_transition(moves))
    assert refused.value.code == "deploy_unconfirmed"
    assert refused.value.extra["deploy_check"]["lines"] == [RESKIN_LINE]
    assert RESKIN_LINE in refused.value.message
    # Nothing was written anywhere: not the run, not Jira, not the ticket.
    from src.app.repositories import uat_run_repository
    assert (await uat_run_repository.get(db, run.id)).status == "awaiting_review"
    assert jira.comments == [] and jira.uploads == [] and moves == []
    assert await db[deploy_check.OVERRIDES_COLLECTION].count_documents({}) == 0

    run = await uat_review.approve(db, run, next_step="pass-to-uat", notes=None, jira=jira,
                                   transition=_transition(moves), proceed_anyway=True,
                                   proceed_reason="integ is borrowed by the reskin branch")
    assert run.tracker["outcome"] == "posted" and moves == [("SK-1", "pass-to-uat")]
    override = run.review["deploy_check"]["override"]
    assert override["actor"]["kind"] == "human" and override["at"] and override["saved"]
    assert override["route"] == "uat_review" and override["run_id"] == run.id
    row = await db[deploy_check.OVERRIDES_COLLECTION].find_one({"ticket_key": "SK-1"})
    assert row["lines"] == [RESKIN_LINE] and row["reason"] == "integ is borrowed by the reskin branch"

    (_cid, text), = jira.comments
    deploy_lines = [line for line in text.splitlines() if "Deploy check" in line]
    assert len(deploy_lines) == 1
    assert RESKIN_LINE in deploy_lines[0] and "chose to proceed anyway" in deploy_lines[0]
    assert "Reason: integ is borrowed by the reskin branch" in deploy_lines[0]


@pytest.mark.asyncio
async def test_approve_with_everything_deployed_posts_without_a_deploy_line(db, monkeypatch):
    run = await _finished_run(db, monkeypatch)
    _reads(monkeypatch, _builds(_state(FIXED)))
    deploy_check.clear_cache()
    jira, moves = TrackerJira(), []
    run = await uat_review.approve(db, run, next_step="pass-to-uat", notes=None,
                                   jira=jira, transition=_transition(moves))
    assert run.tracker["outcome"] == "posted"
    assert run.review["deploy_check"]["status"] == "ok" and run.review["deploy_check"]["override"] is None
    (_cid, text), = jira.comments
    assert "Deploy check" not in text


@pytest.mark.asyncio
async def test_a_fail_back_under_a_warning_is_not_gated_but_says_it(db, monkeypatch):
    run = await _finished_run(db, monkeypatch)
    _reads(monkeypatch, _builds(_state(RESKIN)))
    deploy_check.clear_cache()
    jira, moves = TrackerJira(), []
    run = await uat_review.approve(db, run, next_step="fail-to-in-progress", notes="tabs wrap",
                                   jira=jira, transition=_transition(moves))
    assert run.tracker["outcome"] == "posted"
    (_cid, text), = jira.comments
    assert [line for line in text.splitlines() if "Deploy check" in line] == [
        f"**Deploy check:** {RESKIN_LINE}."]


@pytest.mark.asyncio
async def test_routes_deploy_check_and_approve_409(db, monkeypatch, api):
    run = await _finished_run(db, monkeypatch)
    _reads(monkeypatch, _builds(_state(RESKIN)))
    monkeypatch.setattr(uat_review, "JiraClient", TrackerJira)
    moved = []

    async def move(jira, key, action):
        moved.append(action)
        return {"action": action, "target_status": "Ready for UAT", "assigned_to": "Dev"}

    monkeypatch.setattr("src.app.workflow_routes.transition_and_assign", move)
    async with api as c:
        r = await c.get("/tickets/SK-1/deploy-check?step=uat")
        assert r.status_code == 200 and r.json()["lines"] == [RESKIN_LINE]
        r = await c.get("/tickets/SK-1/deploy-check?step=nope")
        assert r.status_code == 422
        r = await c.post(f"/uat-runs/{run.id}/approve", json={"next_step": "pass-to-uat"})
        assert r.status_code == 409 and r.json()["detail"]["error"] == "deploy_unconfirmed"
        assert r.json()["detail"]["deploy_check"]["lines"] == [RESKIN_LINE]
        assert moved == []
        r = await c.post(f"/uat-runs/{run.id}/approve",
                         json={"next_step": "pass-to-uat", "proceed_anyway": True})
        assert r.status_code == 200 and r.json()["tracker"]["outcome"] == "posted"
        assert r.json()["review"]["deploy_check"]["override"]["actor"]["kind"] == "human"
        assert moved == ["pass-to-uat"]


# ---------------------------------------------------------------------------
# The workflow's Pass to UAT
# ---------------------------------------------------------------------------


client = TestClient(app)
_PASS = {"override_missing_walkthrough": True, "override_reason": "backend only",
         "environments": ["Integ"]}


@pytest.fixture
def _workflow(monkeypatch):
    monkeypatch.setattr(settings, "workflow_project_prefixes", ["SK"])
    monkeypatch.setattr(workflow_routes.auto_post, "auto_post_own_plan", AsyncMock())


def test_pass_to_uat_under_a_warning_is_409_and_moves_nothing(monkeypatch, _workflow):
    _reads(monkeypatch, _builds(_state(RESKIN)))
    jira = _jira_stub()
    with patch("src.app.workflow_routes.JiraClient", return_value=jira):
        r = client.post("/issue/SK-2435/workflow/pass-to-uat", data={"payload": json.dumps(_PASS)})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["error_code"] == "deploy_unconfirmed"
    assert detail["deploy_check"]["lines"] == [RESKIN_LINE]
    jira.transition_issue.assert_not_awaited()
    jira.assign_issue.assert_not_awaited()
    jira.post_qa_pass_comment.assert_not_awaited()


def test_pass_to_uat_proceed_anyway_records_and_says_it(monkeypatch, _workflow, db):
    _reads(monkeypatch, _builds(_state(RESKIN)))
    monkeypatch.setattr(workflow_routes, "get_db", lambda: db)
    jira = _jira_stub()
    payload = {**_PASS, "summary": "Tabs scroll on one line",
               "override_deploy_check": True, "override_deploy_reason": "verified on a local build"}
    with patch("src.app.workflow_routes.JiraClient", return_value=jira):
        r = client.post("/issue/SK-2435/workflow/pass-to-uat", data={"payload": json.dumps(payload)})
    assert r.status_code == 200
    jira.transition_issue.assert_awaited_once()
    summary = jira.post_qa_pass_comment.await_args.args[2]
    deploy_lines = [line for line in summary.splitlines() if "Deploy check" in line]
    assert summary.startswith("Tabs scroll on one line")
    assert len(deploy_lines) == 1 and RESKIN_LINE in deploy_lines[0]
    assert "chose to proceed anyway" in deploy_lines[0]
    assert deploy_lines[0].endswith("Reason: verified on a local build")


@pytest.mark.asyncio
async def test_pass_to_uat_records_the_override(monkeypatch, db):
    _reads(monkeypatch, _builds(_state(RESKIN)))
    monkeypatch.setattr(workflow_routes, "get_db", lambda: db)
    from src.app.models import WorkflowActionRequest
    out = await workflow_routes._enforce_pass_to_uat_deploy_check(
        "SK-2435", WorkflowActionRequest(environments=["Integ"], override_deploy_check=True))
    row = await db[deploy_check.OVERRIDES_COLLECTION].find_one({"ticket_key": "SK-2435"})
    assert row["route"] == "workflow" and row["actor"]["kind"] == "human" and row["at"]
    assert row["lines"] == [RESKIN_LINE]
    assert "Deploy check:" in out.summary


def test_pass_to_uat_with_the_fix_deployed_needs_nothing(monkeypatch, _workflow):
    _reads(monkeypatch, _builds(_state(FIXED)))
    jira = _jira_stub()
    with patch("src.app.workflow_routes.JiraClient", return_value=jira):
        r = client.post("/issue/SK-2435/workflow/pass-to-uat", data={"payload": json.dumps(_PASS)})
    assert r.status_code == 200
    summary = jira.post_qa_pass_comment.await_args.args[2] or ""
    assert "Deploy check" not in summary


def test_comment_line_never_names_the_signer_by_email():
    result = {"status": "warning", "lines": ["files-ui fix abc is not on staging"]}
    line = deploy_check.comment_line(result, {"actor": {"name": None, "email": "qa.person@example.com"},
                                              "at": "2026-12-10T17:39:00"})
    assert "@" not in line and "The tester chose to proceed anyway" in line
    named = deploy_check.comment_line(result, {"actor": {"name": "Pat Q", "email": "pat@example.com"}})
    assert "Pat Q chose to proceed anyway" in named and "@" not in named
