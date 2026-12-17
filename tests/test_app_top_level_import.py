"""pass_ticket.py imports the bot as top-level ``app`` (PYTHONPATH=src). A
relative import that climbs above ``app`` breaks there, e.g. the deploy check
read failed with "attempted relative import beyond top-level package"."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_plan_service_imports_as_top_level_app():
    code = "import app.services.plan_service, app.authz_check, app.load_check, app.deploy_check"
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                       env={"PYTHONPATH": str(ROOT / "src"), "PATH": "/usr/bin:/bin"},
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-800:]
