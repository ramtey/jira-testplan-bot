"""gap-list.sh and mark-gap.sh: a hand qa-runner fills the automatic run's gaps (n34).

gap-list.sh's exit codes are a contract the runner acts on (0 test these,
3 nothing for a worker, 4 bot unreachable, 5 gap closed, 6 no run), and none
of them may lead to testing the whole plan in parallel again. Pinned against
a stub bot, alongside mark-gap.sh's payload and refusals.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "agents/qa-runner/scripts"

needs_tools = pytest.mark.skipif(not (shutil.which("jq") and shutil.which("curl") and shutil.which("bash")),
                                 reason="the gap scripts need bash, curl and jq")


def _gap(run_id=235, status="awaiting_review", worker=("edge_cases:0",), blocked=("happy_path:1",),
         key="SK-1"):
    gap = ([{"id": c, "title": f"Case {c}", "code": "permission_denied", "detail": "simctl ui denied",
             "worker_can_try": True, "why_not": None} for c in worker]
           + [{"id": c, "title": f"Case {c}", "code": "pr_not_merged", "detail": "#9 not merged",
               "worker_can_try": False, "why_not": "the change is not merged"} for c in blocked])
    return {"run_id": run_id, "ticket_key": key, "covered_keys": [], "status": status,
            "open": status == "awaiting_review", "plan_id": 900, "plan_version": 2,
            "progress_key": f"{key}:1-1-0-0", "evidence_dir": "/e", "counts": {}, "total_cases": 3,
            "covered": 3 - len(gap), "gap": gap, "worker_case_ids": list(worker),
            "blocked_case_ids": list(blocked)}


GETS = {
    "/tickets/SK-1/uat-gap": (200, _gap()),
    "/tickets/SK-2/uat-gap": (200, _gap(worker=(), key="SK-2")),
    "/tickets/SK-3/uat-gap": (200, _gap(status="approved", key="SK-3")),
    "/tickets/SK-4/uat-gap": (404, {"detail": {"error": "no_run", "message": "no UAT run for SK-4"}}),
    "/uat-runs/235/gap": (200, _gap()),
    "/uat-runs/77/gap": (200, _gap(run_id=77, key="SK-9")),
}
_WB = _gap(key="SK-6", worker=(), blocked=())
_WB["gap"] = [{"id": "happy_path:0", "title": "Case hp0", "code": "wrong_build", "detail": "stale app",
               "worker_can_try": True, "why_not": None,
               "needs_build": {"fix_commits": [{"repo": "acme/app", "commit": "03e2983c0a58"}], "how": "x"}}]
_WB["worker_case_ids"] = _WB["build_proof_case_ids"] = ["happy_path:0"]
GETS["/tickets/SK-6/uat-gap"] = (200, _WB)
_BK = _gap(key="SK-7")
_BK["gap"][0]["backend_check"] = {"effect": "The order is saved.", "logql": "{cluster=\"integ-west\"} |= \"x\""}
GETS["/tickets/SK-7/uat-gap"] = (200, _BK)
POSTS: list[dict] = []


class _Stub(BaseHTTPRequestHandler):
    def _send(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        self._send(*GETS.get(self.path, (404, {"detail": "Not Found"})))

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path != "/uat-runs/235/gap/results":
            return self._send(404, {"detail": "Not Found"})
        POSTS.append(body)
        if body["case_id"] == "happy_path:0":
            return self._send(409, {"detail": {"error": "case_covered", "message": "run 235 already has a pass"}})
        if (body.get("backend_check") or {}).get("observed") == "ok":
            return self._send(422, {"detail": {"error": "backend_check_evidence",
                                               "message": "backend_check.observed 'ok' says nothing that was seen"}})
        if body.get("client_id") == "seen":
            return self._send(200, {"recorded": False, "duplicate": True, "result_id": 5})
        self._send(200, {"recorded": True, "duplicate": False, "result_id": 6})

    def log_message(self, *_):
        pass


@pytest.fixture(scope="module")
def bot_url():
    server = HTTPServer(("127.0.0.1", 0), _Stub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def _sh(bot_url: str, script: str, *args: str) -> subprocess.CompletedProcess:
    env = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/tmp"), "TEST_PLAN_BOT_URL": bot_url}
    return subprocess.run(["bash", str(SCRIPTS / script), *args], capture_output=True, text=True,
                          timeout=30, env=env)


@needs_tools
def test_gap_list_names_only_the_cases_to_test(bot_url):
    r = _sh(bot_url, "gap-list.sh", "sk-1")
    assert r.returncode == 0, r.stderr
    assert "TEST [edge_cases:0]" in r.stdout and "SKIP [happy_path:1]" in r.stdout
    assert "the change is not merged" in r.stdout
    assert "GAP RUN: 235 — test only: edge_cases:0" in r.stderr


@needs_tools
@pytest.mark.parametrize("key,args,code,said", [
    ("SK-2", (), 3, "NOTHING FOR A WORKER"),
    ("SK-3", (), 5, "GAP CLOSED: run 235 is approved"),
    ("SK-4", (), 6, "NO RUN: no UAT run for SK-4"),
    ("SK-5", (), 4, "backend predates it"),
    ("SK-1", ("--run", "77"), 1, "run 77 is on SK-9, not SK-1"),
])
def test_gap_list_exit_codes(bot_url, key, args, code, said):
    r = _sh(bot_url, "gap-list.sh", key, *args)
    assert r.returncode == code, (r.stdout, r.stderr)
    assert said in r.stderr


@needs_tools
def test_gap_list_json_is_the_payload(bot_url):
    r = _sh(bot_url, "gap-list.sh", "SK-1", "--run", "235", "--json")
    assert r.returncode == 0 and json.loads(r.stdout)["worker_case_ids"] == ["edge_cases:0"]


@needs_tools
def test_mark_gap_posts_evidence_and_reports_refusals(bot_url):
    POSTS.clear()
    r = _sh(bot_url, "mark-gap.sh", "--run", "235", "--case", "edge_cases:0", "--status", "passed",
            "--evidence", "screenshot", "/e/03-large-text.png", "--evidence", "assertion", "wraps at AX5",
            "--worker", "W → QA · SK-1")
    assert r.returncode == 0, r.stderr
    assert "recorded: edge_cases:0 passed on run 235 (result 6)" in r.stdout
    sent = POSTS[-1]
    assert sent["evidence"] == [{"kind": "screenshot", "ref": "/e/03-large-text.png"},
                                {"kind": "assertion", "text": "wraps at AX5"}]
    assert sent["worker"] == "W → QA · SK-1" and sent["client_id"].startswith("gap-235-edge_cases:0-passed-")

    r = _sh(bot_url, "mark-gap.sh", "--run", "235", "--case", "happy_path:0", "--status", "passed",
            "--evidence", "assertion", "x")
    assert r.returncode == 1 and "REFUSED (409 case_covered)" in r.stderr

    r = _sh(bot_url, "mark-gap.sh", "--run", "235", "--case", "edge_cases:0", "--status", "passed",
            "--evidence", "assertion", "x", "--client-id", "seen")
    assert r.returncode == 0 and "already recorded: result 5" in r.stdout


@needs_tools
@pytest.mark.parametrize("args,said", [
    (("--status", "passed"), "needs at least one --evidence"),
    (("--status", "not_run"), "a not_run needs --code and --detail"),
    (("--status", "passed", "--evidence", "photo", "x"), "evidence kind must be"),
])
def test_mark_gap_refuses_before_sending(bot_url, args, said):
    POSTS.clear()
    r = _sh(bot_url, "mark-gap.sh", "--run", "235", "--case", "edge_cases:0", *args)
    assert r.returncode == 1 and said in r.stderr and POSTS == []


@needs_tools
def test_mark_gap_not_run_dry_run_sends_nothing(bot_url):
    POSTS.clear()
    r = _sh(bot_url, "mark-gap.sh", "--run", "235", "--case", "edge_cases:0", "--status", "not_run",
            "--code", "missing_fixture", "--detail", "needs a mixed-case office", "--dry-run")
    assert r.returncode == 0 and POSTS == []
    assert json.loads(r.stdout)["not_run"] == {"code": "missing_fixture", "detail": "needs a mixed-case office"}


@needs_tools
def test_gap_list_says_which_build_a_wrong_build_case_needs(bot_url):
    r = _sh(bot_url, "gap-list.sh", "SK-6")
    assert r.returncode == 0, r.stderr
    assert "TEST [happy_path:0]" in r.stdout
    assert "needs a build containing acme/app@03e2983c0 (mark-gap.sh --build <sha>)" in r.stdout


@needs_tools
def test_mark_gap_build_flag_sends_the_proof(bot_url):
    POSTS.clear()
    r = _sh(bot_url, "mark-gap.sh", "--run", "235", "--case", "edge_cases:0", "--status", "passed",
            "--evidence", "assertion", "x", "--build", "acme/app@03e2983c", "--build", "0123abcd",
            "--build-source", "PilotDev from origin/main")
    assert r.returncode == 0, r.stderr
    sent = POSTS[-1]
    assert sent["tested_build"] == [
        {"commit": "03e2983c", "repo": "acme/app", "source": "PilotDev from origin/main"},
        {"commit": "0123abcd", "source": "PilotDev from origin/main"}]
    assert sent["observed_build"] == "03e2983c, 0123abcd"


@needs_tools
@pytest.mark.parametrize("args,said", [
    (("--build", "xyz"), "7-40 character commit sha"),
    (("--build", "not a repo@0123abcd"), "owner/repo"),
    (("--build-source", "made it"), "--build-source needs --build"),
])
def test_mark_gap_refuses_a_bad_build_before_sending(bot_url, args, said):
    POSTS.clear()
    r = _sh(bot_url, "mark-gap.sh", "--run", "235", "--case", "edge_cases:0", "--status", "passed",
            "--evidence", "assertion", "x", *args)
    assert r.returncode == 1 and said in r.stderr and POSTS == []


# --- backend checks a worker made itself (n63, SK-3343) ---------------------------

BK = ("--backend-check", "loki_log",
      "--backend-query", '{cluster="integ-west", container="orders-api"} |= "order saved"',
      "--backend-observed", "INFO order saved id=8812 status=201",
      "--backend-observed-at", "2026-12-22T17:02:11Z")


@needs_tools
def test_gap_list_says_which_case_needs_a_backend_check(bot_url):
    r = _sh(bot_url, "gap-list.sh", "SK-7")
    assert r.returncode == 0, r.stderr
    assert ("TEST [edge_cases:0] Case edge_cases:0 — permission_denied: simctl ui denied · needs a backend check "
            "(The order is saved.; mark-gap.sh --backend-check)") in r.stdout
    assert "backend check" not in _sh(bot_url, "gap-list.sh", "SK-1").stdout


@needs_tools
def test_mark_gap_sends_the_backend_check(bot_url):
    POSTS.clear()
    r = _sh(bot_url, "mark-gap.sh", "--run", "235", "--case", "edge_cases:0", "--status", "passed",
            "--evidence", "screenshot", "/e/04.png", *BK)
    assert r.returncode == 0, r.stderr
    sent = POSTS[-1]
    assert sent["backend_check"] == {"source": "loki_log",
                                     "query": '{cluster="integ-west", container="orders-api"} |= "order saved"',
                                     "observed": "INFO order saved id=8812 status=201",
                                     "observed_at": "2026-12-22T17:02:11Z"}
    assert sent["evidence"] == [{"kind": "screenshot", "ref": "/e/04.png"}]
    # The check is part of the retry id: a different excerpt is a different result.
    other = _sh(bot_url, "mark-gap.sh", "--run", "235", "--case", "edge_cases:0", "--status", "passed",
                "--evidence", "screenshot", "/e/04.png", *BK[:-3], "INFO order saved id=8813 status=201",
                *BK[-2:], "--dry-run")
    assert json.loads(other.stdout)["client_id"] != sent["client_id"]


@needs_tools
def test_mark_gap_backend_check_alone_is_evidence_and_now_is_a_time(bot_url):
    r = _sh(bot_url, "mark-gap.sh", "--run", "235", "--case", "edge_cases:0", "--status", "passed",
            *BK[:-1], "now", "--dry-run")
    assert r.returncode == 0, r.stderr
    sent = json.loads(r.stdout)
    assert sent["evidence"] == [] and sent["backend_check"]["observed_at"].endswith("Z")
    assert sent["backend_check"]["observed_at"] != "now"


@needs_tools
def test_mark_gap_reports_a_refused_backend_check(bot_url):
    r = _sh(bot_url, "mark-gap.sh", "--run", "235", "--case", "edge_cases:0", "--status", "passed",
            *BK[:5], "ok", *BK[-2:])
    assert r.returncode == 1
    assert "REFUSED (422 backend_check_evidence): backend_check.observed 'ok' says nothing" in r.stderr


@needs_tools
@pytest.mark.parametrize("args,said", [
    (("--status", "passed", "--backend-check", "grafana", *BK[2:]), "must be loki_log, http_response"),
    (("--status", "passed", *BK[:2], *BK[4:]), "needs a non-empty --backend-query"),
    (("--status", "passed", *BK[:4], "--backend-observed", "   ", *BK[-2:]), "needs a non-empty --backend-observed"),
    (("--status", "passed", *BK[:6]), "needs a non-empty --backend-observed-at"),
    (("--status", "passed", *BK[2:]), "must be loki_log"),
    (("--status", "not_run", "--code", "backend_unchecked", "--detail", "x", *BK), "goes with a passed or failed"),
])
def test_mark_gap_refuses_an_incomplete_backend_check_before_sending(bot_url, args, said):
    POSTS.clear()
    r = _sh(bot_url, "mark-gap.sh", "--run", "235", "--case", "edge_cases:0", *args)
    assert r.returncode == 1 and said in r.stderr and POSTS == []


@needs_tools
def test_mark_gap_help_documents_the_backend_check(bot_url):
    r = _sh(bot_url, "mark-gap.sh", "--help")
    for flag in ("--backend-check", "--backend-query", "--backend-observed", "--backend-observed-at",
                 "loki_log, http_response, api_read or db_row", "--dry-run", "4 the bot could not be"):
        assert flag in r.stderr


# A manual-only case (SK-3371 run 292): a person's, listed MANUAL, never TEST;
# with nothing else open the runner gets exit 3 and runs nothing.
_MN = _gap(key="SK-8", worker=(), blocked=())
_MN["gap"] = [{"id": "happy_path:0", "title": "Flag off: no Pulse call", "code": "not_automatable",
               "detail": "Manual-only", "worker_can_try": True, "why_not": None,
               "capabilities": ["manual-only"],
               "capability_why": {"manual-only": "the plan marks this case manual only: a person runs it"}}]
_MN["manual_case_ids"] = ["happy_path:0"]
GETS["/tickets/SK-8/uat-gap"] = (200, _MN)


@needs_tools
def test_gap_list_shows_manual_cases_and_gives_the_runner_nothing(bot_url):
    r = _sh(bot_url, "gap-list.sh", "SK-8")
    assert r.returncode == 3, (r.stdout, r.stderr)
    assert "MANUAL [happy_path:0]" in r.stdout and "TEST [" not in r.stdout
    assert "a person runs it" in r.stdout and "TEST 0; SKIP 0; MANUAL 1" in r.stdout
    assert "manual-only" in r.stderr
