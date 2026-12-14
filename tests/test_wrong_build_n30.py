"""n30: a pre-run wrong-build check on integ.

``feature/forms-reskin-climb`` auto-deploys to shared integ and replaces the
dev build of files-ui (h4, 2026-12-11): SK-2435 lost 14–20 h, SK-3325 at
least 2.4 h, and Swarm pilot #1 about 3 h. Before a UAT run routes cases and
before a Swarm handoff is sent, the build integ runs must come from an
expected line (dev / main), or the run and the handoff are held with "integ
files-ui is on <tag> from <line>, not a dev build". A tag that cannot be read
or does not name its line says "couldn't confirm", never a wrong build.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException
from mongomock_motor import AsyncMongoMockClient

from src.app import build_line, deploy_check
from src.app.config import settings
from src.app.db.base import utcnow
from src.app.services import integ_waits, qa_router, swarm_autosend, swarm_followup, swarm_handoff, uat_runs

REPO = "example-org/files-ui"
FIX = "e5817ee1234567890abcdef1234567890abcdef0"
RESKIN = "featureforms-reskin-climb-c78477f"
WARNING = (f"integ files-ui is on {RESKIN} from featureforms-reskin-climb, not a dev build; "
           "results may not reflect the fix")
FIXTURES = Path(__file__).parent / "fixtures" / "sk2435"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setattr(settings, "uat_test_env", "integ")
    monkeypatch.setattr(settings, "integ_expected_build_lines", "dev,develop,main,master,release*,hotfix*")


def _target(tag, *, included=True, error=None, source_branch="SK-2435-fix-upload", dest="dev"):
    return {"repo": REPO, "commit": FIX, "platform": "web", "changed": [],
            "deploy": [{"env": "integ", "source": "x/integ-west/values.yaml", "tag": tag,
                        "deployed_commit": (tag or "")[-7:] or None, "error": error,
                        "included": None if error else included, "detail": None, "ships": None},
                       {"env": "staging", "source": "x/staging-east/values.yaml", "tag": "hotfixv2.56.4-f03c49e",
                        "deployed_commit": "f03c49e", "error": None, "included": False, "detail": None,
                        "ships": None}],
            "gate": {"prs": [{"number": 528, "status": "MERGED", "sha": FIX, "match": "branch",
                              "reason": "branch starts with SK-2435",
                              "source_branch": source_branch, "destination_branch": dest}],
                     "pr": None, "later": [], "set_aside": [], "superseded": []}}


def _ticket(target):
    return {"targets": [target], "builds": [uat_runs._build_for(target, [])], "deploy_errors": [],
            "dev_status_unavailable": False, "summary": "Upload fix", "status": "In Testing",
            "issue_type": "Bug", "pr_count": 1}


# --- the line of a tag ------------------------------------------------------


@pytest.mark.parametrize("tag, line", [
    ("dev-1a9251f", "dev"), (RESKIN, "featureforms-reskin-climb"),
    ("releasev2.55.2-6c30f9a", "releasev2.55.2"), ("latest", None), (None, None)])
def test_line_of(tag, line):
    assert build_line.line_of(tag) == line


def test_a_dev_build_passes():
    c = build_line.check({"env": "integ", "tag": "dev-1a9251f"}, repo=REPO)
    assert c["state"] == "expected" and c["text"] is None


def test_a_reskin_build_warns():
    c = build_line.check({"env": "integ", "tag": RESKIN}, repo=REPO)
    assert c["state"] == "other"
    assert c["text"] == WARNING


@pytest.mark.parametrize("copy", [
    {"env": "integ", "tag": None, "error": "GitHub 502 reading values.yaml"},
    {"env": "integ", "tag": "latest"}])
def test_an_unreadable_build_says_couldnt_confirm_never_wrong(copy):
    c = build_line.check(copy, repo=REPO)
    assert c["state"] == "unknown"
    assert c["text"].startswith("couldn't confirm")
    assert "not a dev build" not in c["text"]
    assert build_line.wrong([c]) == []


def test_the_tickets_own_branch_is_expected():
    # A ticket built on the reskin branch is tested on the reskin build.
    t = _target(RESKIN, dest="feature/forms-reskin-climb")
    assert build_line.wrong(build_line.for_target(t, t["deploy"])) == []


def test_the_expected_lines_are_configurable(monkeypatch):
    # Default: release and hotfix builds carry dev's work (SK-3031).
    assert build_line.check({"tag": "releasev2.55.2-6c30f9a"}, repo=REPO)["state"] == "expected"
    monkeypatch.setattr(settings, "integ_expected_build_lines", "dev")
    assert build_line.check({"tag": "releasev2.55.2-6c30f9a"}, repo=REPO)["state"] == "other"
    monkeypatch.setattr(settings, "integ_expected_build_lines", "main")
    assert build_line.check({"tag": "dev-1a9251f"}, repo=REPO)["state"] == "other"


def test_staging_release_lines_are_not_checked():
    t = _target("dev-1a9251f")
    checks = build_line.for_target(t, t["deploy"])
    assert [c["env"] for c in checks] == ["integ"]


# --- UAT runs ---------------------------------------------------------------


def test_run_build_on_dev_routes_the_case():
    b = uat_runs._build_for(_target("dev-8669c55"), [])
    assert b["status"] == "included" and b["wrong_build"] == []
    assert b["build_line"] == [{"env": "integ", "tag": "dev-8669c55", "line": "dev", "state": "expected"}]
    routing = uat_runs.route_cases([{"id": "c1", "case": {"surface": "web", "title": "x"}}],
                                   [_target("dev-8669c55")], [b], {"web": {"surfaces": ["web"], "repos": [REPO]}})
    assert routing["c1"]["leg"] == "web" and routing["c1"]["not_run"] is None


def test_run_on_a_reskin_build_with_the_fix_waits_for_a_dev_build():
    t = _target(RESKIN, included=True)
    b = uat_runs._build_for(t, [])
    assert b["status"] == "included"          # the read is said as read
    assert b["wrong_build"] == [WARNING]
    routing = uat_runs.route_cases([{"id": "c1", "case": {"surface": "web", "title": "x"}}],
                                   [t], [b], {"web": {"surfaces": ["web"], "repos": [REPO]}})
    assert routing["c1"]["leg"] is None
    assert routing["c1"]["not_run"] == {"code": "waiting_for_build", "detail": f"{REPO}: {WARNING}"}


def test_run_on_a_reskin_build_without_the_fix_says_why():
    # SK-2435, 2026-12-09 09:05 UTC (stored fixture): the reskin build lacked #528.
    state = json.loads((FIXTURES / "deploy_state_reskin_integ.json").read_text())["deploy_state"]
    integ = next(d for d in state if d["env"] == "integ")
    t = _target(integ["tag"], included=False)
    b = uat_runs._build_for(t, [])
    assert b["status"] == "not_included"
    routing = uat_runs.route_cases([{"id": "c1", "case": {"surface": "web", "title": "x"}}],
                                   [t], [b], {"web": {"surfaces": ["web"], "repos": [REPO]}})
    detail = routing["c1"]["not_run"]["detail"]
    assert routing["c1"]["not_run"]["code"] == "waiting_for_build"
    assert "which does not contain e5817ee" in detail and WARNING in detail


def test_run_on_an_unreadable_build_is_couldnt_confirm():
    b = uat_runs._build_for(_target(None, error="GitHub 502 reading values.yaml"), [])
    assert b["status"] == "unverifiable"
    assert b["wrong_build"] == []
    assert b["build_line"][0]["state"] == "unknown"


# --- the deploy check -------------------------------------------------------


def test_deploy_check_dev_build_is_ok():
    check = deploy_check.evaluate(_ticket(_target("dev-8669c55")), "uat")
    assert check["status"] == "ok" and check["wrong_build"] == []


def test_deploy_check_reskin_build_is_a_warning_not_a_missing_fix():
    check = deploy_check.evaluate(_ticket(_target(RESKIN)), "uat")
    assert check["status"] == "warning" and check["needs_confirmation"]
    assert check["repos"][0]["state"] == "wrong_build"
    assert check["lines"] == [WARNING]
    assert "is not on integ" not in " ".join(check["lines"])
    assert deploy_check.comment_line(check) == f"Deploy check: {WARNING}."


def test_deploy_check_unreadable_build_is_unconfirmed():
    check = deploy_check.evaluate(_ticket(_target(None, error="GitHub 502 reading values.yaml")), "uat")
    assert check["status"] == "unconfirmed"
    assert check["wrong_build"] == []
    assert not any("not a dev build" in line for line in check["lines"])


def test_deploy_check_reskin_build_without_the_fix_keeps_the_missing_fix_first():
    # SK-2435's replay: the missing fix is what to confirm; the line is the why.
    check = deploy_check.evaluate(_ticket(_target(RESKIN, included=False)), "uat")
    assert check["status"] == "warning" and check["repos"][0]["state"] == "not_deployed"
    assert check["lines"] == [f"files-ui fix e5817ee is not on integ (integ runs {RESKIN})"]
    assert WARNING in check["notes"] and check["wrong_build"] == [WARNING]


def test_swarm_gate_with_the_fix_missing_also_says_not_a_dev_build():
    ticket = _ticket(_target(RESKIN, included=False))
    gate = swarm_handoff.build_gate(deploy_check.evaluate(ticket, "uat"), ticket, [REPO])
    assert gate["status"] == "not_deployed" and gate["wrong_build"] == [WARNING]
    assert gate["text"] == (f"Not sendable yet: files-ui fix e5817ee is not on integ (integ runs {RESKIN}); "
                            f"{WARNING}.")


def test_release_step_never_checks_the_line():
    check = deploy_check.evaluate(_ticket(_target(RESKIN)), "release")
    assert check["wrong_build"] == []


# --- Swarm --------------------------------------------------------------------


KEY = "SK-2435"


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setattr(settings, "swarm_slack_channel", "D0TEST")
    monkeypatch.setattr(settings, "swarm_max_cases", 10)

    async def live(db, key):
        return 5
    monkeypatch.setattr(swarm_handoff, "_live_plan_id", live)
    return AsyncMongoMockClient()["n30_test"]


async def _route(db, gate="confirmed"):
    case = {"id": "happy_path:0", "title": "Upload", "preconditions": [], "steps": ["Upload a PDF"],
            "expected": "It uploads", "account": "Forms integ"}
    js = {"ticket": KEY, "plan_id": 5, "builds": [{"repo": REPO}], "cases": [case], "shared_preconditions": [],
          "out_of_scope": [], "return": {"where": "files in this DM thread"}}
    await db[qa_router.COLLECTION].insert_one({
        "ticket_key": KEY, "plan_id": 5, "created_at": utcnow(), "route": "swarm",
        "cases": {"swarm": ["happy_path:0"]}, "placement": {"happy_path:0": {"repos": [REPO]}},
        "handoff": {"state": "pending_approval", "state_at": utcnow(), "json": js,
                    "dm_text": f"*Swarm handoff: {KEY}*", "file_name": f"{KEY}-swarm.json",
                    "gate": {"status": gate}, "blocked_reasons": [], "built_at": utcnow()}})


def test_swarm_gate_on_a_reskin_build_is_wrong_build_and_blocks_the_handoff():
    ticket = _ticket(_target(RESKIN))
    check = deploy_check.evaluate(ticket, "uat")
    gate = swarm_handoff.build_gate(check, ticket, [REPO])
    assert gate["status"] == "wrong_build"
    assert gate["text"] == f"Not sendable yet: {WARNING}."
    stored = swarm_handoff._stored({"gate": gate, "json": {"cases": [{"id": "x"}]}, "dm_text": "",
                                    "file_name": "f.json"}, check, utcnow())
    assert stored["state"] == "blocked"
    assert stored["blocked_reasons"] == [f"wrong build on integ: {WARNING}"]


@pytest.mark.asyncio
async def test_swarm_autosend_is_held_on_a_wrong_build(db):
    await _route(db)

    async def reskin(key):
        return _ticket(_target(RESKIN))
    prep = await swarm_autosend.prepare(db, KEY, slack_read=None, read_builds=reskin)
    fresh = next(g for g in prep["gates"] if g["gate"] == "deploy_check_fresh")
    assert fresh["ok"] is False and fresh["status"] == "wrong_build"
    assert WARNING in fresh["detail"]
    assert prep["sendable"] is False


@pytest.mark.asyncio
async def test_swarm_autosend_watch_line_says_the_wrong_build(db, monkeypatch):
    await _route(db)
    monkeypatch.setattr(settings, "swarm_autosend_retry_minutes", 0)
    monkeypatch.setattr(settings, "swarm_pending_hold_hours", 24)

    async def reskin(key, jira=None):
        return _ticket(_target(RESKIN))
    monkeypatch.setattr(uat_runs, "read_ticket_builds", reskin)

    def never(*a, **kw):
        raise AssertionError("no Slack read or send on a wrong build")
    lines = await swarm_followup.autosend_pending(db, cwd="/tmp", runner=never)
    assert len(lines) == 1 and lines[0].startswith(f"swarm auto-send {KEY}: not sent: deploy_check_fresh")
    assert WARNING in lines[0]


@pytest.mark.asyncio
async def test_swarm_autosend_on_an_unreadable_build_is_not_checked_never_wrong(db):
    await _route(db)

    async def down(key):
        raise RuntimeError("GitHub 502")
    prep = await swarm_autosend.prepare(db, KEY, slack_read=None, read_builds=down)
    fresh = next(g for g in prep["gates"] if g["gate"] == "deploy_check_fresh")
    assert fresh["ok"] is None and "could not be read" in fresh["detail"]
    assert "not a dev build" not in fresh["detail"]
    assert prep["sendable"] is False


@pytest.mark.asyncio
async def test_swarm_manual_send_is_refused_on_a_wrong_build(db, monkeypatch):
    await _route(db)

    async def reskin(key, jira=None):
        return _ticket(_target(RESKIN))
    monkeypatch.setattr(uat_runs, "read_ticket_builds", reskin)

    async def free(db, **kw):
        return None
    monkeypatch.setattr(qa_router, "swarm_busy", free)

    class NeverSend:
        async def send(self, *a, **kw):
            raise AssertionError("must not post")
    with pytest.raises(HTTPException) as e:
        await swarm_handoff.send(db, KEY, confirm=True, sender=NeverSend())
    assert e.value.status_code == 409 and e.value.detail["error"] == "wrong_build"
    assert WARNING in e.value.detail["message"]
    doc = await qa_router.latest_for_ticket(db, KEY)
    assert doc["handoff"]["state"] == "pending_approval"


# --- integ waits (h4) ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_wrong_build_opens_a_wait_and_is_counted(db):
    t0 = datetime(2026, 12, 9, 9, 5, tzinfo=timezone.utc)
    wrong = uat_runs._build_for(_target(RESKIN, included=True), [])
    await integ_waits.observe(db, KEY, [wrong], source="build_check", now=t0)
    await integ_waits.observe(db, KEY, [wrong], source="build_check", now=t0.replace(hour=12))
    dev = uat_runs._build_for(_target("dev-8669c55"), [])
    await integ_waits.observe(db, KEY, [dev], source="build_check", now=t0.replace(hour=16, minute=53))
    s = await integ_waits.summary(db, now=t0.replace(hour=18))
    assert s["waits"] == 1 and s["waits_wrong_build"] == 1 and s["open_waits"] == 0
    assert s["rows"][0]["cause"] == "wrong_build" and s["rows"][0]["hours"] == 7.8
    assert s["tickets_wrong_build"] == 1
    assert s["wrong_builds"][0]["tag"] == RESKIN and s["wrong_builds"][0]["reads"] == 2
    text = integ_waits.render(s)
    assert "Integ on a non-dev build: 1 build(s) seen on 1 ticket(s)" in text
    assert f"{RESKIN} (line featureforms-reskin-climb, fix in it)" in text
