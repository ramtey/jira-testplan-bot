"""scripts/wt-cli.sh: run the bot from this checkout, never the main one.

The guard must pass inside a real checkout and refuse (exit 3, command not
run) whenever `src`/`src.app`/`src.cli` would resolve anywhere else: a venv
whose sys.path puts another copy first, or a checkout with no `src` where the
main venv's editable install would quietly supply the main checkout's code.
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "wt-cli.sh"
VENV = sys.prefix  # the venv running the tests has bin/python


def _run(script: Path, *args: str, venv: str = VENV, cwd: Path | None = None) -> subprocess.CompletedProcess:
    env = {**os.environ, "WT_CLI_VENV": venv}
    env.pop("PYTHONPATH", None)
    return subprocess.run(["bash", str(script), *args], capture_output=True, text=True, timeout=60,
                          env=env, cwd=cwd or ROOT)


def _checkout(tmp_path: Path, *, with_src: bool) -> Path:
    repo = tmp_path / "wt"
    (repo / "scripts").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    shutil.copy(SCRIPT, repo / "scripts" / "wt-cli.sh")
    if with_src:
        for pkg in ("app", "cli"):
            (repo / "src" / pkg).mkdir(parents=True)
            (repo / "src" / pkg / "__init__.py").write_text("")
    return repo


def _shadow_venv(tmp_path: Path) -> str:
    """A venv whose python finds another `src` before PYTHONPATH's and cwd,
    the way an editable install's meta-path finder can."""
    shadow = tmp_path / "shadow"
    for pkg in ("app", "cli"):
        (shadow / "src" / pkg).mkdir(parents=True)
        (shadow / "src" / pkg / "__init__.py").write_text("")
    (shadow / "sitecustomize.py").write_text(
        "import sys\n"
        "from importlib.machinery import PathFinder\n"
        "class Shadow:\n"
        "    @staticmethod\n"
        "    def find_spec(name, path=None, target=None):\n"
        f"        return PathFinder.find_spec(name, [{str(shadow)!r}]) if name == 'src' else None\n"
        "sys.meta_path.insert(0, Shadow)\n")
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    py = venv / "bin" / "python"
    py.write_text(f'#!/usr/bin/env bash\nexport PYTHONPATH="{shadow}:${{PYTHONPATH:-}}"\nexec "{sys.executable}" "$@"\n')
    py.chmod(py.stat().st_mode | stat.S_IXUSR)
    return str(venv)


PROBE = "import src.app, src.cli; print(src.app.__file__); print(src.cli.__file__)"
IN_GIT = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--show-toplevel"],
                        capture_output=True).returncode == 0


@pytest.mark.skipif(not IN_GIT, reason="the pre-push hook tests a git archive, not a checkout")
def test_runs_this_checkouts_code(tmp_path):
    r = _run(SCRIPT, "-c", PROBE, cwd=tmp_path)  # cwd elsewhere: the script still runs from its checkout
    assert r.returncode == 0, r.stderr
    for line in r.stdout.split():
        assert Path(line).resolve().is_relative_to(ROOT.resolve()), line


def test_runs_a_py_file_inside_the_checkout(tmp_path):
    repo = _checkout(tmp_path, with_src=True)
    (repo / "scripts" / "hello.py").write_text("import src.app, os; print(os.getcwd()); print(src.app.__file__)\n")
    r = _run(repo / "scripts" / "wt-cli.sh", "scripts/hello.py", cwd=repo)
    assert r.returncode == 0, r.stderr
    cwd, app = r.stdout.split()
    assert Path(cwd).resolve() == repo.resolve()
    assert Path(app).resolve() == (repo / "src" / "app" / "__init__.py").resolve()


def test_refuses_when_the_venv_resolves_src_elsewhere(tmp_path):
    repo = _checkout(tmp_path, with_src=True)
    marker = tmp_path / "ran"
    r = _run(repo / "scripts" / "wt-cli.sh", "-c", f"open({str(marker)!r}, 'w')", venv=_shadow_venv(tmp_path))
    assert r.returncode == 3, r.stdout + r.stderr
    assert "refusing to run" in r.stderr and "shadow" in r.stderr
    assert not marker.exists()


def test_refuses_a_checkout_without_src(tmp_path):
    """The real failure: with no `src` here, the main venv's editable install
    (when present) would hand over the main checkout's code."""
    repo = _checkout(tmp_path, with_src=False)
    marker = tmp_path / "ran"
    r = _run(repo / "scripts" / "wt-cli.sh", "-c", f"open({str(marker)!r}, 'w')")
    assert r.returncode == 3, r.stdout + r.stderr
    assert "refusing to run" in r.stderr
    assert not marker.exists()


def test_refuses_a_py_file_from_another_checkout(tmp_path):
    other = tmp_path / "other.py"
    other.write_text("print('ran')\n")
    repo = _checkout(tmp_path, with_src=True)
    r = _run(repo / "scripts" / "wt-cli.sh", str(other))
    assert r.returncode == 3 and "outside this checkout" in r.stderr
    assert "ran" not in r.stdout


@pytest.mark.parametrize("args", [[], ["--bogus"], ["nope"]])
def test_usage_errors(args, tmp_path):
    repo = _checkout(tmp_path, with_src=True)
    assert _run(repo / "scripts" / "wt-cli.sh", *args).returncode == 2


def test_missing_venv_is_a_clear_error(tmp_path):
    repo = _checkout(tmp_path, with_src=True)
    r = _run(repo / "scripts" / "wt-cli.sh", "-c", "pass", venv=str(tmp_path / "no-venv"))
    assert r.returncode == 2 and "WT_CLI_VENV" in r.stderr


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck not installed")
def test_shellcheck_clean():
    r = subprocess.run(["shellcheck", str(SCRIPT)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout
