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
    "SK-8": (200, {"live_plans": [_plan(905, keys=("SK-8",))], "counted_plan_id": 905, "counted_role": "own",
                   "ambiguous_plan_ids": [], "pending": None}),
    "SK-9": (200, {"live_plans": [_plan(906, keys=("SK-9",))], "counted_plan_id": 906, "counted_role": "own",
                   "ambiguous_plan_ids": [], "pending": None}),
}

# GET /tickets/{key}/uat-runs, newest first. SK-8 has none; SK-9's lookup fails.
UAT_RUNS = {
    "SK-1": (200, {"ticket_key": "SK-1", "runs": [
        {"run_id": 275, "status": "awaiting_review", "status_reason": None, "dry_run": False},
        {"run_id": 240, "status": "approved", "status_reason": "reviewed", "dry_run": False}]}),
    "SK-8": (200, {"ticket_key": "SK-8", "runs": []}),
    "SK-9": (500, {"detail": "store unavailable"}),
}


class _Stub(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - http.server's name
        parts = self.path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "tickets" and parts[2] == "live-plan" and parts[1] in BODIES:
            status, body = BODIES[parts[1]]
        elif len(parts) == 3 and parts[0] == "tickets" and parts[2] == "uat-runs" and parts[1] in UAT_RUNS:
            status, body = UAT_RUNS[parts[1]]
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
def test_uat_run_line_names_the_newest_run(bot_url):
    r = _fetch(bot_url, "SK-1")
    assert r.returncode == 0, r.stderr
    assert "UAT run: 275 awaiting_review\n" in r.stderr and "240" not in r.stderr


@needs_tools
def test_uat_run_line_says_no_run_when_the_bot_has_none(bot_url):
    r = _fetch(bot_url, "SK-8")
    assert r.returncode == 0, r.stderr
    assert "UAT run: NO RUN (no bot run exists yet)" in r.stderr


@needs_tools
def test_a_failed_run_lookup_is_unknown_never_no_run(bot_url):
    r = _fetch(bot_url, "SK-9")
    assert r.returncode == 0, r.stderr  # the plan still counts
    assert "UAT run: UNKNOWN (GET /tickets/SK-9/uat-runs returned 500" in r.stderr
    assert "NO RUN" not in r.stderr


@needs_tools
def test_json_mode_keeps_stdout_pure_and_still_says_the_run(bot_url):
    r = _fetch(bot_url, "SK-8", "--json")
    assert json.loads(r.stdout)["counted_plan_id"] == 905
    assert "UAT run: NO RUN" in r.stderr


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


# p3 (runs 286-291): the previous leg left the Forms app on a file's checklist.
# A plain `simctl launch` resumed there, so the probe saw neither home nor
# Login and said "unreachable" about a signed-in app. Now it cold-starts.
CHECKLIST = [{"type": "StaticText", "AXLabel": "SkySlope Integ", "frame": {}},
             {"type": "Button", "AXLabel": "back arrow icon", "frame": {}},
             {"type": "StaticText", "AXLabel": "Checklists", "frame": {}},
             {"type": "StaticText", "AXLabel": "Sales Documentation", "frame": {}}]
HOME = [{"type": "Button", "AXLabel": "side menu", "frame": {}}]


def _stateful_sim(tmp_path: Path, udid: str, before: list[dict], after: list[dict], *,
                  terminate_rc: int = 0) -> dict:
    """Stand-in xcrun/idb: `before` shows until the first simctl terminate, then
    `after`. Every simctl verb lands in calls.log, in order."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (tmp_path / "before.json").write_text(json.dumps(before))
    (tmp_path / "after.json").write_text(json.dumps(after))
    (bin_dir / "xcrun").write_text(f"""#!/bin/sh
case "$2" in
  list) echo '    iPhone ({udid}) (Booted)' ;;
  terminate) echo "terminate $3 $4" >> '{tmp_path}/calls.log'; touch '{tmp_path}/terminated'
             [ {terminate_rc} -eq 0 ] || {{ echo 'found nothing to terminate' >&2; exit {terminate_rc}; }} ;;
  launch) echo "launch $3 $4" >> '{tmp_path}/calls.log'; echo "$4: 4242" ;;
esac
exit 0
""")
    (bin_dir / "idb").write_text(f"""#!/bin/sh
[ "$1 $2" = 'ui describe-all' ] || exit 0
if [ -e '{tmp_path}/terminated' ]; then cat '{tmp_path}/after.json'; else cat '{tmp_path}/before.json'; fi
""")
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    return {"PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(tmp_path),
            "QA_RUNNER_IOS_HOME_MARKERS": "home_root,side menu", "QA_RUNNER_IOS_LAUNCH_WAIT": "1"}


def _probe(env: dict, udid: str) -> subprocess.CompletedProcess:
    import sys
    return subprocess.run([sys.executable, "-I", str(SCRIPTS / "sim_signin.py"), "probe", udid, "com.example.app"],
                          capture_output=True, text=True, timeout=60, env=env)


@pytest.mark.parametrize("terminate_rc", [0, 3])  # 3: simctl's "not running"; ignored
def test_sim_signin_probe_cold_starts_out_of_a_leftover_checklist(tmp_path, terminate_rc):
    udid = "00000000-0000-0000-0000-000000000002"
    r = _probe(_stateful_sim(tmp_path, udid, CHECKLIST, HOME, terminate_rc=terminate_rc), udid)
    assert (r.returncode, r.stderr, r.stdout.strip()) == (0, "", "ok: already signed in")
    calls = (tmp_path / "calls.log").read_text().splitlines()
    assert calls[:2] == [f"terminate {udid} com.example.app", f"launch {udid} com.example.app"]


def test_sim_signin_probe_terminates_before_every_launch(tmp_path):
    udid = "00000000-0000-0000-0000-000000000003"
    r = _probe(_stateful_sim(tmp_path, udid, CHECKLIST, CHECKLIST), udid)
    calls = [c.split()[0] for c in (tmp_path / "calls.log").read_text().splitlines()]
    assert calls == ["terminate", "launch", "terminate", "launch"]
    assert r.returncode == 4


def test_sim_signin_probe_still_unknown_screen_stays_unreachable(tmp_path):
    """Two cold starts that both land on a screen that is neither home nor
    Login: exit 4, never 0 (a guess) and never 5 (a sign-in we cannot see)."""
    udid = "00000000-0000-0000-0000-000000000004"
    r = _probe(_stateful_sim(tmp_path, udid, CHECKLIST, CHECKLIST), udid)
    assert (r.returncode, r.stderr) == (4, "")
    line = r.stdout.strip()
    assert "\n" not in line
    assert line.startswith("unreachable: unknown screen after 2 cold launches")
    assert line.count("Checklists") == 2 and "back arrow icon" in line


def test_sim_signin_signin_still_unknown_screen_is_unreachable_not_a_login(tmp_path):
    import sys
    udid = "00000000-0000-0000-0000-000000000005"
    env = _stateful_sim(tmp_path, udid, CHECKLIST, CHECKLIST)
    r = subprocess.run([sys.executable, "-I", str(SCRIPTS / "sim_signin.py"), "signin", udid, "com.example.app",
                        "agent@example.com"], input="not-a-real-password\n", capture_output=True, text=True,
                       timeout=60, env=env)
    assert r.returncode == 4 and "no Login button after 2 cold launches" in r.stdout
    assert "not-a-real-password" not in r.stdout


# --- web-record.sh: the deployed-image check and never-overwrite (n26) -------
# SK-3261: integ files-ui flipped builds mid-run and nothing in the runner
# noticed. web-record.sh reads the image before and after; a stub Grafana
# stands in for the real one, and fake node/ffmpeg stand in for the recorder.

WEB_RECORD = SCRIPTS / "web-record.sh"
IMG_A, IMG_B = "registry.example.com/forms/files-ui:dev-7bfc9ba", "registry.example.com/forms/files-ui:reskin-68a088d"
needs_jq = pytest.mark.skipif(not (shutil.which("jq") and shutil.which("curl")), reason="needs jq and curl")


class _Grafana(BaseHTTPRequestHandler):
    images: list = []
    series: bool = True
    clusters: list = ["integ-west"]
    queries: list = []

    def do_GET(self):  # noqa: N802 - http.server's name
        from urllib.parse import parse_qs, urlparse
        u = urlparse(self.path)
        if u.path == "/flip":
            type(self).images = [IMG_B]
            status, body = 200, {}
        elif self.headers.get("Authorization") != "Bearer test-token":
            status, body = 401, {"message": "invalid API key"}
        elif u.path == "/api/datasources/proxy/uid/prom-uid/api/v1/query":
            type(self).queries.append(parse_qs(u.query)["query"][0])
            result = [{"metric": {"cluster": c, "container": "files-ui", "image": img}, "value": [0, "1"]}
                      for img in self.images for c in self.clusters] if self.series else []
            status, body = 200, {"status": "success", "data": {"resultType": "vector", "result": result}}
        else:
            status, body = 404, {"message": "not found"}
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *_):
        pass


@pytest.fixture
def grafana():
    _Grafana.images, _Grafana.series, _Grafana.clusters, _Grafana.queries = [IMG_A], True, ["integ-west"], []
    server = HTTPServer(("127.0.0.1", 0), _Grafana)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def _recorder_env(tmp_path: Path, grafana_url: str, **extra: str) -> dict:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    # node web-record.cjs <steps> <video-dir> <timing>: leave a video, maybe flip the build mid-run.
    (bin_dir / "node").write_text('#!/bin/sh\nprintf webm > "$3/v.webm"; echo "[]" > "$4"\n'
                                  '[ -n "$FAKE_FLIP_URL" ] && curl -s "$FAKE_FLIP_URL" >/dev/null\n'
                                  'exit "${FAKE_NODE_EXIT:-0}"\n')
    (bin_dir / "ffmpeg").write_text('#!/bin/sh\n[ -n "$FAKE_FFMPEG_FAIL" ] && exit 1\n'
                                    'for a; do last="$a"; done; printf mp4 > "$last"\n')
    (bin_dir / "ffprobe").write_text("#!/bin/sh\necho 1.5\n")
    for f in bin_dir.iterdir():
        f.chmod(0o755)
    (tmp_path / "token").write_text("test-token\n")
    (tmp_path / "ev").mkdir(exist_ok=True)
    (tmp_path / "ev/steps.json").write_text(json.dumps(
        [{"options": {"slowMo": 0}}, {"goto": "https://login.example.com/oauth?x=1"},
         {"goto": "https://App.example.com/files?x=1"}, {"hold": 100}]))
    return {"PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(tmp_path),
            "QA_RUNNER_ENV_FILE": str(tmp_path / "none"), "UAT_EVIDENCE_ROOT": str(tmp_path / "ev"),
            "QA_RUNNER_GRAFANA_URL": grafana_url, "QA_RUNNER_GRAFANA_PROM_UID": "prom-uid",
            "QA_RUNNER_GRAFANA_TOKEN_FILE": str(tmp_path / "token"),
            "QA_RUNNER_IMAGE_TARGETS": "other.example.com=c9/ns/x, app.example.com=integ-west/integ-forms/files-ui",
            **extra}


def _record(tmp_path: Path, env: dict, out: str = "01-sk1-walkthrough.mp4") -> subprocess.CompletedProcess:
    ev = tmp_path / "ev"
    return subprocess.run(["bash", str(WEB_RECORD), str(ev / "steps.json"), str(ev / out)],
                          capture_output=True, text=True, timeout=60, env=env)


def _image_json(tmp_path: Path, out: str = "01-sk1-walkthrough.mp4") -> dict:
    return json.loads((tmp_path / "ev" / f"{out}.image.json").read_text())


@needs_jq
def test_web_record_image_unchanged(tmp_path, grafana):
    r = _record(tmp_path, _recorder_env(tmp_path, grafana))
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"image check: unchanged ({IMG_A})" in r.stdout
    assert "test-token" not in r.stdout + r.stderr
    got = _image_json(tmp_path)
    assert got["verdict"] == "unchanged" and got["host"] == "app.example.com"
    for read in (got["before"], got["after"]):
        assert read["ok"] and read["images"] == [IMG_A] and read["target"] == "integ-west/integ-forms/files-ui"
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", read["read_at"])
    assert _Grafana.queries == ['kube_pod_container_info{cluster="integ-west",namespace="integ-forms",'
                                'container="files-ui"}'] * 2


@needs_jq
@pytest.mark.parametrize("step_exit", ["0", "3"])
def test_web_record_image_changed_mid_run_exits_6_and_keeps_evidence(tmp_path, grafana, step_exit):
    env = _recorder_env(tmp_path, grafana, FAKE_FLIP_URL=f"{grafana}/flip", FAKE_NODE_EXIT=step_exit)
    r = _record(tmp_path, env)
    assert r.returncode == 6, r.stdout + r.stderr
    assert f"IMAGE CHANGED MID-RUN: {IMG_A} -> {IMG_B}" in r.stdout
    assert "unchanged" not in r.stdout
    got = _image_json(tmp_path)
    assert got["verdict"] == "changed"
    assert (got["before"]["image"], got["after"]["image"]) == (IMG_A, IMG_B)
    assert (tmp_path / "ev/01-sk1-walkthrough.mp4").stat().st_size > 0


@needs_jq
@pytest.mark.parametrize("change, says", [
    ({"QA_RUNNER_GRAFANA_URL": "http://127.0.0.1:9"}, "Grafana unreachable"),
    ({"QA_RUNNER_IMAGE_TARGETS": "other.example.com=c9/ns/x"}, "no container configured for login.example.com"),
    ({"QA_RUNNER_GRAFANA_TOKEN_FILE": ""}, "no Grafana token"),
    ({"QA_RUNNER_GRAFANA_PROM_UID": "wrong"}, "Grafana answered HTTP 404"),
    ({"series": False}, "no kube_pod_container_info series"),
    ({"QA_RUNNER_IMAGE_TARGETS": "app.example.com=integ-forms/files-ui", "clusters": True}, "matches several clusters"),
])
def test_web_record_unreadable_image_is_could_not_read_never_unchanged(tmp_path, grafana, change, says):
    change = dict(change)
    if change.pop("series", True) is False:
        _Grafana.series = False
    if change.pop("clusters", False):
        _Grafana.clusters = ["integ-west", "staging-east"]
    r = _record(tmp_path, _recorder_env(tmp_path, grafana, **change))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "image check: could not read (" in r.stdout and says in r.stdout
    assert "unchanged" not in r.stdout and "IMAGE CHANGED" not in r.stdout
    got = _image_json(tmp_path)
    assert got["verdict"] == "could not read"
    assert not got["before"]["ok"] and not got["after"]["ok"] and says in got["before"]["error"]


@needs_jq
def test_web_record_rerun_never_overwrites_evidence(tmp_path, grafana):
    env = _recorder_env(tmp_path, grafana)
    first = _record(tmp_path, env)
    assert first.returncode == 0, first.stderr
    ev = tmp_path / "ev"
    orig = ev / "01-sk1-walkthrough.mp4"
    assert f"out: {orig.resolve()}" in first.stdout
    orig.write_bytes(b"good evidence")
    _Grafana.images = [IMG_B]
    second = _record(tmp_path, env)
    assert second.returncode == 0, second.stderr
    m = re.search(r"^out: (.+-(\d{8}T\d{6}Z)\.mp4)$", second.stdout, re.M)
    assert m, second.stdout
    new = Path(m.group(1))
    assert new.exists() and Path(f"{new}.timing.json").exists() and Path(f"{new}.image.json").exists()
    assert f"recorded -> {new}" in second.stdout
    assert orig.read_bytes() == b"good evidence"
    assert _image_json(tmp_path)["after"]["images"] == [IMG_A]  # the first run's reads stay
    # A leftover sidecar alone also counts as taken.
    (ev / "02-sk1-walkthrough.mp4.image.json").write_text("{}")
    third = _record(tmp_path, env, "02-sk1-walkthrough.mp4")
    assert third.returncode == 0 and "02-sk1-walkthrough-" in third.stdout
    assert (ev / "02-sk1-walkthrough.mp4.image.json").read_text() == "{}"


@needs_jq
def test_web_record_a_failed_transcode_after_a_build_change_is_still_exit_6(tmp_path, grafana):
    env = _recorder_env(tmp_path, grafana, FAKE_FLIP_URL=f"{grafana}/flip", FAKE_FFMPEG_FAIL="1")
    r = _record(tmp_path, env)
    assert r.returncode == 6, r.stdout + r.stderr
    assert f"IMAGE CHANGED MID-RUN: {IMG_A} -> {IMG_B}" in r.stdout
    assert _image_json(tmp_path)["verdict"] == "changed"


@needs_jq
def test_web_record_checks_the_configured_host_not_a_sign_in_page_opened_first(tmp_path, grafana):
    r = _record(tmp_path, _recorder_env(tmp_path, grafana))
    assert _image_json(tmp_path)["host"] == "app.example.com", r.stdout
    env = _recorder_env(tmp_path, grafana, QA_RUNNER_IMAGE_TARGETS="")
    r = _record(tmp_path, env, "02-sk1-walkthrough.mp4")
    assert "no container configured for login.example.com" in r.stdout
