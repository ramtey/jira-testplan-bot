"""n47: a mobile case's build answer comes from the app on the device, never a web deploy.

SK-3274 run 247: agent-calculator is a monorepo. Its web deploy (03e2983)
contained fix f4bb917, so the run read the repo as "included", and every Expo
case ran on a simulator app built at 3327c45, 171 commits before the fix.
Seven cases failed for a change that was not in the app.

These tests hold the per-surface rule:

* web deployed with the fix, app stale: mobile cases are Not Run wrong_build,
  web cases still run;
* app verified to contain the fix: mobile cases run (even while the web
  deploy lags);
* app unverified (no source configured, not installed, git error, an OTA
  update on the device, nobody checked): wrong_build, never "included".
"""

from __future__ import annotations

import json
import plistlib
import sqlite3
import subprocess
from pathlib import Path

import pytest
from mongomock_motor import AsyncMongoMockClient

from src.app import mobile_build
from src.app.config import settings
from src.app.db import crud
from src.app.db import mongo as db_mongo
from src.app.db.models.plan import PlanFormat
from src.app.db.models.run import RunStatus, RunType
from src.app.repositories import (
    plan_repository, run_repository, uat_run_repository, user_repository,
)
from src.app.services import uat_runs
from src.app.services.uat_runs import route_cases

REPO = "acme/calc"
FIX = "f4bb91775201f0ac2b9e94954840a65a96d6b278"
UDID = "SIMULATOR-UDID-0001"
BUNDLE = "com.acme.calc"

TARGET = {
    "repo": REPO, "commit": FIX, "platform": "web",
    "changed": ["apps/expo/src/components/PayorDropdown.tsx", "apps/web/src/pages/costs.tsx"],
    "deploy": [],
    "gate": {"prs": [{"number": 1543, "sha": FIX, "merged": True, "status": "MERGED", "repo": REPO}]},
}

WEB_INCLUDED = {"repo": REPO, "merge_commit": FIX, "platform": "web", "status": "included",
                "source": "deploy_state", "env": "integ-west (calc-web)", "deployed_commit": "03e2983",
                "detail": None}

MOBILE_CFG = {"kind": "simulator_app", "app_dir": "apps/expo", "bundle_id": BUNDLE}


def _profiles(cfg=MOBILE_CFG, devices_root=None):
    prof = {"repos": [REPO], "surfaces": ["mobile", "web_ui", "backend_http"], "agent": "qa-runner",
            "cwd": "/tmp", "settings": "/tmp/s.json", "context": {"simulator_udid": UDID}}
    if cfg is not None:
        prof["mobile_build"] = {**cfg, **({"devices_root": str(devices_root)} if devices_root else {})}
    return {"calc": prof}


CASES = [
    {"id": "happy_path:0", "title": "Payor selector reads as a button",
     "case": {"title": "Payor selector reads as a button", "surface": "mobile",
              "steps": ["Open PayorDropdown.tsx's selector"]}},
    {"id": "happy_path:1", "title": "Costs page shows the payor",
     "case": {"title": "Costs page shows the payor", "surface": "web_ui",
              "steps": ["Open apps/web/src/pages/costs.tsx"]}},
    # A bare regression item: no surface, only a title citing the app's file.
    {"id": "regression_checklist:0",
     "title": "Payor still changes. At risk via apps/expo/src/components/PayorDropdown.tsx:59",
     "case": "Payor still changes. At risk via apps/expo/src/components/PayorDropdown.tsx:59"},
]


def _verdict(status, detail="x", commit="3327c45"):
    return mobile_build.verdict(REPO, "calc", TARGET, status=status, source="simulator_app",
                                where=f"simulator SIMULATO app PilotDev-{commit}-release.app",
                                commit=commit, detail=detail, cfg=MOBILE_CFG)


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------


def test_web_deployed_but_app_stale_holds_only_the_mobile_cases():
    stale = _verdict("not_included", "the app was built from 3327c45, which lacks the fix")
    routing = route_cases(CASES, [TARGET], [WEB_INCLUDED], _profiles(), {("calc", REPO): stale})

    for cid in ("happy_path:0", "regression_checklist:0"):
        r = routing[cid]
        assert r["leg"] is None
        assert r["not_run"]["code"] == "wrong_build"
        assert "3327c45" in r["not_run"]["detail"] and "mobile build" in r["not_run"]["detail"]
        # The reviewer sees the app's answer, not the web deploy's "included".
        assert r["builds"][0]["source"] == "simulator_app"
        assert r["builds"][0]["status"] == "not_included"

    web = routing["happy_path:1"]
    assert web["leg"] == "calc" and web["not_run"] is None
    assert "builds" not in web


def test_app_verified_with_the_fix_runs_even_while_the_web_deploy_lags():
    web_lagging = {**WEB_INCLUDED, "status": "not_included",
                   "detail": "integ-west runs 0000000, which does not contain f4bb917"}
    ok = _verdict("included", "built from 9999999, which contains f4bb91775", commit="9999999")
    routing = route_cases(CASES, [TARGET], [web_lagging], _profiles(), {("calc", REPO): ok})

    assert routing["happy_path:0"]["leg"] == "calc"
    assert routing["happy_path:0"]["not_run"] is None
    assert routing["regression_checklist:0"]["leg"] == "calc"
    # The web case still waits for the web deploy.
    assert routing["happy_path:1"]["not_run"]["code"] == "waiting_for_build"


def test_unmerged_pr_still_wins_over_a_verified_app():
    ok = _verdict("included", commit="9999999")
    routing = route_cases(CASES[:1], [TARGET], [{**WEB_INCLUDED, "status": "pr_not_merged",
                                                 "detail": "acme/calc #1 not merged"}],
                          _profiles(), {("calc", REPO): ok})
    assert routing["happy_path:0"]["not_run"]["code"] == "pr_not_merged"


def test_expo_router_group_folder_still_marks_a_regression_item_mobile():
    """SK-3274's title-rep item: ``(dashboard)`` cuts the cited path short."""
    item = ("Title Rep: tapping outside still dismisses the keyboard. At risk via "
            "apps/expo/src/app/(dashboard)/title-rep.tsx:174-177")
    assert mobile_build.is_mobile_case({"title": item}, MOBILE_CFG)
    assert mobile_build.is_mobile_case({"title": item}, None)
    assert not mobile_build.is_mobile_case({"title": "Costs page loads (apps/web/src/pages/costs.tsx)"},
                                           MOBILE_CFG)


def test_nobody_checked_is_wrong_build_not_included():
    routing = route_cases(CASES, [TARGET], [WEB_INCLUDED], _profiles())
    nr = routing["happy_path:0"]["not_run"]
    assert nr["code"] == "wrong_build"
    assert "not checked" in nr["detail"]


def test_monorepo_without_a_mobile_source_is_held_not_read_from_its_web_deploy():
    """No ``mobile_build`` in the profile, but the change touches apps/expo."""
    import asyncio

    profiles = _profiles(cfg=None)
    mobile = asyncio.run(mobile_build.check_profiles(profiles, [TARGET]))
    assert mobile[("calc", REPO)]["source"] == "unconfigured"
    routing = route_cases(CASES, [TARGET], [WEB_INCLUDED], profiles, mobile)
    assert routing["happy_path:0"]["not_run"]["code"] == "wrong_build"
    assert "no mobile_build" in routing["happy_path:0"]["not_run"]["detail"]
    assert routing["happy_path:1"]["leg"] == "calc"


def test_native_app_repos_and_backend_only_changes_are_untouched():
    ios = {"repo": REPO, "commit": FIX, "platform": "ios", "changed": ["App/Payor.swift"], "deploy": []}
    api = {"repo": REPO, "commit": FIX, "platform": "backend", "changed": ["src/handlers/payor.ts"],
           "deploy": []}
    for t in (ios, api):
        assert mobile_build.needs_check(t, None) is False
        routing = route_cases(CASES[:1], [t], [{**WEB_INCLUDED, "status": "unverified"}],
                              _profiles(cfg=None))
        assert routing["happy_path:0"]["leg"] == "calc"
        assert routing["happy_path:0"]["not_run"] is None


# ---------------------------------------------------------------------------
# Reading the installed simulator app
# ---------------------------------------------------------------------------


def _install(root: Path, name="PilotDev-3327c45-release.app", bundle=BUNDLE, ota_status=None):
    app = root / UDID / "data/Containers/Bundle/Application/AAAA" / name
    app.mkdir(parents=True)
    (app / "Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": bundle}))
    if ota_status is not None:
        cont = root / UDID / "data/Containers/Data/Application/BBBB"
        (cont / "Library/Application Support/.expo-internal").mkdir(parents=True)
        (cont / ".com.apple.mobile_container_manager.metadata.plist").write_bytes(
            plistlib.dumps({"MCMMetadataIdentifier": bundle}))
        con = sqlite3.connect(cont / "Library/Application Support/.expo-internal/expo-v11.db")
        con.execute("CREATE TABLE updates (id BLOB, status INTEGER)")
        con.execute("INSERT INTO updates VALUES (x'01', 5)")
        if ota_status != 5:
            con.execute("INSERT INTO updates VALUES (x'02', ?)", (ota_status,))
        con.commit()
        con.close()
    return app


def _compare(status, behind=0):
    calls = []

    async def compare(repo, base, head):
        calls.append((repo, base, head))
        return None if status is None else {"status": status, "behind_by": behind, "ahead_by": 0}
    compare.calls = calls
    return compare


@pytest.mark.asyncio
async def test_stale_simulator_app_is_not_included(tmp_path):
    _install(tmp_path, ota_status=5)
    profiles = _profiles(devices_root=tmp_path)
    cmp = _compare("behind", 171)
    v = await mobile_build.check("calc", profiles["calc"], TARGET, compare=cmp)
    assert cmp.calls == [(REPO, FIX, "3327c45")]
    assert v["status"] == "not_included"
    assert v["deployed_commit"] == "3327c45"
    assert "171 commit(s) behind" in v["detail"]
    assert "PilotDev-3327c45-release.app" in v["env"]
    assert "f4bb91775" in v["fix"]
    nr = mobile_build.not_run_for(v)
    assert nr["code"] == "wrong_build"


@pytest.mark.asyncio
async def test_simulator_app_containing_the_fix_is_included(tmp_path):
    _install(tmp_path, name="PilotDev-9999999-release.app")
    v = await mobile_build.check("calc", _profiles(devices_root=tmp_path)["calc"], TARGET,
                                 compare=_compare("ahead"))
    assert v["status"] == "included"
    assert mobile_build.not_run_for(v) is None


@pytest.mark.parametrize("setup,expect", [
    ("missing", "is not installed"),
    ("no_sha", "does not say which commit"),
    ("ota", "EAS Update"),
    ("compare_failed", "GitHub compare failed"),
])
@pytest.mark.asyncio
async def test_unverified_simulator_app_is_never_included(tmp_path, setup, expect):
    if setup == "no_sha":
        _install(tmp_path, name="Pilot.app")
    elif setup == "ota":
        _install(tmp_path, ota_status=1)
    elif setup == "compare_failed":
        _install(tmp_path)
    v = await mobile_build.check("calc", _profiles(devices_root=tmp_path)["calc"], TARGET,
                                 compare=_compare(None if setup == "compare_failed" else "ahead"))
    assert v["status"] == "unverified"
    assert expect in v["detail"]
    assert mobile_build.not_run_for(v)["code"] == "wrong_build"


# ---------------------------------------------------------------------------
# A local checkout (dev client + Metro)
# ---------------------------------------------------------------------------


def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True,
                          text=True, env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
                                          "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e",
                                          "HOME": str(path), "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"}
                          ).stdout.strip()


@pytest.fixture
def checkout(tmp_path):
    repo = tmp_path / "calc"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "old")
    old = _git(repo, "rev-parse", "HEAD")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "fix")
    fix = _git(repo, "rev-parse", "HEAD")
    return repo, old, fix


@pytest.mark.asyncio
async def test_local_checkout_behind_the_fix_is_not_included(checkout):
    repo, old, fix = checkout
    _git(repo, "checkout", "-q", old)
    target = {**TARGET, "gate": {"prs": [{"number": 1, "sha": fix, "merged": True}]}}
    prof = _profiles(cfg={"kind": "local_checkout", "path": str(repo), "app_dir": "apps/expo"})["calc"]
    v = await mobile_build.check("calc", prof, target)
    assert v["status"] == "not_included"
    assert v["deployed_commit"] == old
    assert "merge --ff-only origin/main" in v["fix"]


@pytest.mark.asyncio
async def test_local_checkout_at_the_fix_is_included(checkout):
    repo, _old, fix = checkout
    target = {**TARGET, "gate": {"prs": [{"number": 1, "sha": fix, "merged": True}]}}
    prof = _profiles(cfg={"kind": "local_checkout", "path": str(repo)})["calc"]
    v = await mobile_build.check("calc", prof, target)
    assert v["status"] == "included", v


@pytest.mark.asyncio
async def test_local_checkout_missing_the_fix_object_is_not_included(checkout):
    repo, _old, _fix = checkout
    prof = _profiles(cfg={"kind": "local_checkout", "path": str(repo)})["calc"]
    v = await mobile_build.check("calc", prof, TARGET)  # FIX was never fetched here
    assert v["status"] == "not_included"
    assert "not fetched" in v["detail"]


@pytest.mark.parametrize("path_kind", ["missing", "not_git"])
@pytest.mark.asyncio
async def test_local_checkout_unreadable_is_unverified(tmp_path, path_kind):
    path = tmp_path / "nope"
    if path_kind == "not_git":
        path.mkdir()
    prof = _profiles(cfg={"kind": "local_checkout", "path": str(path)})["calc"]
    v = await mobile_build.check("calc", prof, TARGET)
    assert v["status"] == "unverified"
    assert mobile_build.not_run_for(v)["code"] == "wrong_build"


# ---------------------------------------------------------------------------
# A real round: the runner is never given a held mobile case
# ---------------------------------------------------------------------------


@pytest.fixture
def db(monkeypatch, tmp_path):
    client = AsyncMongoMockClient()
    database = client["testplan_test"]
    monkeypatch.setattr(db_mongo, "_client", client)
    monkeypatch.setattr(db_mongo, "_db", database)
    monkeypatch.setattr(db_mongo, "_supports_transactions", False)
    monkeypatch.setattr(settings, "qa_actor_email", "")
    monkeypatch.setattr(settings, "uat_evidence_root", str(tmp_path / "evidence"))
    return database


@pytest.mark.asyncio
async def test_round_records_wrong_build_and_gives_the_leg_only_web_cases(db, monkeypatch, tmp_path):
    body = {"happy_path": [c["case"] for c in CASES[:2]], "edge_cases": [], "integration_tests": [],
            "regression_checklist": [CASES[2]["case"]]}
    user = await user_repository.get_or_create_by_email(db, email="service@example.com")
    prun = await run_repository.create(db, user_id=user.id, run_type=RunType.test_plan, ticket_keys=["SK-1"],
                                       model="m", llm_provider="claude", status=RunStatus.ok)
    plan = await plan_repository.save_with_cases(db, run_id=prun.id, format=PlanFormat.json,
                                                 body=json.dumps(body), cases=[])
    plan.version = 1
    plan.jira_comment_id = "c1"
    from src.app.db.base import utcnow
    plan.posted_at = utcnow()
    await crud.save(db, plan)

    async def fake_read(key, jira=None):
        return {"issue_type": "Bug", "status": "In Testing", "dev_status_unavailable": False,
                "targets": [TARGET], "pr_count": 1, "builds": [WEB_INCLUDED]}
    monkeypatch.setattr(uat_runs, "read_ticket_builds", fake_read)

    async def fake_compare(repo, base, head):
        return {"status": "behind", "behind_by": 171, "ahead_by": 0}
    real_check = mobile_build.check_profiles

    async def check_profiles(profiles, targets, compare=None):
        return await real_check(profiles, targets, compare=fake_compare)
    monkeypatch.setattr(mobile_build, "check_profiles", check_profiles)
    _install(tmp_path / "devices", ota_status=5)

    run = await uat_runs.start_run(db, ticket_key="SK-1",
                                   profiles=_profiles(devices_root=tmp_path / "devices"))
    assert run.legs["calc"]["case_ids"] == ["happy_path:1"]
    results = await uat_run_repository.results_for_run(db, run.id)
    held = {r.case_id: r.not_run for r in results if r.status == "not_run"}
    assert held["happy_path:0"]["code"] == "wrong_build"
    assert held["regression_checklist:0"]["code"] == "wrong_build"
    assert "3327c45" in held["happy_path:0"]["detail"]

    view = await uat_runs.run_view(db, run)
    by_id = {c["id"]: c for c in view["cases"]}
    assert by_id["happy_path:0"]["builds"][0]["source"] == "simulator_app"
    assert by_id["happy_path:1"]["builds"][0]["source"] == "deploy_state"
