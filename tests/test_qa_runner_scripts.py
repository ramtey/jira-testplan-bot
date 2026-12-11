"""The qa-runner shell scripts (agents/qa-runner/scripts).

fetch-plan.sh's exit codes are a contract the runner acts on (0 run it, 5 wait,
3 nothing posted, 2 ask, 4 store unreachable), so each one is pinned against a
stub /tickets/{key}/live-plan. shellcheck runs over every script when it is
installed (CI installs it; locally `brew install shellcheck`).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "agents/qa-runner/scripts"
FETCH = SCRIPTS / "fetch-plan.sh"

needs_tools = pytest.mark.skipif(not (shutil.which("jq") and shutil.which("curl") and shutil.which("bash")),
                                 reason="fetch-plan.sh needs bash, curl and jq")


def _plan(plan_id: int, role: str = "own", keys=("SK-1",)) -> dict:
    return {"plan_id": plan_id, "version": 1, "batch": False, "ticket_keys": list(keys), "role": role,
            "posted_at": "2026-12-11T00:00:00Z", "progress_key": f"{keys[0]}:1-0-0-0",
            "cases": [{"id": "happy_path:0", "title": "Opens the screen", "optional": False}]}


BODIES = {
    "SK-1": (200, {"live_plans": [_plan(902), _plan(901, role="member")], "counted_plan_id": 902,
                   "counted_role": "own", "ambiguous_plan_ids": [], "pending": None}),
    "SK-2": (200, {"live_plans": [], "counted_plan_id": None, "counted_role": None, "ambiguous_plan_ids": [],
                   "pending": {"message": "plan 950 is generated but not posted yet"}}),
    "SK-3": (200, {"live_plans": [], "counted_plan_id": None, "counted_role": None, "ambiguous_plan_ids": [],
                   "pending": None}),
    "SK-4": (200, {"live_plans": [_plan(903), _plan(904)], "counted_plan_id": None, "counted_role": None,
                   "ambiguous_plan_ids": [903, 904], "pending": None}),
    "SK-5": (503, {"detail": "store unavailable"}),
    # SK-3261: held by the watcher for a related ticket. Was exit 3, "no plan".
    "SK-6": (200, {"live_plans": [], "counted_plan_id": None, "counted_role": None, "ambiguous_plan_ids": [],
                   "pending": {"state": "held", "waiting_for": ["SK-7"], "until": "2026-12-11T21:19:00+00:00",
                               "message": "held for related ticket SK-7 until 2026-12-11 13:19 PST"}}),
}


class _Stub(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - http.server's name
        parts = self.path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "tickets" and parts[2] == "live-plan" and parts[1] in BODIES:
            status, body = BODIES[parts[1]]
        else:
            status, body = 404, {"detail": "Not Found"}
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):
        pass


@pytest.fixture(scope="module")
def bot_url():
    server = HTTPServer(("127.0.0.1", 0), _Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def _fetch(bot_url: str, *args: str) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/tmp"), "TEST_PLAN_BOT_URL": bot_url}
    return subprocess.run(["bash", str(FETCH), *args], capture_output=True, text=True, timeout=30, env=env)


@needs_tools
def test_counted_plan_exits_0_and_names_it(bot_url):
    r = _fetch(bot_url, "SK-1")
    assert r.returncode == 0, r.stderr
    assert "COUNTED PLAN: 902" in r.stderr
    assert "plan 902" in r.stdout and "[happy_path:0] Opens the screen" in r.stdout
    assert "also live, not counted: plan 901" in r.stdout


@needs_tools
def test_json_mode_prints_the_payload(bot_url):
    r = _fetch(bot_url, "SK-1", "--json")
    assert r.returncode == 0
    assert json.loads(r.stdout)["counted_plan_id"] == 902


@needs_tools
@pytest.mark.parametrize("key, code, says", [
    ("SK-2", 5, "PLAN PENDING"),
    ("SK-3", 3, "NO LIVE PLAN"),
    ("SK-4", 2, "AMBIGUOUS: plans 903, 904"),
    ("SK-5", 4, "UNREACHABLE"),
])
def test_exit_codes(bot_url, key, code, says):
    r = _fetch(bot_url, key)
    assert r.returncode == code, (r.stdout, r.stderr)
    assert says in r.stderr


@needs_tools
def test_a_held_ticket_is_pending_with_its_reason_not_no_plan(bot_url):
    r = _fetch(bot_url, "SK-6")
    assert r.returncode == 5, (r.stdout, r.stderr)
    assert "PLAN PENDING for SK-6: held for related ticket SK-7 until 2026-12-11 13:19 PST." in r.stderr
    assert "holding it on purpose" in r.stderr
    assert "NO LIVE PLAN" not in r.stderr


@needs_tools
def test_unreachable_bot_is_4_not_no_plan():
    r = _fetch("http://127.0.0.1:9", "SK-1")
    assert r.returncode == 4
    assert "UNREACHABLE" in r.stderr and "NO LIVE PLAN" not in r.stderr


def test_bad_key_is_usage():
    r = subprocess.run(["bash", str(FETCH), "not a key"], capture_output=True, text=True, timeout=30)
    assert r.returncode == 1


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck is not installed")
def test_shellcheck_is_clean():
    scripts = sorted(str(p) for p in SCRIPTS.rglob("*.sh"))
    assert scripts
    r = subprocess.run(["shellcheck", "-x", "-P", "SCRIPTDIR", *scripts], capture_output=True, text=True,
                       timeout=120, cwd=SCRIPTS)
    assert r.returncode == 0, r.stdout + r.stderr


AGENT = ROOT / "agents/qa-runner"
UUID = re.compile(r"\b[0-9A-F]{8}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{4}-[0-9A-F]{12}\b", re.I)
# Hostnames the agent may name: placeholders and public services. Anything
# else is a team's host and belongs in qa-runner.env.
HOST = re.compile(r"(?<![a-z0-9.-])(?![a-z0-9.-]*example\.(?:com|test)\b|api\.elevenlabs\.io\b|your-company\.atlassian\.net\b)[a-z0-9-]+(?:\.[a-z0-9-]+)*"
                  r"\.(?:com|net|io|org|dev|cloud)\b", re.I)


def test_agent_files_carry_no_team_specifics():
    """Team values live in qa-runner.env (untracked), never in the agent or its scripts."""
    files = [AGENT / "qa-runner.md", AGENT / "qa-runner.env.example", AGENT / "install.sh",
             *(p for p in sorted(SCRIPTS.iterdir()) if p.suffix in (".sh", ".py", ".cjs"))]
    for path in files:
        text = path.read_text()
        assert not UUID.search(text) or path.name == "qa-runner.env.example", f"{path.name}: UDID/UUID"
        assert not HOST.search(text), f"{path.name}: host {HOST.search(text).group(0)}"
        assert not re.search(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}\b", text), f"{path.name}: email address"
        assert not re.search(r"\b[CDUW]0[A-Z0-9]{7,}\b", text), f"{path.name}: Slack id"


def _env_dump(tmp_path: Path, file_text: str, **env: str) -> dict:
    cfg = tmp_path / "qa-runner.env"
    cfg.write_text(file_text)
    script = f'source "{SCRIPTS / "qa-runner-env.sh"}"; env'
    base = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "QA_RUNNER_ENV_FILE": str(cfg), **env}
    r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=30, env=base)
    assert r.returncode == 0, r.stderr
    return dict(line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)


def test_env_file_loads_only_runner_keys_and_never_overrides(tmp_path):
    got = _env_dump(tmp_path, "\n".join([
        "# comment",
        "QA_RUNNER_IDP_HOST=login.example.com",
        'export UAT_WEB_ALLOWED_HOSTS="*.example.com,example.com"',
        "QA_RUNNER_IOS_HOME_MARKERS=home id,side menu",
        "UAT_PLAYWRIGHT=~/web/node_modules/playwright-core",
        "PATH=/evil",
        "QA_RUNNER_IOS_BUNDLE_ID=com.example.file",
        "QA_RUNNER_NO_NEWLINE=last",
    ]), QA_RUNNER_IOS_BUNDLE_ID="com.example.env")
    assert got["QA_RUNNER_IDP_HOST"] == "login.example.com"
    assert got["UAT_WEB_ALLOWED_HOSTS"] == "*.example.com,example.com"
    assert got["QA_RUNNER_IOS_HOME_MARKERS"] == "home id,side menu"
    assert got["UAT_PLAYWRIGHT"] == f"{tmp_path}/web/node_modules/playwright-core"
    assert got["PATH"] != "/evil"
    assert got["QA_RUNNER_IOS_BUNDLE_ID"] == "com.example.env"  # the caller's env wins
    assert got["QA_RUNNER_NO_NEWLINE"] == "last"


def test_signin_scripts_refuse_without_their_team_values(tmp_path):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "QA_RUNNER_ENV_FILE": str(tmp_path / "none")}
    r = subprocess.run(["bash", str(SCRIPTS / "sim-signin.sh"), "00000000-0000-0000-0000-000000000000", "x",
                        "--dry-run", "--probe"], capture_output=True, text=True, timeout=30, env=env)
    assert r.returncode == 1 and "QA_RUNNER_IOS_BUNDLE_ID" in r.stderr
    r = subprocess.run(["bash", str(SCRIPTS / "web-signin.sh"), "x", "--base-url", "https://app.example.com",
                        "--dry-run", "--probe"], capture_output=True, text=True, timeout=30, env=env)
    assert r.returncode == 1 and "QA_RUNNER_IDP_HOST" in r.stderr
    env["QA_RUNNER_IDP_HOST"] = "login.example.com"
    r = subprocess.run(["bash", str(SCRIPTS / "web-signin.sh"), "x", "--base-url", "https://app.example.com",
                        "--dry-run", "--probe"], capture_output=True, text=True, timeout=30, env=env)
    assert r.returncode == 0 and "idp login.example.com" in r.stdout


def _example_values() -> str:
    return (AGENT / "qa-runner.env.example").read_text()


def test_install_renders_every_placeholder_and_links_scripts(tmp_path):
    cfg = tmp_path / "qa-runner.env"
    cfg.write_text(_example_values())
    agents = tmp_path / "agents"
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "QA_RUNNER_ENV_FILE": str(cfg),
           "CLAUDE_AGENTS_DIR": str(agents)}
    r = subprocess.run(["bash", str(AGENT / "install.sh")], capture_output=True, text=True, timeout=60, env=env)
    assert r.returncode == 0, r.stderr
    md = (agents / "qa-runner.md").read_text()
    assert md.startswith("---\nname: qa-runner\n")
    assert "{{" not in md and "your-company.atlassian.net" in md
    for src in SCRIPTS.iterdir():
        if src.suffix in (".sh", ".py", ".cjs"):
            assert (agents / "qa-runner/scripts" / src.name).resolve() == src.resolve()
    r = subprocess.run(["bash", str(AGENT / "install.sh"), "--check"], capture_output=True, text=True,
                       timeout=60, env=env)
    assert r.returncode == 0, r.stdout
    # A hand edit is drift, and a plain install refuses to overwrite it.
    (agents / "qa-runner.md").write_text("hand edit\n")
    assert subprocess.run(["bash", str(AGENT / "install.sh"), "--check"], capture_output=True,
                          env=env, timeout=60).returncode == 1
    assert subprocess.run(["bash", str(AGENT / "install.sh")], capture_output=True,
                          env=env, timeout=60).returncode == 1


def test_install_names_a_missing_key(tmp_path):
    cfg = tmp_path / "qa-runner.env"
    cfg.write_text(_example_values().replace("QA_RUNNER_JIRA_SITE=", "#"))
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "QA_RUNNER_ENV_FILE": str(cfg),
           "CLAUDE_AGENTS_DIR": str(tmp_path / "agents")}
    r = subprocess.run(["bash", str(AGENT / "install.sh")], capture_output=True, text=True, timeout=60, env=env)
    assert r.returncode != 0 and "QA_RUNNER_JIRA_SITE" in r.stderr
    assert not (tmp_path / "agents/qa-runner.md").exists()


def _fake_sim(tmp_path: Path, udid: str, screen: list[dict]) -> dict:
    """PATH with stand-in `xcrun` and `idb` that show one fixed screen."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "xcrun").write_text(f"#!/bin/sh\necho '    iPhone ({udid}) (Booted)'\n")
    (tmp_path / "screen.json").write_text(json.dumps(screen))
    (bin_dir / "idb").write_text(f"#!/bin/sh\n[ \"$1 $2\" = 'ui describe-all' ] && cat '{tmp_path}/screen.json'\nexit 0\n")
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    return {"PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(tmp_path)}


@pytest.mark.parametrize("screen, code, says", [
    ([{"type": "Button", "AXLabel": "side menu", "frame": {}}], 0, "ok: already signed in"),
    ([{"type": "Button", "AXUniqueId": "home_root", "frame": {}}], 0, "ok: already signed in"),
    ([{"type": "Button", "AXLabel": "Create Account", "frame": {}}, {"type": "Button", "AXLabel": "", "frame": {}}],
     5, "needs sign-in"),
])
def test_sim_signin_probe_reads_the_configured_markers(tmp_path, screen, code, says):
    udid = "00000000-0000-0000-0000-000000000001"
    env = {**_fake_sim(tmp_path, udid, screen), "QA_RUNNER_IOS_HOME_MARKERS": "home_root,side menu",
           "QA_RUNNER_IOS_LOGIN_ANCHOR": "Create Account"}
    import sys
    r = subprocess.run([sys.executable, "-I", str(SCRIPTS / "sim_signin.py"), "probe", udid, "com.example.app"],
                       capture_output=True, text=True, timeout=60, env=env)
    assert (r.returncode, r.stderr) == (code, "")
    assert says in r.stdout
