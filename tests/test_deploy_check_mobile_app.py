"""SK-3488: a change only in a monorepo's Expo app is a mobile build, not a deploy.

agent-coach holds an Expo app (``apps/agent-coach``) beside an API and two
Next.js apps that deploy to integ/staging/prod as containers. SK-3488's PRs
touched only the Expo app (plus a CI workflow in a set-aside PR). Its ``.tsx``
files made the repo read as ``web``, and ``apps/agent-coach`` is no
``_MOBILE_DIRS`` name, so the sign-off deploy check compared the fix with the
API and admin-ui deploys and asked for "proceed anyway" on both Pass to UAT
and Ready for Release.

The fixtures are the real read of 2026-12-31 (org renamed): the Jira dev-info
PRs, the deploy state and a subset of the repo tree at the fix commit.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from src.app import deploy_check, mobile_build
from src.app.build_targets import build_targets
from src.app.config import settings
from src.app.services import plan_service, uat_runs
from src.app.services.uat_runs import _build_for
from src.app.services.uat_runs import read_ticket_builds as REAL_READ_TICKET_BUILDS

FIX = Path(__file__).parent / "fixtures" / "sk3488"
TICKET = json.loads((FIX / "ticket.json").read_text())
DEPLOY_STATE = json.loads((FIX / "deploy_state.json").read_text())["deploy_state"]
TREE = json.loads((FIX / "agent_coach_tree.json").read_text())["tree"]
DEPLOYMENTS = ["example-org/app-deployments"]
APP = "example-org/agent-coach"
NOTE = ("agent-coach: the change is only in the mobile app (apps/agent-coach), which ships as a "
        "local/TestFlight mobile build, not a deploy, so no deploy was checked")


@pytest.fixture(autouse=True)
def _integ(monkeypatch):
    monkeypatch.setattr(settings, "uat_test_env", "integ,integ-west")


def _trees(monkeypatch, trees: dict[str, list[str] | None]) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    async def read(repo, ref):
        calls.append((repo, ref))
        return trees.get(repo)

    monkeypatch.setattr(mobile_build, "_read_app_tree", read)
    return calls


async def _builds(prs: list[dict], *, annotate: bool = True) -> dict:
    targets = build_targets(prs, None, DEPLOY_STATE, DEPLOYMENTS)
    if annotate:
        await mobile_build.annotate_mobile_apps(targets)
    return {"issue_type": "Story", "status": "In Testing", "dev_status_unavailable": False,
            "targets": targets, "builds": [_build_for(t, prs) for t in targets],
            "pr_count": len(prs), "deploy_errors": []}


def _repo(result: dict, repo: str) -> dict:
    return next(r for r in result["repos"] if r["repo"] == repo)


# ---------------------------------------------------------------------------
# The replay
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sk3488_without_the_app_read_is_the_reported_warning():
    """What pass-ticket saw: the Expo change compared with the container deploys."""
    b = await _builds(TICKET["pull_requests"], annotate=False)
    t = next(t for t in b["targets"] if t["repo"] == APP)
    assert t["platform"] == "web"
    for step in ("uat", "release"):
        r = deploy_check.evaluate(b, step)
        assert r["status"] == "warning" and r["needs_confirmation"]
        assert any("agent-coach fix 5c87631 is not on" in line for line in r["lines"])


@pytest.mark.asyncio
@pytest.mark.parametrize("step", ["uat", "release"])
async def test_sk3488_mobile_only_change_is_a_note_not_a_warning(monkeypatch, step):
    _trees(monkeypatch, {APP: TREE})
    b = await _builds(TICKET["pull_requests"])
    r = deploy_check.evaluate(b, step)
    assert r["status"] == "ok" and not r["needs_confirmation"]
    assert r["lines"] == []
    assert NOTE in r["notes"]
    assert _repo(r, APP)["state"] == "not_applicable"
    # The infra repo (docs + Terraform) is unchanged: said, never a warning.
    assert _repo(r, "example-org/infra-aws")["state"] == "not_checked"


@pytest.mark.asyncio
async def test_sk3488_through_read_ticket_builds(monkeypatch):
    """The real read sets ``mobile_app`` from the tree at the fix commit."""
    class Issue:
        issue_type, status, development_info = "Story", "In Testing", {}

    class Jira:
        async def get_issue(self, key):
            return Issue()

    calls = _trees(monkeypatch, {APP: TREE})
    monkeypatch.setattr(uat_runs, "read_ticket_builds", REAL_READ_TICKET_BUILDS)
    monkeypatch.setattr(plan_service, "development_info_to_dict",
                        lambda d: {"pull_requests": copy.deepcopy(TICKET["pull_requests"])})
    monkeypatch.setattr(plan_service, "_annotate_ticket_match", AsyncMock(return_value=None))
    monkeypatch.setattr(plan_service, "_discover_deployments", AsyncMock(return_value={
        "deployments_repos": DEPLOYMENTS, "deploy_sources": {}, "pipelines": {}, "errors": []}))
    monkeypatch.setattr(plan_service, "_read_deploy_state", AsyncMock(return_value=DEPLOY_STATE))
    b = await uat_runs.read_ticket_builds("SK-3488", jira=Jira())
    t = next(t for t in b["targets"] if t["repo"] == APP)
    assert t["mobile_app"]["only"] is True
    assert t["mobile_app"]["dirs"] == ["apps/agent-coach"]
    assert t["mobile_app"]["source"] == "tree"
    # Read at the fix commit; the infra repo (.md/.tf) is not read at all.
    assert calls == [(APP, "5c87631478dce85686cc9a500c84df8f122c1138")]
    r = deploy_check.evaluate(b, "uat")
    assert r["status"] == "ok" and NOTE in r["notes"]


# ---------------------------------------------------------------------------
# Mixed changes and failed reads
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_mixed_mobile_and_backend_change_still_checks_the_backend(monkeypatch):
    prs = copy.deepcopy(TICKET["pull_requests"])
    fix = next(p for p in prs if p["number"] == 219)
    fix["files_changed"].append({"filename": "apps/agent-coach-api/src/routes/feedback.ts"})
    _trees(monkeypatch, {APP: TREE})
    b = await _builds(prs)
    t = next(t for t in b["targets"] if t["repo"] == APP)
    assert t["mobile_app"]["only"] is False
    assert t["mobile_app"]["other"] == ["apps/agent-coach-api/src/routes/feedback.ts"]
    r = deploy_check.evaluate(b, "uat")
    assert r["status"] == "warning" and r["needs_confirmation"]
    assert any("agent-coach fix 5c87631 is not on integ" in line for line in r["lines"])
    assert any("mobile app part of the change (apps/agent-coach) ships as a local/TestFlight" in n
               for n in r["notes"])
    assert NOTE not in r["notes"]


@pytest.mark.asyncio
async def test_unread_tree_never_guesses_a_change_is_mobile(monkeypatch):
    """No tree: only ``_MOBILE_DIRS`` names count, so apps/agent-coach is
    checked as before (a warning to confirm), never noted by guess."""
    _trees(monkeypatch, {APP: None})
    b = await _builds(TICKET["pull_requests"])
    t = next(t for t in b["targets"] if t["repo"] == APP)
    assert t["mobile_app"] == {"dirs": [], "changed": [], "other": t["mobile_app"]["other"],
                               "only": False, "source": "paths"}
    assert deploy_check.evaluate(b, "uat")["status"] == "warning"


@pytest.mark.asyncio
async def test_tree_read_that_raises_falls_back_to_path_names(monkeypatch):
    async def boom(repo, ref):
        raise RuntimeError("socket closed")

    monkeypatch.setattr(mobile_build, "_read_app_tree", boom)
    prs = copy.deepcopy(TICKET["pull_requests"])
    for p in prs:
        for f in p["files_changed"]:
            f["filename"] = f["filename"].replace("apps/agent-coach/", "apps/expo/")
    b = await _builds(prs)
    t = next(t for t in b["targets"] if t["repo"] == APP)
    assert t["mobile_app"]["source"] == "paths" and t["mobile_app"]["dirs"] == ["apps/expo"]
    assert t["mobile_app"]["only"] is True
    assert deploy_check.evaluate(b, "uat")["status"] == "ok"


@pytest.mark.asyncio
async def test_native_and_non_js_targets_are_not_read(monkeypatch):
    calls = _trees(monkeypatch, {})
    targets = [{"repo": "example-org/ios-app", "platform": "ios", "changed": ["App/View.swift"]},
               {"repo": "example-org/infra", "platform": "unknown", "changed": ["env/ops/argo.tf"]}]
    await mobile_build.annotate_mobile_apps(targets)
    assert calls == []
    assert all("mobile_app" not in t for t in targets)


# ---------------------------------------------------------------------------
# The pieces
# ---------------------------------------------------------------------------


def test_app_dirs_from_tree_ignores_a_monorepo_root_eas_json():
    assert mobile_build.app_dirs_from_tree(TREE) == ["apps/agent-coach"]


def test_app_dirs_from_tree_single_app_repo_is_the_root():
    assert mobile_build.app_dirs_from_tree(["app.json", "eas.json", "src/App.tsx"]) == [""]
    assert mobile_build.app_dirs_from_tree(["package.json", "Dockerfile", "app.json"]) == []
    assert mobile_build.app_dirs_from_tree(
        ["node_modules/x/metro.config.js", "apps/web/next.config.ts"]) == []


def test_classify_change_leaves_ci_docs_and_outside_tests_out():
    c = mobile_build.classify_change(
        [".github/workflows/api-tests.yml", "README.md",
         "apps/agent-coach-api/tests/feedback.test.ts", "apps/agent-coach/app/index.tsx"],
        ["apps/agent-coach"])
    assert c == {"dirs": ["apps/agent-coach"], "changed": ["apps/agent-coach/app/index.tsx"],
                 "other": [], "only": True}


def test_classify_change_prefix_is_a_directory_not_a_string():
    """apps/agent-coach-api is a sibling, not inside apps/agent-coach."""
    c = mobile_build.classify_change(["apps/agent-coach-api/src/index.ts"], ["apps/agent-coach"])
    assert c["only"] is False and c["changed"] == [] and c["dirs"] == []


def test_mobile_only_entry_still_says_an_unmerged_pr():
    """A mobile PR that is not merged is in no build either: still a warning."""
    target = {"repo": APP, "commit": None, "platform": "web", "deploy": [], "gate": {},
              "mobile_app": {"dirs": ["apps/agent-coach"], "changed": ["apps/agent-coach/a.tsx"],
                             "other": [], "only": True}}
    entry = deploy_check._repo_entry(target, {"status": "pr_not_merged", "detail": "#9 is open"},
                                     ["integ"], "uat", [])
    assert entry["state"] == "not_deployed"
