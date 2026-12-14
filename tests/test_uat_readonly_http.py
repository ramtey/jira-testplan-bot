"""n18: read-only runner legs. A profile's ``http_allowed_methods`` limits the
runner's ``http_request`` (GET/HEAD for the skyslope-mcp, broker-wrapped and
integ-pilot integ hosts), and a refused method is never sent."""

from __future__ import annotations

import json

import httpx
import pytest

from src.app.services import uat_runs
from src.cli.commands import uat_run_cmd
from src.uat_mcp import server as uat_mcp

READ_ONLY = {"repos": ["skyslope/skyslope-mcp"], "surfaces": ["backend_http"], "agent": "qa-runner",
             "http_allowed_hosts": ["mcp-integ.skyslope.com"], "http_allowed_methods": ["GET", "HEAD"]}


def _env(tmp_path, methods=frozenset({"GET", "HEAD"})):
    return {"api": "http://test", "run_id": "1", "leg": "skyslope-mcp", "evidence": str(tmp_path / "ev"),
            "hosts": {"mcp-integ.skyslope.com"}, "methods": set(methods)}


@pytest.fixture
def sent(monkeypatch):
    """Every request http_request actually sends, answered 200 in-process."""
    calls: list[httpx.Request] = []
    real = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json={"resource": "https://mcp-integ.skyslope.com/mcp"})

    def client(*a, **kw):
        kw.pop("follow_redirects", None)
        return real(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(uat_mcp.httpx, "AsyncClient", client)
    return calls


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE", "OPTIONS"])
async def test_a_read_only_leg_refuses_writes_before_sending(tmp_path, sent, method):
    out = await uat_mcp._http(_env(tmp_path), {"method": method, "url": "https://mcp-integ.skyslope.com/mcp",
                                               "body": {"jsonrpc": "2.0", "method": "tools/call"}})
    assert out["error"] == "method_not_allowed"
    assert "Nothing was sent" in out["message"] and "permission_denied" in out["message"]
    assert sent == []
    assert not (tmp_path / "ev" / "http").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "get", "HEAD"])
async def test_a_read_only_leg_sends_reads(tmp_path, sent, method):
    url = "https://mcp-integ.skyslope.com/.well-known/oauth-protected-resource/mcp"
    out = await uat_mcp._http(_env(tmp_path), {"method": method, "url": url, "label": "prm"})
    assert out["status"] == 200
    assert [(r.method, str(r.url)) for r in sent] == [(method.upper(), url)]
    assert json.loads(open(out["ref"]).read())["request"]["method"] == method.upper()


@pytest.mark.asyncio
async def test_the_host_check_still_comes_first(tmp_path, sent):
    out = await uat_mcp._http(_env(tmp_path), {"method": "GET", "url": "https://mcp.skyslope.com/mcp"})
    assert out["error"] == "host_not_allowed" and sent == []


@pytest.mark.asyncio
async def test_no_method_list_keeps_any_method(tmp_path, sent):
    """Existing profiles (mobile-api, files) set no list and keep writing."""
    out = await uat_mcp._http(_env(tmp_path, methods=()), {"method": "POST", "url": "https://mcp-integ.skyslope.com/x"})
    assert out["status"] == 200 and sent[0].method == "POST"


def test_env_reads_the_method_list(monkeypatch):
    monkeypatch.setenv("UAT_HTTP_ALLOWED_METHODS", " get, HEAD ,")
    assert uat_mcp._env()["methods"] == {"GET", "HEAD"}
    monkeypatch.delenv("UAT_HTTP_ALLOWED_METHODS")
    assert uat_mcp._env()["methods"] == set()


def test_the_run_index_tells_the_runner_it_may_only_read():
    run = {"run_id": 1, "leg": "skyslope-mcp", "legs": {"skyslope-mcp": {}}, "cases": [], "builds": []}
    index = uat_mcp.compact(run, hosts={"mcp-integ.skyslope.com"}, methods={"HEAD", "GET"})
    assert index["http_allowed_methods"] == ["GET", "HEAD"]
    assert uat_mcp.compact(run)["http_allowed_methods"] == []


def test_the_prompt_names_the_read_only_methods():
    run = {"ticket_key": "SK-3174", "run_id": 98, "evidence_dir": "/tmp/ev"}
    prompt = uat_run_cmd.build_prompt(run, "skyslope-mcp", READ_ONLY)
    assert "http_allowed_methods: GET, HEAD (read-only leg" in prompt
    assert "http_allowed_methods" not in uat_run_cmd.build_prompt(run, "files", {"agent": "qa-runner"})


def _profile(tmp_path, **extra):
    settings = tmp_path / "s.json"
    settings.write_text("{}")
    return {"agent": "qa-runner", "cwd": str(tmp_path), "settings": str(settings), **extra}


def test_profile_check_rejects_a_bad_or_empty_method_list(tmp_path):
    assert uat_run_cmd._check_profile("p", _profile(tmp_path, http_allowed_methods=["GET", "HEAD"])) is None
    assert uat_run_cmd._check_profile("p", _profile(tmp_path)) is None
    assert "http_allowed_methods" in uat_run_cmd._check_profile("p", _profile(tmp_path, http_allowed_methods=[]))
    assert "http_allowed_methods" in uat_run_cmd._check_profile("p", _profile(tmp_path, http_allowed_methods=["FETCH"]))


def test_the_leg_env_carries_the_method_list(tmp_path, monkeypatch):
    """run_leg hands the profile's methods to the MCP server it starts."""
    captured = {}

    class Stop(Exception):
        pass

    def popen(cmd, **kw):
        mcp = json.loads(open(cmd[cmd.index("--mcp-config") + 1]).read())
        captured.update(mcp["mcpServers"][uat_run_cmd.MCP_NAME]["env"])
        raise Stop

    monkeypatch.setattr(uat_run_cmd.subprocess, "Popen", popen)
    # The pre-push snapshot has no installed testplan-uat-mcp entry point.
    monkeypatch.setattr(uat_run_cmd, "_mcp_command", lambda: "/bin/true")
    run = {"run_id": 7, "ticket_key": "SK-3174", "evidence_dir": str(tmp_path / "ev")}
    with pytest.raises(Stop):
        uat_run_cmd.run_leg(run, "skyslope-mcp", _profile(tmp_path, **READ_ONLY), wall_clock_min=1, budget_usd=None)
    assert captured["UAT_HTTP_ALLOWED_HOSTS"] == "mcp-integ.skyslope.com"
    assert captured["UAT_HTTP_ALLOWED_METHODS"] == "GET,HEAD"


def test_the_leg_runs_claude_with_claude_headless_set(tmp_path, monkeypatch):
    """The global Stop hook skips when CLAUDE_HEADLESS=1 (no extra prose turn)."""
    captured = {}

    class Stop(Exception):
        pass

    def popen(cmd, **kw):
        captured["cmd"], captured["env"] = cmd, kw["env"]
        raise Stop

    monkeypatch.setattr(uat_run_cmd.subprocess, "Popen", popen)
    monkeypatch.setattr(uat_run_cmd, "_mcp_command", lambda: "/bin/true")
    monkeypatch.delenv("CLAUDE_HEADLESS", raising=False)
    run = {"run_id": 7, "ticket_key": "SK-3174", "evidence_dir": str(tmp_path / "ev")}
    with pytest.raises(Stop):
        uat_run_cmd.run_leg(run, "skyslope-mcp", _profile(tmp_path, **READ_ONLY), wall_clock_min=1, budget_usd=None)
    assert captured["cmd"][:2] == ["claude", "-p"]
    assert captured["env"]["CLAUDE_HEADLESS"] == "1"
    assert captured["env"]["MCP_TIMEOUT"]


def test_a_read_only_profile_routes_the_repos_cases(monkeypatch):
    """The SK-3174 security case was no_runner_profile before the profile existed."""
    case = {"id": "security_negative_tests:2",
            "case": {"title": "GET /.well-known/oauth-protected-resource/mcp is public", "surface": "backend_http"}}
    targets = [{"repo": "skyslope/skyslope-mcp"}]
    monkeypatch.setattr(uat_runs, "targets_for_case", lambda c, t: t)
    before = uat_runs.route_cases([case], targets, [], {})
    after = uat_runs.route_cases([case], targets, [], {"skyslope-mcp": READ_ONLY})
    assert before["security_negative_tests:2"]["not_run"]["code"] == "no_runner_profile"
    assert after["security_negative_tests:2"]["leg"] == "skyslope-mcp"
