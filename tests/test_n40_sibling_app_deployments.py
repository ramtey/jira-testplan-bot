"""A monorepo's web app deploys under ``<repo>-web``, not under the repo's name.

Why this file exists
--------------------
n40, reported on SK-3463 (plan 923), reproduced 2026-12-16. The change was
only under ``apps/web`` of the agent-calculator repo. The deployments repo
records that repo as four images, each with its own pipeline triggered by the
repo: ``agent-calculator`` (apps/server, the API), ``agent-calculator-web``
(apps/web), ``-admin`` and ``-title-ui``. Discovery matched the values
directory named exactly for the repo, stopped there, and the plan's host and
build check pointed web cases at the API host. The web app's own values file
(``agent-calculator-web/integ-west/values.yaml``) names the host the cases call
and the tag to check.

The layout below is that one with the names and hosts changed.
"""

from __future__ import annotations

import pytest

from src.app import build_targets as bt
from src.app.deploy_state import read_deploy_state, render_deploy_state

APP = "example-org/calc"
DEPLOY = "example-org/app-deployments"
MERGE = "a" * 40


def _pipeline(repo: str, image: str, dockerfile: str) -> str:
    return (f"spec:\n  arguments:\n    parameters:\n      - name: x\n        repoName: {repo}\n"
            f"      harborRepoName: {image}\n  templates:\n    - build:\n"
            f"                dockerfile: {dockerfile}\n    - deploy:\n"
            f"                app-name: {image}\n")


def _values(tag: str, host: str) -> str:
    return (f"app:\n  image:\n    tag: \"{tag}\"\nenvoy-host:\n  hosts:\n    - name: main\n"
            f"      host: {host}\n")


FILES = {
    "fnf/pipelines/calc/values.yaml": _pipeline("calc", "calc", "apps/server/Dockerfile"),
    "fnf/pipelines/calc-web/values.yaml": _pipeline("calc", "calc-web", "apps/web/Dockerfile"),
    "fnf/pipelines/calc-admin/values.yaml": _pipeline("calc", "calc-admin", "apps/admin/Dockerfile"),
    # Named like a sibling, built from another repo: not this repo's app.
    "fnf/pipelines/calc-legacy/values.yaml": _pipeline("calc-legacy", "calc-legacy", "Dockerfile"),
    "fnf/calc/integ.integ-west/values.yaml": _values("main-1111111", "calc-integ.example.com"),
    "fnf/calc/staging.staging-west/values.yaml": _values("main-1111111", "calc-staging.example.com"),
    "fnf/calc-web/integ-west/values.yaml": _values("main-2222222", "integ-pilot.example.com"),
    "fnf/calc-web/staging-west/values.yaml": _values("main-3333333", "staging-pilot.example.com"),
    "fnf/calc-admin/integ-west/values.yaml": _values("main-2222222", "integ-calc-admin.example.com"),
    "fnf/calc-legacy/integ-west/values.yaml": _values("main-4444444", "legacy.example.com"),
}
TREE = list(FILES) + ["fnf/calc/Chart.yaml", "fnf/calc/values.yaml", "fnf/calc-web/values.yaml"]

WEB_PR = {"repository": APP, "number": 1549, "url": "u", "status": "MERGED", "head_sha": "h",
          "merge_commit_sha": MERGE, "merged_at": "2026-12-15T00:00:00Z",
          "files_changed": [{"filename": f} for f in (
              "apps/web/src/components/calculator/desktop-closing-costs.tsx",
              "apps/web/src/components/calculator/desktop-calculator.module.css",
              "docs/prototype-differences.md")]}


class FakeGitHub:
    def __init__(self, files=None, tree=None, unreadable=()):
        self.files = FILES if files is None else files
        self.tree = TREE if tree is None else tree
        self.unreadable = set(unreadable)
        self.searches: list = []

    async def list_tree(self, repo, ref):
        return list(self.tree) if repo == DEPLOY else None

    async def search_code_hits(self, query, scope, max_hits=8):
        self.searches.append(query)
        return []

    async def fetch_files_at_ref(self, repo, ref, paths):
        return {p: self.files[p] for p in paths if p in self.files and p not in self.unreadable}

    async def compare_commits(self, repo, base, head):
        return {"status": "ahead", "behind_by": 0}

    async def latest_commit_for_path(self, repo, path):
        return None


async def _discover(gh, prs=None):
    prs = prs or [dict(WEB_PR)]
    found = await bt.discover_deployments(gh, prs, deployments_repos=[DEPLOY])
    return prs, found


@pytest.mark.asyncio
async def test_a_web_change_is_checked_on_the_web_apps_deployment_not_the_api():
    gh = FakeGitHub()
    prs, found = await _discover(gh)
    srcs = found["deploy_sources"][APP]
    assert srcs["integ-west (calc-web)"] == f"{DEPLOY}/fnf/calc-web/integ-west/values.yaml"
    # The repo-named copy stays, now known to be the API built from apps/server.
    assert srcs["integ.integ-west"] == f"{DEPLOY}/fnf/calc/integ.integ-west/values.yaml"
    assert found["deploy_services"][APP]["integ.integ-west"]["context"] == "apps/server"
    # A pipeline another repo triggers is not one of this repo's apps.
    assert not any("calc-legacy" in s for s in srcs.values())
    assert gh.searches == [] and found["errors"] == []

    state = await read_deploy_state(gh, prs, found["deploy_sources"], services=found["deploy_services"])
    by_env = {e["env"]: e for e in state}
    assert by_env["integ-west (calc-web)"]["ships"] is True
    assert by_env["integ.integ-west"]["ships"] is False
    assert by_env["integ-west (calc-admin)"]["ships"] is False

    targets = bt.build_targets(prs, [{"repo": APP, "platform": "web"}], state, found["deployments_repos"])
    chosen = bt.choose_deployments(targets[0], {"hosts": ["integ-pilot.example.com"]})
    assert [(d["env"], d["tag"], d["hosts"]) for d in chosen["primary"]] == [
        ("integ-west (calc-web)", "main-2222222", ["integ-pilot.example.com"])]
    assert "calc-web web app container (built from apps/web/Dockerfile)" in bt.deployable_label(targets[0])

    prompt = render_deploy_state(state)
    assert "integ-west (calc-web) · example-org/calc: runs main-2222222 — image calc-web" in prompt
    assert "SERVING: routes integ-pilot.example.com" in prompt
    assert "image calc (API container, built from apps/server/Dockerfile; does NOT ship this change" in prompt


@pytest.mark.asyncio
async def test_a_repo_with_one_image_is_read_as_before():
    files = {k: v for k, v in FILES.items() if "calc-web" not in k and "calc-admin" not in k}
    gh = FakeGitHub(files=files, tree=list(files))
    _, found = await _discover(gh)
    assert found["deploy_sources"][APP] == {
        "integ.integ-west": f"{DEPLOY}/fnf/calc/integ.integ-west/values.yaml",
        "staging.staging-west": f"{DEPLOY}/fnf/calc/staging.staging-west/values.yaml"}
    assert APP not in found["deploy_services"]


@pytest.mark.asyncio
async def test_an_unreadable_sibling_pipeline_is_an_error_not_a_missing_deployment():
    gh = FakeGitHub(unreadable={"fnf/pipelines/calc-web/values.yaml"})
    _, found = await _discover(gh)
    assert any("fnf/pipelines/calc-web/values.yaml" in e for e in found["errors"])
    # calc and calc-admin were still read, so the API copy is still placed.
    assert found["deploy_services"][APP]["integ.integ-west"]["service"] == "calc"


def test_sibling_pipelines_match_the_repo_name_and_its_dash_suffixes_only():
    tree = ["t/pipelines/calc/values.yaml", "t/pipelines/calc-web/values.yaml",
            "t/pipelines/calculator/values.yaml", "t/pipelines/other-calc-web/values.yaml",
            "t/calc-web/integ/values.yaml"]
    assert bt.find_sibling_pipelines(tree, "calc") == [
        "t/pipelines/calc-web/values.yaml", "t/pipelines/calc/values.yaml"]
