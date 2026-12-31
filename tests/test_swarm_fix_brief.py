"""Swarm fix brief (c5 step 1): a failed case packaged for Swarm, dry run only.

* the brief carries the case, repro, expected vs actual, evidence, build,
  the ticket's own PRs with the nearest files, and the do-not-merge ask;
* logins become labels; another ticket's PR never grounds it;
* a failed GitHub read is said as a failed read, never as "no files";
* drafts are saved as ``draft`` files + a row, and NOTHING sends: no code path
  in the module or route posts to Slack or messages Swarm. The CLI's one send
  is its ``--send`` branch (c5 step 2, ``tests/test_swarm_fix_send.py``).
"""

from __future__ import annotations

import ast
import json
from copy import deepcopy
from pathlib import Path

import httpx
import pytest

from src.app import slack_client
from src.app.db.models.case_result import CaseResult
from src.app.github_client import FileChange, PRDetails
from src.app.services import swarm_autosend, swarm_fix_brief, swarm_handoff, uat_runs
from tests.test_uat_runs import BODY, _live_plan, _start, api, db  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
OWN = "https://github.com/acme/mobile-app/pull/7"
OTHER = "https://github.com/acme/mobile-app/pull/8"


def _body():
    body = deepcopy(BODY)
    body["happy_path"][0].update({
        "title": "Saves an order",
        "preconditions": "Precondition: S1 passed. Signed in as (qa.user@example.com).",
        "steps": ["Open the order screen", "Unverified — not checked against the app's inputs (rule P): Tap Save"],
        "expected": "The order confirmation appears.",
        "credentials": "Integ QA account",
    })
    body["shared_preconditions"] = [{"id": "S1", "text": "An integ account with one order."}]
    body["source_provenance"] = {"pull_requests": [
        {"number": 7, "repository": "acme/mobile-app", "url": OWN, "title": "SK-1 save orders",
         "state": "merged", "merge_commit_sha": "abc1234def", "head_sha": "fff0000",
         "merged_at": "2026-12-11T00:00:00Z"},
        {"number": 8, "repository": "acme/mobile-app", "url": OTHER, "title": "SK-9 other work",
         "state": "merged", "set_aside": True, "ticket_match": "other"},
    ]}
    return body


class FakeGitHub:
    def __init__(self, fail=False):
        self.fail, self.calls = fail, []

    async def fetch_pr_details(self, url, include_patch=False, include_comments=True):
        self.calls.append(url)
        if self.fail:
            raise httpx.ConnectError("offline")
        return PRDetails(number=7, title="t", description=None, state="merged", merged=True, files_changed=[
            FileChange("package-lock.json", "modified", 1, 1, 2, "@@ -1 +1 @@\n-a\n+b"),
            FileChange("Tests/OrderScreenTests.swift", "modified", 10, 0, 10, "@@ -1 +1 @@\n+func testOrder()"),
            FileChange("App/OrderScreen.swift", "modified", 5, 1, 6,
                       "@@ -1,2 +1,2 @@\n context\n@@ -10,2 +10,3 @@\n-old save\n+confirmation order save"),
        ], total_additions=16, total_deletions=2, total_changes=18, comments=[])


async def _failed(db, monkeypatch, *, text="No confirmation; signed in as qa+agent2."):
    await _live_plan(db, body=_body())
    run = await _start(db, monkeypatch)
    Path(run.evidence_dir).mkdir(parents=True)
    (Path(run.evidence_dir) / "fail.png").write_bytes(b"x")
    await uat_runs.record_result(db, run, leg="mobile", payload={"attempt_id": run.legs["mobile"]["attempt_id"],
        "case_id": "happy_path:0", "status": "failed", "observed_environment": "integ, signed in as qa+agent2",
        "evidence": [{"kind": "screenshot", "ref": str(Path(run.evidence_dir) / "fail.png"), "text": text},
                     {"kind": "video_ts", "ref": str(Path(run.evidence_dir) / "w.mp4"), "at_s": 42,
                      "text": "Spinner, no confirmation"}]})
    return run


@pytest.mark.asyncio
async def test_a_failed_case_becomes_a_complete_brief(db, monkeypatch):
    run = await _failed(db, monkeypatch)
    gh = FakeGitHub()
    [b] = await swarm_fix_brief.briefs(db, "sk-1", github=gh)
    j = b["json"]
    assert j["dry_run"] is True and j["state"] == "draft"
    assert j["source"] == f"UAT run {run.id}" and j["case"]["id"] == "happy_path:0"
    assert j["repro"]["steps"] == ["Open the order screen", "Tap Save"]
    assert j["repro"]["shared_preconditions"] == [{"id": "S1", "text": "An integ account with one order."}]
    assert j["expected"] == "The order confirmation appears."
    assert "No confirmation" in j["actual"]
    assert {"kind": "screenshot", "file": "fail.png", "text": j["evidence"][0]["text"]} == j["evidence"][0]
    assert j["evidence"][1]["at_s"] == 42
    assert any("fix commit" in line or "deploy" in line for line in j["build_tested"])
    assert "never merge" in j["ask"].lower() and "draft fix pr only" in j["ask"].lower()
    # Own-PRs rule: SK-9's PR is set aside and never read or shown.
    assert gh.calls == [OWN]
    [change] = j["likely_change"]
    assert change["pr"] == 7 and change["files_changed"] == 3
    names = [f["file"] for f in change["files"]]
    assert names[0] == "App/OrderScreen.swift" and names[-1] == "package-lock.json"
    assert "+confirmation order save" in change["files"][0]["excerpt"]
    assert "## Ask" in b["markdown"] and "DRAFT, not sent" in b["markdown"]


@pytest.mark.asyncio
async def test_logins_become_labels_and_the_brief_passes_the_pii_scan(db, monkeypatch):
    await _failed(db, monkeypatch)
    [b] = await swarm_fix_brief.briefs(db, "SK-1", github=FakeGitHub())
    blob = json.dumps(b["json"]) + b["markdown"] + b["dm_text"]
    assert "qa+agent2" not in blob and "qa.user@example.com" not in blob
    assert "the 'agent2' login" in b["json"]["environment"]
    assert b["pii_hits"] == []


@pytest.mark.asyncio
async def test_a_failed_diff_read_is_reported_not_called_empty(db, monkeypatch):
    await _failed(db, monkeypatch)
    [b] = await swarm_fix_brief.briefs(db, "SK-1", github=FakeGitHub(fail=True))
    [change] = b["json"]["likely_change"]
    assert "files" not in change and change["files_note"] == "could not read the diff (ConnectError)"


@pytest.mark.asyncio
async def test_before_send_holds_until_a_bug_ticket_is_filed(db, monkeypatch):
    run = await _failed(db, monkeypatch)
    [b] = await swarm_fix_brief.briefs(db, "SK-1", with_diff=False)
    assert any("no bug ticket filed" in why for why in b["before_send"])
    await db["uat_bug_drafts"].insert_one({"_id": 1, "run_id": run.id, "case_id": "happy_path:0",
                                           "state": "filed", "jira_key": "SK-42", "title": "Order not saved"})
    [b] = await swarm_fix_brief.briefs(db, "SK-1", with_diff=False)
    assert b["json"]["bug_ticket"]["jira_key"] == "SK-42"
    assert not any("bug ticket" in why for why in b["before_send"])


@pytest.mark.asyncio
async def test_failures_recorded_outside_a_run_are_found_by_ticket(db, monkeypatch):
    # SK-3261: Swarm's import marked edge_cases:6 failed on the plan, no run.
    plan = await _live_plan(db, body=_body())
    await db[CaseResult.__collection__].insert_one(CaseResult(
        id=500, progress_key="SK-1:1", plan_id=plan.id, case_id="happy_path:0", status="failed",
        actor={"kind": "agent"}, source="swarm_import",
        evidence=[{"kind": "assertion", "text": "Reload was accepted."}]).model_dump(by_alias=True))
    [b] = await swarm_fix_brief.briefs(db, "SK-1", case_id="happy_path:0", with_diff=False)
    assert b["json"]["source"] == f"plan {plan.id} marks (no UAT run)"
    assert b["json"]["actual"] == "Reload was accepted."
    with pytest.raises(swarm_fix_brief.BriefRefused) as e:
        await swarm_fix_brief.briefs(db, "SK-1", case_id="edge_cases:0", with_diff=False)
    assert e.value.code == "case_not_failed"


@pytest.mark.asyncio
async def test_no_failure_is_refused(db, monkeypatch):
    await _live_plan(db, body=_body())
    await _start(db, monkeypatch)
    with pytest.raises(swarm_fix_brief.BriefRefused) as e:
        await swarm_fix_brief.briefs(db, "SK-1")
    assert e.value.code == "no_failure"


@pytest.mark.asyncio
async def test_save_writes_a_draft_file_and_row(db, monkeypatch, tmp_path):
    run = await _failed(db, monkeypatch)
    [b] = await swarm_fix_brief.briefs(db, "SK-1", with_diff=False)
    saved = await swarm_fix_brief.save(db, b, evidence_dir=b["evidence_dir"])
    md = Path(saved["markdown_path"])
    assert md == Path(run.evidence_dir) / "swarm-fix-briefs" / "happy_path_0.md"
    assert md.read_text() == b["markdown"]
    assert json.loads(Path(saved["json_path"]).read_text())["case"]["id"] == "happy_path:0"
    row = await db[swarm_fix_brief.COLLECTION].find_one({"_id": saved["id"]})
    assert row["state"] == "draft" and row["dry_run"] is True
    # The stored shape is the handoff's: a future live send can split it as is.
    messages, problem = swarm_autosend.messages_for(row)
    assert messages[0]["text"].startswith("[agent] *Swarm fix brief: SK-1*") and problem is None
    out = await swarm_fix_brief.save(db, b, evidence_dir=None, out=str(tmp_path / "x.md"))
    assert out["markdown_path"] == str(tmp_path / "x.md")


@pytest.mark.asyncio
async def test_the_route_returns_briefs_and_writes_nothing(db, monkeypatch, api):  # noqa: F811
    await _failed(db, monkeypatch)
    r = await api.get("/tickets/SK-1/swarm-fix-brief", params={"diff": "false"})
    assert r.status_code == 200
    out = r.json()
    assert out["dry_run"] is True and out["send"] == "disabled"
    assert out["briefs"][0]["brief"]["case"]["id"] == "happy_path:0"
    assert await db[swarm_fix_brief.COLLECTION].count_documents({}) == 0
    r = await api.get("/tickets/SK-2/swarm-fix-brief", params={"diff": "false"})
    assert r.status_code == 404 and r.json()["detail"]["error"] == "no_failure"


# ---------------------------------------------------------------------------
# Nothing sends
# ---------------------------------------------------------------------------

SEND_NAMES = {"slack_client", "swarm_autosend", "SlackApiSender", "SlackSender", "send", "send_message",
              "post_message", "chat_postMessage", "claim_send", "mark_sent", "run_headless", "send_prompt",
              "results_slack", "slack_send_message", "post"}
SEND_TEXT = ("chat.postMessage", "slack.com/api", "hooks.slack.com", "slack_send_message", "conversations.open")


def _referenced(path: Path) -> set[str]:
    tree = ast.parse(path.read_text())
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update(a.name.split(".")[-1] for a in node.names)
            if isinstance(node, ast.ImportFrom) and node.module:
                names.update(node.module.split("."))
    return names


def _route_source() -> str:
    src = (ROOT / "src/app/uat_routes.py").read_text()
    start = src.index('@router.get("/tickets/{ticket_key}/swarm-fix-brief")')
    return src[start:src.index("@router", start + 10)]


@pytest.mark.parametrize("rel", ["src/app/services/swarm_fix_brief.py"])
def test_no_code_path_posts_to_slack_or_messages_swarm(rel):
    path = ROOT / rel
    assert not (_referenced(path) & SEND_NAMES), _referenced(path) & SEND_NAMES
    text = path.read_text()
    assert not [t for t in SEND_TEXT if t in text]


def test_the_route_has_no_send_path():
    tree = ast.parse(_route_source())
    names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    names |= {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert not (names & SEND_NAMES)
    assert "post" not in {d.func.attr for d in tree.body[0].decorator_list if isinstance(d, ast.Call)}


@pytest.mark.asyncio
async def test_building_and_saving_never_reach_slack(db, monkeypatch):
    calls = []

    def boom(*a, **k):
        calls.append(a)
        raise AssertionError("a dry-run brief tried to send")

    monkeypatch.setattr(swarm_handoff.SlackApiSender, "send", boom, raising=False)
    monkeypatch.setattr(swarm_autosend, "run_headless", boom)
    for name in dir(slack_client):
        if callable(getattr(slack_client, name)) and not name.startswith("_") and name[0].islower():
            monkeypatch.setattr(slack_client, name, boom)
    real_post = httpx.AsyncClient.post

    async def no_post(self, url, *a, **k):
        if "slack" in str(url):
            boom(url)
        return await real_post(self, url, *a, **k)

    monkeypatch.setattr(httpx.AsyncClient, "post", no_post)
    await _failed(db, monkeypatch)
    for b in await swarm_fix_brief.briefs(db, "SK-1", github=FakeGitHub()):
        await swarm_fix_brief.save(db, b, evidence_dir=b["evidence_dir"])
    assert calls == []
