"""n43: a UAT run on another environment than UAT_TEST_ENV (SkySlope MCP on
staging-west beside integ-west).

A run may name its own environment (``testplan uat-run KEY --env staging``).
Its build answers are read from that environment's deployment, and each leg
runs its runner profile's ``envs`` override for it (staging hosts, staging
connector). A run with no environment is exactly what it was before.
"""

from __future__ import annotations

import json

import pytest

from src.app.config import settings
from src.app.services import uat_runs
from src.app.services.uat_runs import RunRefused
from src.cli.commands import uat_run_cmd
from tests.test_uat_runs import TARGETS, _build, _live_plan, db  # noqa: F401 (fixture)

MCP = "acme/assistant-mcp"

MCP_PROFILE = {
    "repos": [MCP], "surfaces": ["backend_http"], "agent": "qa-runner",
    "http_allowed_hosts": ["mcp-integ.example.com"], "http_allowed_methods": ["GET", "HEAD"],
    "context": {"read_only": "read-only leg", "mcp_connector": "Assistant_MCP_Integ",
                "host_source": "acme/deployments mcp/integ-west/values.yaml"},
    "envs": {"staging": {"http_allowed_hosts": ["mcp-staging.example.com"],
                         "context": {"mcp_connector": "Assistant_staging",
                                     "host_source": "acme/deployments mcp/staging-west/values.yaml"}}},
}


def _copy(env, included, tag):
    return {"repo": MCP, "env": env, "source": f"acme/deployments/mcp/{env}/values.yaml", "tag": tag,
            "deployed_commit": tag.rsplit("-", 1)[-1], "included": included, "error": None}


TARGET = {"repo": MCP, "commit": "c0d4fa3aaaa", "platform": "backend", "changed": ["src/tools/sale.ts"],
          "deploy": [_copy("integ-west", False, "main-527004b"), _copy("staging-west", True, "v0.1.2-c0d4fa3")]}
PRS = [{"repository": MCP, "number": 267, "status": "MERGED"}]


@pytest.fixture(autouse=True)
def integ_default(monkeypatch):
    monkeypatch.setattr(settings, "uat_test_env", "integ,integ-west")


# ------------------------------------------------------------------ profiles

def test_no_run_environment_leaves_the_profile_as_written():
    out = uat_runs.profile_for_env(MCP_PROFILE, None)
    assert out["http_allowed_hosts"] == ["mcp-integ.example.com"]
    assert out["context"]["mcp_connector"] == "Assistant_MCP_Integ"
    assert "envs" not in out


def test_a_staging_run_takes_the_staging_hosts_and_keeps_the_rest():
    out = uat_runs.profile_for_env(MCP_PROFILE, "staging")
    assert out["http_allowed_hosts"] == ["mcp-staging.example.com"]
    assert out["http_allowed_methods"] == ["GET", "HEAD"]
    assert out["context"] == {"read_only": "read-only leg", "mcp_connector": "Assistant_staging",
                              "host_source": "acme/deployments mcp/staging-west/values.yaml"}
    assert "envs" not in out


def test_a_cluster_name_matches_its_family_and_an_exact_key_wins():
    assert uat_runs.profile_for_env(MCP_PROFILE, "staging-west")["http_allowed_hosts"] == [
        "mcp-staging.example.com"]
    both = {**MCP_PROFILE, "envs": {"staging": {"http_allowed_hosts": ["a"]},
                                    "staging-east": {"http_allowed_hosts": ["b"]}}}
    assert uat_runs.profile_for_env(both, "staging-east")["http_allowed_hosts"] == ["b"]
    assert uat_runs.profile_for_env(both, "staging-west")["http_allowed_hosts"] == ["a"]
    # A prod run never borrows the staging override.
    assert uat_runs.profile_for_env(MCP_PROFILE, "prod")["http_allowed_hosts"] == ["mcp-integ.example.com"]


def test_a_staging_leg_without_an_override_is_blocked_not_run_on_integ_hosts():
    plain = {k: v for k, v in MCP_PROFILE.items() if k != "envs"}
    problem = uat_runs.profile_env_problem("mcp", plain, "staging")
    assert "no envs override for staging" in problem
    assert uat_runs.profile_env_problem("mcp", MCP_PROFILE, "staging") is None
    # Same family as UAT_TEST_ENV, or no run environment: nothing to override.
    assert uat_runs.profile_env_problem("mcp", plain, "integ-west") is None
    assert uat_runs.profile_env_problem("mcp", plain, None) is None


def test_a_bad_envs_block_is_a_profile_problem():
    assert "not an integ, staging or prod" in uat_runs.profile_env_problem(
        "mcp", {**MCP_PROFILE, "envs": {"qa-box": {}}}, None)
    assert "envs must map" in uat_runs.profile_env_problem("mcp", {**MCP_PROFILE, "envs": ["staging"]}, None)


def test_run_environment_names_are_checked():
    assert uat_runs.normalize_test_env(None) is None
    assert uat_runs.normalize_test_env(" ") is None
    assert uat_runs.normalize_test_env("staging, staging-west") == "staging,staging-west"
    with pytest.raises(RunRefused) as e:
        uat_runs.normalize_test_env("sandbox")
    assert e.value.code == "bad_test_env"
    with pytest.raises(RunRefused):
        uat_runs.normalize_test_env("integ,staging")


# ------------------------------------------------------------------ builds

def test_the_build_answer_reads_the_run_environment():
    integ = uat_runs._build_for(TARGET, PRS)
    assert integ["env"] == "integ-west" and integ["status"] == "not_included"
    staging = uat_runs._build_for(TARGET, PRS, "staging,staging-west")
    assert staging["env"] == "staging-west"
    assert staging["status"] == "included"
    assert staging["deployed_commit"] == "c0d4fa3"
    # The integ branch-line check (n30) is about integ builds only.
    assert "build_line" not in staging


def test_a_family_name_alone_finds_the_cluster_copy():
    assert uat_runs._build_for(TARGET, PRS, "staging")["env"] == "staging-west"


def test_no_copy_in_the_run_environment_says_which_setting_missed():
    only_integ = {**TARGET, "deploy": [TARGET["deploy"][0]]}
    out = uat_runs._build_for(only_integ, PRS, "staging")
    assert out["status"] == "unverified"
    assert "the run's environment staging" in out["detail"] and "UAT_TEST_ENV" not in out["detail"]
    assert "UAT_TEST_ENV=integ,integ-west" in uat_runs._build_for(
        {**TARGET, "deploy": [TARGET["deploy"][1]]}, PRS)["detail"]


# ------------------------------------------------------------------ runs

@pytest.mark.asyncio
async def test_a_staging_run_records_its_environment_and_reads_builds_there(db, monkeypatch):  # noqa: F811
    await _live_plan(db)
    seen = []

    async def fake_read(key, jira=None, test_env=None):
        seen.append(test_env)
        return {"issue_type": "Story", "status": "In Testing", "dev_status_unavailable": False,
                "targets": TARGETS, "pr_count": 2, "builds": [_build(t["repo"], "included") for t in TARGETS]}

    observed = []

    async def observe(*a, **kw):
        observed.append(a)
    from src.app.services import integ_waits
    monkeypatch.setattr(uat_runs, "read_ticket_builds", fake_read)
    monkeypatch.setattr(integ_waits, "safely", observe)
    profiles = {"api": {"repos": [TARGETS[1]["repo"]], "surfaces": ["backend_http"], "agent": "qa-runner",
                        "cwd": "/tmp", "settings": "/tmp/s.json",
                        "http_allowed_hosts": ["integ.example.com"],
                        "envs": {"staging": {"http_allowed_hosts": ["staging.example.com"]}}}}
    run = await uat_runs.start_run(db, ticket_key="SK-1", profiles=profiles, test_env="staging")
    assert run.test_env == "staging"
    assert seen == ["staging"]
    assert run.ticket_snapshot["environment"] == "staging"
    # Integ waits are about integ builds; a staging read is not recorded there.
    assert observed == []
    view = await uat_runs.run_view(db, run)
    assert view["test_env"] == "staging"


@pytest.mark.asyncio
async def test_a_run_without_an_environment_is_unchanged(db, monkeypatch):  # noqa: F811
    await _live_plan(db)
    seen = []

    async def fake_read(key, jira=None, test_env=None):
        seen.append(test_env)
        return {"issue_type": "Story", "status": "In Testing", "dev_status_unavailable": False,
                "targets": TARGETS, "pr_count": 2, "builds": [_build(t["repo"], "included") for t in TARGETS]}
    monkeypatch.setattr(uat_runs, "read_ticket_builds", fake_read)
    run = await uat_runs.start_run(db, ticket_key="SK-1", profiles={})
    assert run.test_env is None and seen == [None]
    assert run.ticket_snapshot["environment"] == "integ,integ-west"
    assert (await uat_runs.run_view(db, run))["test_env"] is None


@pytest.mark.asyncio
async def test_a_bad_environment_is_refused_before_anything_is_written(db, monkeypatch):  # noqa: F811
    await _live_plan(db)
    with pytest.raises(RunRefused) as e:
        await uat_runs.start_run(db, ticket_key="SK-1", profiles={}, test_env="sandbox")
    assert e.value.code == "bad_test_env"
    assert await db["uat_runs"].count_documents({}) == 0


# ------------------------------------------------------------------ runner

def _profile(tmp_path, **extra):
    s = tmp_path / "s.json"
    s.write_text("{}")
    return {**MCP_PROFILE, "cwd": str(tmp_path), "settings": str(s), **extra}


def test_the_prompt_names_the_run_environment_and_the_staging_connector(tmp_path):
    run = {"run_id": 9, "ticket_key": "SK-3475", "evidence_dir": str(tmp_path), "test_env": "staging"}
    prompt = uat_run_cmd.build_prompt(run, "mcp", uat_runs.profile_for_env(_profile(tmp_path), "staging"))
    assert "test_env: staging" in prompt
    assert "mcp_connector: Assistant_staging" in prompt
    assert "Assistant_MCP_Integ" not in prompt
    plain = uat_run_cmd.build_prompt({**run, "test_env": None}, "mcp", uat_runs.profile_for_env(
        _profile(tmp_path), None))
    assert "test_env:" not in plain and "mcp_connector: Assistant_MCP_Integ" in plain


def _capture_leg(tmp_path, monkeypatch, run, profile):
    captured = {}

    def run_leg(r, name, prof, **kw):
        captured["profile"] = prof
        return {"replayed": {"sent": 0, "refused": [], "still_spooled": 0}}

    posted = []
    monkeypatch.setattr(uat_run_cmd, "run_leg", run_leg)
    monkeypatch.setattr(uat_run_cmd, "_post", lambda path, payload, timeout=30: posted.append((path, payload)) or run)
    monkeypatch.setattr(uat_run_cmd, "guard_accounts", lambda: ([], None))
    uat_run_cmd.run_pending_legs(run, {"mcp": profile})
    return captured, posted


def test_a_staging_leg_runs_with_the_staging_allowlist(tmp_path, monkeypatch):
    run = {"run_id": 9, "ticket_key": "SK-3475", "evidence_dir": str(tmp_path), "test_env": "staging",
           "legs": {"mcp": {"status": "pending"}}}
    captured, _ = _capture_leg(tmp_path, monkeypatch, run, _profile(tmp_path))
    assert captured["profile"]["http_allowed_hosts"] == ["mcp-staging.example.com"]
    assert captured["profile"]["context"]["mcp_connector"] == "Assistant_staging"


def test_an_integ_leg_is_unchanged(tmp_path, monkeypatch):
    run = {"run_id": 9, "ticket_key": "SK-3475", "evidence_dir": str(tmp_path),
           "legs": {"mcp": {"status": "pending"}}}
    captured, _ = _capture_leg(tmp_path, monkeypatch, run, _profile(tmp_path))
    assert captured["profile"]["http_allowed_hosts"] == ["mcp-integ.example.com"]


def test_a_staging_leg_with_no_override_closes_blocked(tmp_path, monkeypatch):
    run = {"run_id": 9, "ticket_key": "SK-3475", "evidence_dir": str(tmp_path), "test_env": "staging",
           "legs": {"mcp": {"status": "pending"}}}
    plain = {k: v for k, v in _profile(tmp_path).items() if k != "envs"}
    captured, posted = _capture_leg(tmp_path, monkeypatch, run, plain)
    assert "profile" not in captured
    path, payload = posted[-1]
    assert path.endswith("/legs/mcp/finalize")
    assert payload["missing_code"] == "blocked_environment"
    assert "no envs override for staging" in payload["detail"]


def test_the_start_request_carries_the_environment(monkeypatch):
    sent = {}

    def post(path, payload, timeout=30):
        sent.update(payload)
        return {"run_id": 1, "ticket_key": "SK-1", "status": "awaiting_review", "builds": [], "legs": {},
                "cases": [], "plan_id": 1, "plan_version": 1, "counts": {}, "evidence_dir": "/tmp"}
    monkeypatch.setattr(uat_run_cmd, "_post", post)
    monkeypatch.setattr(uat_run_cmd, "load_profiles", lambda: {})
    uat_run_cmd.uat_run("SK-1", leg=None, dry_run=False, route_only=True, resume=None, repost=None,
                        env="staging")
    assert sent["test_env"] == "staging"
    sent.clear()
    uat_run_cmd.uat_run("SK-1", leg=None, dry_run=False, route_only=True, resume=None, repost=None, env=None)
    assert "test_env" not in sent


def test_profiles_file_example_parses():
    """The example profiles file stays valid JSON with the envs block."""
    from pathlib import Path

    data = json.loads((Path(__file__).resolve().parents[1] / "ops/uat/runner-profiles.example.json").read_text())
    assert any(isinstance(p.get("envs"), dict) for p in data.values() if isinstance(p, dict))
