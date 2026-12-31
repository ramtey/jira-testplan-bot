"""ops/launchd/restart-servers.sh against temp git repos.

The script fast-forwards the checkout the LaunchAgents serve before it restarts
them, and refuses when it can't confirm that checkout is current (twice a
restart served stale code because nobody pulled first). Every case runs the
real script with launchctl, curl, pgrep and sleep stubbed on PATH, and a stub
agents/qa-runner/install.sh committed into the temp repo, so no real server,
agent or ~/.claude file is touched.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "ops/launchd/restart-servers.sh"

pytestmark = pytest.mark.skipif(not (shutil.which("git") and shutil.which("bash")),
                                reason="restart-servers.sh needs git and bash")

STUB_INSTALL = r"""#!/usr/bin/env bash
echo "$*" >> "$STUB_DIR/install.calls"
case "${STUB_INSTALL:-current}" in
  current) echo "prompt: /agents/qa-runner.md is current" ;;
  drift)
    if [[ "${1:-}" == --check && ! -f "$STUB_DIR/installed" ]]; then
      echo "prompt: /agents/qa-runner.md differs from a fresh render"; exit 1
    fi
    [[ "${1:-}" == --check ]] || { touch "$STUB_DIR/installed"; echo "prompt: rendered to /agents/qa-runner.md"; } ;;
  stuck)
    if [[ "${1:-}" == --check ]]; then echo "script: /agents/s.sh is not linked to /repo/s.sh"; exit 1; fi
    echo "install: /agents/s.sh is a regular file that differs from the repo's; re-run with --force" >&2; exit 1 ;;
  noenv) echo "install: no /home/qa-runner.env; copy it there and fill it in" >&2; exit 1 ;;
esac
"""

STUBS = {
    "launchctl": 'echo "$*" >> "$STUB_DIR/launchctl.calls"\n',
    "curl": 'printf %s "${STUB_HTTP:-200}"\n',
    "pgrep": 'printf %s "${STUB_PGREP_OUT:-}"\nexit "${STUB_PGREP_RC:-1}"\n',
    "sleep": "exit 0\n",
}


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True,
                          env=_git_env(cwd.parent)).stdout.strip()


def _git_env(home: Path) -> dict:
    return {"PATH": os.environ["PATH"], "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def _commit(repo: Path, name: str, text: str) -> str:
    (repo / name).write_text(text)
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", f"edit {name}")
    return _git(repo, "rev-parse", "--short", "HEAD")


@pytest.fixture
def env(tmp_path):
    """origin (bare) <- dev clone (pushes) ; served clone = what launchd serves."""
    home = tmp_path / "home"
    home.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(tmp_path / "origin.git")], check=True,
                   env=_git_env(tmp_path))
    dev = tmp_path / "dev"
    subprocess.run(["git", "clone", "-q", str(tmp_path / "origin.git"), str(dev)], check=True,
                   capture_output=True, env=_git_env(tmp_path))
    _git(dev, "checkout", "-q", "-b", "main")
    inst = dev / "agents/qa-runner/install.sh"
    inst.parent.mkdir(parents=True)
    inst.write_text(STUB_INSTALL)
    _git(dev, "add", ".")
    _git(dev, "commit", "-q", "-m", "init")
    _commit(dev, "app.py", "v1\n")
    _git(dev, "push", "-q", "origin", "main")
    served = tmp_path / "served"
    subprocess.run(["git", "clone", "-q", "-b", "main", str(tmp_path / "origin.git"), str(served)], check=True,
                   capture_output=True, env=_git_env(tmp_path))

    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for name, body in STUBS.items():
        p = stubs / name
        p.write_text("#!/bin/sh\n" + body)
        p.chmod(0o755)
    e = _git_env(tmp_path)
    e.update(PATH=f"{stubs}:{os.environ['PATH']}", HOME=str(home), STUB_DIR=str(tmp_path),
             RESTART_SERVERS_REPO=str(served), RESTART_SERVERS_HEALTH_TIMEOUT="0")
    return {"tmp": tmp_path, "dev": dev, "served": served, "home": home, "env": e}


def _run(env: dict, *args: str, **extra: str) -> subprocess.CompletedProcess:
    e = {**env["env"], **extra}
    return subprocess.run(["sh", str(SCRIPT), *args], capture_output=True, text=True, timeout=60, env=e)


def _restarted(env: dict) -> list[str]:
    calls = env["tmp"] / "launchctl.calls"
    return calls.read_text().splitlines() if calls.exists() else []


def _push(env: dict, n: int = 1) -> str:
    for i in range(n):
        sha = _commit(env["dev"], "app.py", f"v{i + 2}\n")
    _git(env["dev"], "push", "-q", "origin", "main")
    return sha


def test_shellcheck_clean():
    if not shutil.which("shellcheck"):
        pytest.skip("shellcheck not installed (CI installs it)")
    r = subprocess.run(["shellcheck", "-x", "-P", "SCRIPTDIR", str(SCRIPT)], capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr


def test_fast_forwards_then_restarts(env):
    old = _git(env["served"], "rev-parse", "--short", "HEAD")
    new = _push(env, 2)
    r = _run(env)
    assert r.returncode == 0, r.stderr
    assert f"fast-forwarded main {old}..{new} (2 commit(s))" in r.stdout
    assert _git(env["served"], "rev-parse", "--short", "HEAD") == new
    assert [c.split("/")[-1] for c in _restarted(env)] == ["com.jira-testplan-bot.backend",
                                                            "com.jira-testplan-bot.frontend"]
    assert "backend and frontend are healthy" in r.stdout


def test_up_to_date(env):
    head = _git(env["served"], "rev-parse", "--short", "HEAD")
    r = _run(env)
    assert r.returncode == 0, r.stderr
    assert f"main is up to date with origin/main at {head}" in r.stdout
    assert len(_restarted(env)) == 2


def test_untracked_files_do_not_block_fast_forward(env):
    (env["served"] / "scratch.txt").write_text("x")
    new = _push(env)
    r = _run(env)
    assert r.returncode == 0, r.stderr
    assert _git(env["served"], "rev-parse", "--short", "HEAD") == new


def test_dirty_and_behind_refuses(env):
    (env["served"] / "app.py").write_text("local edit\n")
    _push(env)
    r = _run(env)
    assert r.returncode == 3
    assert "REFUSING to restart" in r.stderr
    assert "uncommitted edits to tracked files" in r.stderr and "1 behind, 0 ahead" in r.stderr
    assert _restarted(env) == []


def test_dirty_but_current_restarts_with_warning(env):
    (env["served"] / "app.py").write_text("local edit\n")
    r = _run(env)
    assert r.returncode == 0, r.stderr
    assert "uncommitted edits to tracked files; they are served as they are" in r.stderr


def test_not_on_main_refuses(env):
    _git(env["served"], "checkout", "-q", "-b", "feature")
    _push(env)
    r = _run(env)
    assert r.returncode == 3
    assert "is on feature, not main (1 behind, 0 ahead of origin/main)" in r.stderr
    assert _restarted(env) == []


def test_detached_head_refuses(env):
    _git(env["served"], "checkout", "-q", "--detach")
    r = _run(env)
    assert r.returncode == 3
    assert "on a detached HEAD, not main" in r.stderr


def test_diverged_refuses(env):
    _commit(env["served"], "local.py", "unpushed\n")
    _push(env)
    r = _run(env)
    assert r.returncode == 3
    assert "diverged from origin/main (1 behind, 1 ahead" in r.stderr
    assert _restarted(env) == []


def test_ahead_only_restarts(env):
    _commit(env["served"], "local.py", "unpushed\n")
    r = _run(env)
    assert r.returncode == 0, r.stderr
    assert "1 commit(s) ahead of origin/main" in r.stdout


def test_allow_stale_restarts_loudly(env):
    _git(env["served"], "checkout", "-q", "-b", "feature")
    r = _run(env, "--allow-stale")
    assert r.returncode == 0, r.stderr
    assert "--allow-stale given: RESTARTING ANYWAY" in r.stderr
    assert "NOT confirmed current" in r.stderr
    assert "healthy" not in r.stdout
    assert len(_restarted(env)) == 2


def test_fetch_failure_refuses_and_never_says_up_to_date(env):
    _git(env["served"], "remote", "set-url", "origin", str(env["tmp"] / "gone.git"))
    r = _run(env)
    assert r.returncode == 3
    assert "git fetch origin main failed" in r.stderr and "UNKNOWN" in r.stderr
    assert "up to date" not in r.stdout + r.stderr
    assert _restarted(env) == []


def test_fetch_failure_with_allow_stale_restarts(env):
    _git(env["served"], "remote", "set-url", "origin", str(env["tmp"] / "gone.git"))
    r = _run(env, "--allow-stale")
    assert r.returncode == 0, r.stderr
    assert "UNKNOWN" in r.stderr and "RESTARTING ANYWAY" in r.stderr
    assert len(_restarted(env)) == 2


def test_no_pull_skips_fetch_and_install(env):
    new = _push(env)
    r = _run(env, "--no-pull")
    assert r.returncode == 0, r.stderr
    assert "freshness is UNVERIFIED" in r.stderr
    assert _git(env["served"], "rev-parse", "--short", "HEAD") != new
    assert not (env["tmp"] / "install.calls").exists()
    assert len(_restarted(env)) == 2


def test_install_drift_is_resynced(env):
    r = _run(env, STUB_INSTALL="drift")
    assert r.returncode == 0, r.stderr
    assert "qa-runner: install drifted; re-running install.sh" in r.stdout
    assert "install is current after re-sync" in r.stdout
    assert (env["tmp"] / "install.calls").read_text().splitlines() == ["--check", "", "--check"]


def test_install_drift_that_will_not_clear_warns_but_restarts(env):
    r = _run(env, STUB_INSTALL="stuck")
    assert r.returncode == 0, r.stderr
    assert "install.sh did not clear the drift" in r.stderr
    assert len(_restarted(env)) == 2


def test_install_check_that_cannot_run_is_not_called_drift(env):
    r = _run(env, STUB_INSTALL="noenv")
    assert r.returncode == 0, r.stderr
    assert "install check could not run (exit 1)" in r.stderr
    assert (env["tmp"] / "install.calls").read_text().splitlines() == ["--check"]


@pytest.mark.parametrize("rc,out,msg", [(0, "4242\n", "a UAT run is live (pid 4242)"),
                                         (2, "", "could not check for a live UAT run (pgrep exit 2)")])
def test_live_uat_run_refuses_before_pulling(env, rc, out, msg):
    _push(env)
    before = _git(env["served"], "rev-parse", "HEAD")
    r = _run(env, "--allow-stale", STUB_PGREP_RC=str(rc), STUB_PGREP_OUT=out)
    assert r.returncode == 4
    assert msg in r.stderr
    assert _git(env["served"], "rev-parse", "HEAD") == before
    assert _restarted(env) == []


def test_unhealthy_after_restart_exits_5(env):
    r = _run(env, STUB_HTTP="000")
    assert r.returncode == 5
    assert "not healthy after 0s: backend (:8000/health), frontend (:5173)" in r.stderr


def test_served_checkout_comes_from_the_backend_plist(env):
    agents = env["home"] / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    (agents / "com.jira-testplan-bot.backend.plist").write_text(
        "<plist><dict>\n  <key>WorkingDirectory</key>\n"
        f"  <string>{env['served']}</string>\n</dict></plist>\n")
    new = _push(env)
    e = {k: v for k, v in env["env"].items() if k != "RESTART_SERVERS_REPO"}
    r = subprocess.run(["sh", str(SCRIPT)], capture_output=True, text=True, timeout=60, env=e)
    assert r.returncode == 0, r.stderr
    assert f"served checkout: {env['served'].resolve()} (from the backend LaunchAgent)" in r.stdout
    assert _git(env["served"], "rev-parse", "--short", "HEAD") == new


def test_bad_flag_is_usage_error(env):
    r = _run(env, "--pull-harder")
    assert r.returncode == 2
    assert _restarted(env) == []


def test_health_probes_use_localhost_not_ipv4_literal():
    # Vite binds [::1]:5173 only; probing 127.0.0.1 called a healthy frontend "not healthy" (2026-12-31 live restart).
    text = (Path(__file__).resolve().parents[1] / "ops/launchd/restart-servers.sh").read_text()
    assert "healthy http://localhost:5173/" in text
    assert "healthy http://localhost:8000/health" in text
    assert "127.0.0.1:5173" not in text


# --- re-exec after the fast-forward rewrites the script -----------------------
# The shell keeps running the text it started with, so a pull that changes
# restart-servers.sh itself would otherwise run the old logic to the end.
_MARKER = "echo 'restart-servers: NEW-SCRIPT-RAN'\n"


def _served_script(env: dict) -> Path:
    """Commit the real script into the repo and fast-forward the served clone to it."""
    rel = "ops/launchd/restart-servers.sh"
    (env["dev"] / rel).parent.mkdir(parents=True, exist_ok=True)
    _commit(env["dev"], rel, SCRIPT.read_text())
    _git(env["dev"], "push", "-q", "origin", "main")
    _git(env["served"], "pull", "-q", "--ff-only", "origin", "main")
    return env["served"] / rel


def _run_served(env: dict, path: Path, *args: str, **extra: str) -> subprocess.CompletedProcess:
    e = {**env["env"], **extra}
    return subprocess.run(["sh", str(path), *args], capture_output=True, text=True, timeout=60, env=e)


def test_fast_forward_that_changes_the_script_reexecs_it_once(env):
    served = _served_script(env)
    _commit(env["dev"], "ops/launchd/restart-servers.sh", SCRIPT.read_text() + _MARKER)
    _git(env["dev"], "push", "-q", "origin", "main")
    r = _run_served(env, served, "--allow-stale")
    assert r.returncode == 0, r.stderr
    assert r.stdout.count("the fast-forward changed this script; re-running") == 1
    assert r.stdout.count("NEW-SCRIPT-RAN") == 1
    # the re-run keeps the args (--allow-stale is accepted) and finds the checkout current
    assert "main is up to date with origin/main" in r.stdout
    assert len(_restarted(env)) == 2


def test_reexec_guard_set_means_no_reexec(env):
    served = _served_script(env)
    _commit(env["dev"], "ops/launchd/restart-servers.sh", SCRIPT.read_text() + _MARKER)
    _git(env["dev"], "push", "-q", "origin", "main")
    r = _run_served(env, served, RESTART_SERVERS_REEXECED="1")
    assert r.returncode == 0, r.stderr
    assert "re-running" not in r.stdout
    assert "NEW-SCRIPT-RAN" not in r.stdout
    assert len(_restarted(env)) == 2


def test_fast_forward_that_leaves_the_script_alone_does_not_reexec(env):
    served = _served_script(env)
    _push(env)
    r = _run_served(env, served)
    assert r.returncode == 0, r.stderr
    assert "fast-forwarded main" in r.stdout
    assert "re-running" not in r.stdout
    assert len(_restarted(env)) == 2
