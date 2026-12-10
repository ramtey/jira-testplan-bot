"""Who tests a ticket entering testing, and the Swarm handoff (goal N1).

Why this file exists
--------------------
Until N1 every ticket entering In Testing queued a local UAT run. Swarm, an
outside test team with integ logins for Forms and DigiSign web, ran pilot #1
on SK-2435 from a handoff JSON built by hand. N1 makes the queue watcher
decide the route per ticket (local runner, Swarm, or both) by rules, build the
Swarm handoff in pilot #1's shape automatically, and hold it for Ram: nothing
is ever sent to Slack, Jira or anyone without his explicit confirmation.

What these tests hold:

* SK-2435 (plan 879) at pilot time: the built handoff hands off the same 7
  cases, with the same text (internal notes stripped, the account username
  replaced by its label), the same shared preconditions, builds and out of
  scope list as pilot #1. Known differences: the gate's time and build (live
  read), one reason's wording, and the generic return template;
* an iOS/API ticket shaped like SK-3309 routes to the local runner, by rules,
  with no model call;
* the rules R0-R6, the model fallback (and its failure, said, never read as
  an answer), the PII scan, the build gate, the one-ticket-at-a-time limit;
* the watcher still queues the local run exactly as before when no Swarm login
  is configured, and queues nothing for a Swarm-only route;
* the send path, with a fake Slack client only: confirmation required, sent
  once, refused while blocked, busy or PII-flagged, and a failed send leaves
  the handoff sendable.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import HTTPException

from src.app import deploy_check
from src.app.build_targets import build_targets
from src.app.config import settings
from src.app.repositories import case_result_repository
from src.app.services import queue_watcher, swarm_handoff, qa_router, uat_runs
from src.app.services.uat_runs import _build_for
from tests.test_uat_runs import _live_plan, api, db  # noqa: F401

FIX = Path(__file__).parent / "fixtures" / "sk2435"
BODY_879 = json.loads((FIX / "plan879_body.json").read_text())
PILOT = json.loads((FIX / "swarm_pilot_1.json").read_text())
TICKET = json.loads((FIX / "ticket.json").read_text())
PILOT_CASES = ["happy_path:0", "happy_path:1", "happy_path:2", "happy_path:3",
               "edge_cases:1", "edge_cases:2", "regression_checklist:1"]

FORMS = {"Forms integ": {"repos": ["example-org/files-ui"], "base_url": "https://forms.integ.example.com",
                         "mentions": [r"\bForms\b"]}}


def _ticket(state_file: str = "deploy_state_fix_on_integ.json", prs=None, targets=None) -> dict:
    prs = prs if prs is not None else TICKET["pull_requests"]
    state = json.loads((FIX / state_file).read_text())["deploy_state"]
    targets = targets if targets is not None else build_targets(prs, None, state, [])
    return {"issue_type": "Story", "status": "In Testing", "summary": "Forms web responsive menu update",
            "dev_status_unavailable": False, "targets": targets,
            "builds": [_build_for(t, prs) for t in targets], "pr_count": len(prs), "deploy_errors": []}


@pytest.fixture
def swarm(monkeypatch):
    monkeypatch.setattr(settings, "swarm_logins", FORMS)
    monkeypatch.setattr(settings, "swarm_missing_logins", {"Pilot web": r"\bPilot\b"})
    monkeypatch.setattr(settings, "uat_test_env", "integ,integ-west")
    monkeypatch.setattr(qa_router, "mac_load", lambda: 2.0)


def _reads(monkeypatch, payload):
    async def read(key, jira=None):
        return payload
    monkeypatch.setattr(uat_runs, "read_ticket_builds", read)


async def _human_pass(db, plan, case_id, key="SK-2435:4-3-1-2-1"):
    await case_result_repository.record(
        db, progress_key=key, plan_id=plan.id, case_id=case_id, status="passed",
        actor={"kind": "human", "email": "sam@example.com", "name": "Sam"}, source="browser")


class NoModel:
    """An LLM that must not be called."""

    async def _post_messages(self, *a, **kw):
        raise AssertionError("the rules should have decided without a model call")


class FakeSlack:
    def __init__(self, fail: Exception | None = None):
        self.sent = []
        self.fail = fail

    async def send(self, channel, text, file_name, content):
        if self.fail:
            raise self.fail
        self.sent.append({"channel": channel, "text": text, "file_name": file_name,
                          "json": json.loads(content)})
        return {"file_id": "F1", "permalink": "https://slack.example/F1"}


# ---------------------------------------------------------------------------
# SK-2435: pilot #1 parity
# ---------------------------------------------------------------------------


async def _sk2435(db, monkeypatch, state_file="deploy_state_fix_on_integ.json"):
    plan = await _live_plan(db, body=BODY_879, ticket_key="SK-2435")
    # At pilot time these two had passes, and pilot #1 listed them as such.
    for cid in ("edge_cases:0", "regression_checklist:0"):
        await _human_pass(db, plan, cid)
    _reads(monkeypatch, _ticket(state_file))
    return plan


@pytest.mark.asyncio
async def test_sk2435_hands_off_pilot_1s_cases_verbatim(db, monkeypatch, swarm):
    await _sk2435(db, monkeypatch)
    routed = await qa_router.route_ticket(db, "SK-2435", ticket_status="In Testing", llm=NoModel())
    doc = await qa_router.latest_for_ticket(db, "SK-2435")
    # The Pilot send-agreement case needs a login Swarm lacks: the local
    # runner takes it, so the route is both (R6), not Swarm alone.
    assert (doc["route"], doc["rule"], doc["decided_by"]) == ("both", "R6", "rules")
    assert doc["cases"]["swarm"] == PILOT_CASES
    assert doc["cases"]["local"] == ["integration_tests:0"]
    h = doc["handoff"]
    assert h["state"] == "pending_approval" and h["pii_hits"] == [] and h["blocked_reasons"] == []
    built = h["json"]
    for k in ("ticket", "plan_version", "progress_key", "base_url", "viewport",
              "shared_preconditions"):
        assert built[k] == PILOT[k], k
    pilot_cases = [dict(case) for case in PILOT["cases"]]
    # The historical hand-built pilot attached the regression risk rationale.
    pilot_cases[-1]["title"] = (
        "Feature-flagged tabs on mobile Steps: 1. At 390px and at 1280px width, open the same buyer file. "
        "Expected: both widths show the same set of tabs (for example, Home Estimate appears at both or at "
        "neither). Check: compare the tab lists."
    )
    assert built["cases"] == pilot_cases
    assert [b | {} for b in built["builds"]] == PILOT["builds"]
    assert [r["id"] for r in built["out_of_scope"]] == [r["id"] for r in PILOT["out_of_scope"]]
    assert [r["why"] for r in built["out_of_scope"]][1:] == [r["why"] for r in PILOT["out_of_scope"]][1:]
    assert built["out_of_scope"][0]["why"] == "needs a Pilot web login Swarm does not have"
    assert built["gate"].startswith("Build already confirmed by us: integ files-ui contains e5817ee (PR #528) as of ")
    assert "integ files-ui dev-8669c55" in built["gate"]
    assert built["return"]["run"]["files_ui_build_seen"] == PILOT["return"]["run"]["files_ui_build_seen"]
    assert "qa-agent7" not in json.dumps(built)
    # The local half was queued exactly as before.
    assert routed.queued_run_id is not None


def test_internal_notes_are_stripped_and_the_rest_kept_verbatim():
    af = ("BLOCKED BY SETUP (rule AF): not deployed per the deployment read at 2026-12-07 22:50 UTC: "
          "integ runs dev-cf84a26, which does not contain the change (a/b.yaml) — run once it exists. "
          "Precondition: Build check passed for files-ui (see Build check at the top of the plan). "
          "Precondition: S1 and S2 passed.")
    assert swarm_handoff.strip_notes(af) == "Precondition: S1 and S2 passed."
    assert swarm_handoff.strip_notes(
        "Unverified — not checked against the files-ui web app (example-org/files-ui)'s inputs (rule P): "
        "Open file (a).") == "Open file (a)."
    assert swarm_handoff.strip_notes(
        "Unverified — assumption (“Home Estimate tab: New” not found in the linked code): Repeat steps 3-5."
    ) == "Repeat steps 3-5."
    assert swarm_handoff.strip_notes("Build check passed (top of plan). Unverified — assumption: Tap Save.") \
        == "Tap Save."
    assert swarm_handoff.strip_notes("Look at the fade: it is 48px wide.") == "Look at the fade: it is 48px wide."


def test_account_usernames_become_the_label():
    text = "Signed in as a test agent (for integ, the profile's qa-agent7@ account, not a real customer)."
    assert swarm_handoff.scrub_accounts(text, "Forms integ") == \
        "Signed in as a test agent (use the 'Forms integ' login)."


@pytest.mark.parametrize("bad,kind", [
    ("Sign in as sam.lee@example.com", "email"),
    ("use the qa-agent7@ account", "username"),
    ("password: hunter22", "password"),
    ("Authorization: Bearer abcdefghijklmnopqrstuvwxyz", "token"),
    ("token ghp_abcdefghijklmnopqrstuvwxyz0123", "token"),
    ("call (916) 555-0134 to verify", "phone"),
])
def test_pii_scan_finds_each_kind(bad, kind):
    hits = swarm_handoff.pii_scan({"cases": [{"steps": [bad]}]}, "")
    assert kind in {h["kind"] for h in hits}
    assert all(bad not in json.dumps(h) for h in hits)  # masked


def test_pilot_1_itself_passes_the_pii_scan():
    assert swarm_handoff.pii_scan(PILOT, "") == []


@pytest.mark.asyncio
async def test_pii_hit_blocks_the_handoff_and_send(db, monkeypatch, swarm):
    body = json.loads(json.dumps(BODY_879))
    body["happy_path"][0]["test_data"] = "Log in as sam.lee@example.com"
    plan = await _live_plan(db, body=body, ticket_key="SK-2435")
    for cid in ("edge_cases:0", "regression_checklist:0"):
        await _human_pass(db, plan, cid)
    _reads(monkeypatch, _ticket())
    await qa_router.route_ticket(db, "SK-2435", llm=NoModel())
    h = (await qa_router.latest_for_ticket(db, "SK-2435"))["handoff"]
    assert h["state"] == "blocked" and h["pii_hits"][0]["kind"] == "email"
    monkeypatch.setattr(settings, "swarm_slack_channel", "D123")
    with pytest.raises(HTTPException) as e:
        await swarm_handoff.send(db, "SK-2435", confirm=True, sender=FakeSlack())
    assert e.value.status_code == 409


@pytest.mark.asyncio
async def test_unknown_note_blocks_handoff_and_old_pending_drafts_cannot_be_shared(db, monkeypatch, swarm, api):
    body = json.loads(json.dumps(BODY_879))
    body["happy_path"][0]["steps"][0] = "Open file (a). [A new annotation (rule ZZ)]"
    plan = await _live_plan(db, body=body, ticket_key="SK-2435")
    _reads(monkeypatch, _ticket())
    await qa_router.route_ticket(db, "SK-2435", llm=NoModel())
    doc = await qa_router.latest_for_ticket(db, "SK-2435")
    assert doc["handoff"]["state"] == "blocked"
    assert "rule annotation in cases[0].steps[0]" in doc["handoff"]["blocked_reasons"][0]

    # Simulate a draft persisted before the annotation check existed.
    await db[qa_router.COLLECTION].update_one(
        {"_id": doc["_id"]},
        {"$set": {"handoff.state": "pending_approval", "handoff.blocked_reasons": []}},
    )
    assert (await api.get("/tickets/SK-2435/test-route")).json()["handoff"]["json"] is None
    assert (await api.get("/tickets/SK-2435/test-route/handoff.json")).json()["detail"]["error"] == \
        "internal_notes_found"
    result = await api.post("/tickets/SK-2435/test-route/handoff/mark-sent", json={"confirm": True})
    assert result.status_code == 409
    assert result.json()["detail"]["error"] == "internal_notes_found"
    monkeypatch.setattr(settings, "swarm_slack_channel", "D123")
    slack = FakeSlack()
    with pytest.raises(HTTPException) as error:
        await swarm_handoff.send(db, "SK-2435", confirm=True, sender=slack)
    assert error.value.status_code == 409
    assert error.value.detail["error"] == "internal_notes_found"
    assert slack.sent == []


@pytest.mark.asyncio
async def test_build_not_on_integ_blocks_the_handoff(db, monkeypatch, swarm):
    await _sk2435(db, monkeypatch, state_file="deploy_state_reskin_integ.json")
    await qa_router.route_ticket(db, "SK-2435", llm=NoModel())
    h = (await qa_router.latest_for_ticket(db, "SK-2435"))["handoff"]
    assert h["state"] == "blocked" and h["gate"]["status"] == "not_deployed"
    assert "featureforms-reskin-climb-c78477f" in h["blocked_reasons"][0]
    # A recheck after the fix lands on integ makes it sendable.
    _reads(monkeypatch, _ticket())
    doc = await swarm_handoff.recheck(db, "SK-2435")
    assert doc["handoff"]["state"] == "pending_approval" and doc["handoff"]["gate"]["status"] == "confirmed"


def test_no_deploy_source_asks_swarm_to_check_the_build_first():
    t = _ticket(targets=[{"repo": "example-org/files-ui", "commit": "e5817ee3b71096f28c81a8d26139ad3853dd8e41",
                          "platform": "web", "changed": [], "deploy": [],
                          "gate": {"prs": [{"number": 528, "match": "branch"}]}}])
    gate = swarm_handoff.build_gate(deploy_check.evaluate(t, "uat"), t, ["example-org/files-ui"])
    assert gate["status"] == "swarm_checks"
    assert gate["text"].startswith("Before any case: confirm integ files-ui contains e5817ee (PR #528).")


# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------

IOS = "example-org/ios-app"
API = "example-org/mobile-api"
SK3309_BODY = {
    "happy_path": [{"title": f"iOS {i}", "surface": "mobile", "steps": ["Tap Save"], "expected": "Saved"}
                   for i in range(4)],
    "edge_cases": [{"title": f"API {i}", "surface": "backend_http", "steps": ["POST /x"], "expected": "201"}
                   for i in range(4)],
    "security_negative_tests": [{"title": "No token", "surface": "backend_http", "steps": ["POST /x"],
                                 "expected": "401"}],
    "integration_tests": [], "regression_checklist": [],
}
SK3309_TARGETS = [{"repo": IOS, "commit": "a" * 40, "platform": "ios", "changed": [], "deploy": []},
                  {"repo": API, "commit": "b" * 40, "platform": "backend", "changed": [], "deploy": []}]


@pytest.mark.asyncio
async def test_ios_and_api_ticket_routes_local_by_rules(db, monkeypatch, swarm):
    await _live_plan(db, body=SK3309_BODY, ticket_key="SK-3309")
    _reads(monkeypatch, _ticket(targets=SK3309_TARGETS, prs=[]))
    routed = await qa_router.route_ticket(db, "SK-3309", llm=NoModel())
    doc = await qa_router.latest_for_ticket(db, "SK-3309")
    assert (doc["route"], doc["rule"], doc["decided_by"]) == ("local", "R1", "rules")
    assert "4 mobile" in doc["reason"] and "5 API" in doc["reason"]
    assert doc["handoff"] is None and routed.queued_run_id is not None


def _placed(n_web=0, n_local=0):
    placement = {f"w{i}": {"platform": "web", "login": "Forms integ", "repos": []} for i in range(n_web)}
    placement.update({f"m{i}": {"platform": "mobile", "login": None, "repos": []} for i in range(n_local)})
    return placement


@pytest.mark.parametrize("n_web,n_local,risky,busy,load,want", [
    (0, 0, [], None, 1.0, ("local", "R0")),
    (0, 3, [], None, 1.0, ("local", "R1")),
    (3, 0, [], {"ticket_key": "SK-9", "state_words": "sent"}, 1.0, ("local", "R2")),
    (3, 1, ["1 open security case(s)"], None, 1.0, ("both", "R3")),
    (3, 0, [], None, 50.0, ("swarm", "R4")),
    (3, 2, [], None, 40.0, ("both", "R5")),
    (3, 2, [], None, 1.0, ("both", "R6")),
    (12, 0, [], None, 1.0, ("both", "R6")),
])
def test_rules(n_web, n_local, risky, busy, load, want, swarm):
    placement = _placed(n_web, n_local)
    d = qa_router.decide(placement, open_ids=list(placement), excluded={}, risky=risky,
                           busy_with=busy, load=load)
    assert (d.route, d.rule) == want
    assert len(d.swarm) <= settings.swarm_max_cases
    assert d.defer_local == (want[1] == "R5")


@pytest.mark.asyncio
async def test_swarm_is_one_ticket_at_a_time(db, monkeypatch, swarm):
    body = {"happy_path": [{"title": "Web", "surface": "web_ui", "steps": ["Open Forms"], "expected": "Shown"}]}
    web_target = [{"repo": "example-org/files-ui", "commit": "c" * 40, "platform": "web", "changed": [],
                   "deploy": []}]
    _reads(monkeypatch, _ticket(targets=web_target, prs=[]))
    await _live_plan(db, body=body, ticket_key="SK-1")
    await _live_plan(db, body=body, ticket_key="SK-2")
    first = await qa_router.route_ticket(db, "SK-1", llm=NoModel())
    second = await qa_router.route_ticket(db, "SK-2", llm=NoModel())
    assert first.route == "swarm" and first.queued_run_id is None
    assert second.route == "local" and "busy with SK-1" in second.reason
    assert second.queued_run_id is not None


@pytest.mark.asyncio
async def test_loaded_mac_defers_the_local_half_until_the_load_drops(db, monkeypatch, swarm):
    body = {"happy_path": [{"title": "Web", "surface": "web_ui", "steps": ["Open"], "expected": "Shown"},
                           {"title": "iOS", "surface": "mobile", "steps": ["Tap"], "expected": "Saved"}]}
    targets = [{"repo": "example-org/files-ui", "commit": "c" * 40, "platform": "web", "changed": [], "deploy": []},
               {"repo": IOS, "commit": "d" * 40, "platform": "ios", "changed": [], "deploy": []}]
    _reads(monkeypatch, _ticket(targets=targets, prs=[]))
    await _live_plan(db, body=body, ticket_key="SK-5")
    monkeypatch.setattr(qa_router, "mac_load", lambda: 45.0)
    r = await qa_router.route_ticket(db, "SK-5", llm=NoModel())
    assert (r.route, r.queued_run_id) == ("both", None) and "deferred" in r.detail
    monkeypatch.setattr(qa_router, "mac_load", lambda: 3.0)
    r = await qa_router.route_ticket(db, "SK-5", llm=NoModel())
    assert r.queued_run_id is not None and not r.new


class FakeModel:
    def __init__(self, answer=None, fail=None):
        self.calls = []
        self.answer, self.fail = answer, fail

    async def _post_messages(self, payload, **kw):
        self.calls.append(payload)
        if self.fail:
            raise self.fail
        return {"model": "claude-haiku-5-5", "usage": {"input_tokens": 300, "output_tokens": 40},
                "content": [{"type": "tool_use", "name": "report_case_routes", "input": {"cases": self.answer}}]}


@pytest.mark.asyncio
async def test_model_places_only_what_rules_cannot_and_the_route_says_so(db, monkeypatch, swarm):
    monkeypatch.setattr(settings, "swarm_logins", {**FORMS, "DigiSign integ": {"repos": ["example-org/ds-ui"]}})
    body = {"happy_path": [{"title": "Old plan case without a surface", "steps": ["Open the envelope"],
                            "expected": "Shown"}]}
    _reads(monkeypatch, _ticket(targets=[], prs=[]))
    await _live_plan(db, body=body, ticket_key="SK-7")
    model = FakeModel(answer=[{"id": "happy_path:0", "platform": "web", "login": "DigiSign integ"}])
    r = await qa_router.route_ticket(db, "SK-7", llm=model)
    doc = await qa_router.latest_for_ticket(db, "SK-7")
    assert len(model.calls) == 1 and model.calls[0]["model"] == settings.test_route_model
    assert doc["decided_by"] == "rules+haiku" and doc["model"]["asked"] == ["happy_path:0"]
    assert (r.route, doc["logins"]) == ("swarm", ["DigiSign integ"])


@pytest.mark.asyncio
async def test_a_failed_model_call_keeps_the_case_local_and_says_why(db, monkeypatch, swarm):
    body = {"happy_path": [{"title": "No surface", "steps": ["Open"], "expected": "Shown"}]}
    _reads(monkeypatch, _ticket(targets=[], prs=[]))
    await _live_plan(db, body=body, ticket_key="SK-8")
    r = await qa_router.route_ticket(db, "SK-8", llm=FakeModel(fail=TimeoutError("slow")))
    doc = await qa_router.latest_for_ticket(db, "SK-8")
    assert r.route == "local" and doc["decided_by"] == "rules (model call failed)"
    assert "TimeoutError" in doc["model"]["error"]
    assert doc["placement"]["happy_path:0"]["why"] == "the rules could not place it and the model call failed"


# ---------------------------------------------------------------------------
# The watcher
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_without_swarm_logins_the_watcher_queues_as_before_and_routes_once(db):
    await _live_plan(db, ticket_key="SK-1")
    result = queue_watcher.AutoPostSweepResult()
    await queue_watcher._queue_uat_run("SK-1", "In Testing", result)
    assert result.uat_queued == ["SK-1"]
    assert result.routes["SK-1"].startswith("local (R1: no Swarm logins are configured")
    again = queue_watcher.AutoPostSweepResult()
    await queue_watcher._queue_uat_run("SK-1", "In Testing", again)
    assert again.uat_queued == [] and again.routes == {} and again.uat_errors == {}


@pytest.mark.asyncio
async def test_a_plan_that_already_had_a_run_is_not_routed(db):
    await _live_plan(db, ticket_key="SK-1")
    await uat_runs.queue_run(db, ticket_key="SK-1")
    routed = await qa_router.route_ticket(db, "SK-1")
    assert routed.route is None and await qa_router.latest_for_ticket(db, "SK-1") is None


@pytest.mark.asyncio
async def test_swarm_route_queues_no_local_run(db, monkeypatch, swarm):
    body = {"happy_path": [{"title": "Web", "surface": "web_ui", "steps": ["Open"], "expected": "Shown"}]}
    _reads(monkeypatch, _ticket(targets=[{"repo": "example-org/files-ui", "commit": "c" * 40,
                                          "platform": "web", "changed": [], "deploy": []}], prs=[]))
    await _live_plan(db, body=body, ticket_key="SK-3")
    result = queue_watcher.AutoPostSweepResult()
    await queue_watcher._queue_uat_run("SK-3", "In Testing", result)
    assert result.uat_queued == [] and result.uat_errors == {}
    assert result.routes["SK-3"].startswith("swarm (R4") and "pending_approval" in result.routes["SK-3"]
    assert await db["uat_runs"].count_documents({}) == 0


# ---------------------------------------------------------------------------
# Sending (fake Slack only)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_needs_confirmation_and_posts_once(db, monkeypatch, swarm):
    await _sk2435(db, monkeypatch)
    await qa_router.route_ticket(db, "SK-2435", llm=NoModel())
    slack = FakeSlack()
    monkeypatch.setattr(settings, "swarm_slack_channel", "D123")
    with pytest.raises(HTTPException) as e:
        await swarm_handoff.send(db, "SK-2435", confirm=False, sender=slack)
    assert e.value.status_code == 422 and slack.sent == []
    doc = await swarm_handoff.send(db, "SK-2435", confirm=True, sender=slack)
    assert doc["handoff"]["state"] == "sent" and len(slack.sent) == 1
    assert slack.sent[0]["channel"] == "D123" and slack.sent[0]["file_name"] == "SK-2435-swarm.json"
    assert slack.sent[0]["json"]["cases"][0]["id"] == "happy_path:0"
    assert slack.sent[0]["text"].startswith("*Swarm handoff: SK-2435*")
    with pytest.raises(HTTPException):
        await swarm_handoff.send(db, "SK-2435", confirm=True, sender=slack)
    assert len(slack.sent) == 1
    # Results back: Swarm's slot is free again.
    assert await qa_router.swarm_busy(db) is not None
    await swarm_handoff.results_received(db, "SK-2435")
    assert await qa_router.swarm_busy(db) is None


@pytest.mark.asyncio
async def test_a_failed_send_leaves_the_handoff_sendable(db, monkeypatch, swarm):
    await _sk2435(db, monkeypatch)
    await qa_router.route_ticket(db, "SK-2435", llm=NoModel())
    monkeypatch.setattr(settings, "swarm_slack_channel", "D123")
    with pytest.raises(HTTPException) as e:
        await swarm_handoff.send(db, "SK-2435", confirm=True, sender=FakeSlack(fail=RuntimeError("missing_scope")))
    assert e.value.status_code == 502
    h = (await qa_router.latest_for_ticket(db, "SK-2435"))["handoff"]
    assert h["state"] == "pending_approval" and "missing_scope" in h["last_send_error"]


@pytest.mark.asyncio
async def test_api_shows_the_route_and_send_without_a_channel_is_refused(db, monkeypatch, swarm, api):
    await _sk2435(db, monkeypatch)
    await qa_router.route_ticket(db, "SK-2435", llm=NoModel())
    r = await api.get("/tickets/SK-2435/test-route")
    view = r.json()
    assert view["route"] == "both" and view["route_label"] == "Swarm + local runner"
    assert view["handoff"]["state"] == "pending_approval" and not view["handoff"]["can_send_by_slack"]
    r = await api.post("/tickets/SK-2435/test-route/handoff/send", json={"confirm": True})
    assert r.status_code == 409 and r.json()["detail"]["error"] == "no_channel"
    r = await api.get("/tickets/SK-2435/test-route/handoff.json")
    assert r.json()["cases"][0]["id"] == "happy_path:0"
    r = await api.post("/tickets/SK-2435/test-route/handoff/mark-sent", json={"confirm": True, "note": "pasted"})
    assert r.json()["handoff"]["state"] == "sent" and r.json()["handoff"]["sent"]["by_hand"] is True


@pytest.mark.asyncio
async def test_run_locally_withdraws_an_unsent_handoff_and_queues_the_run(db, monkeypatch, swarm):
    body = {"happy_path": [{"title": "Web", "surface": "web_ui", "steps": ["Open"], "expected": "Shown"}]}
    _reads(monkeypatch, _ticket(targets=[{"repo": "example-org/files-ui", "commit": "c" * 40,
                                          "platform": "web", "changed": [], "deploy": []}], prs=[]))
    await _live_plan(db, body=body, ticket_key="SK-3")
    await qa_router.route_ticket(db, "SK-3", llm=NoModel())
    doc = await swarm_handoff.run_locally(db, "SK-3")
    assert doc["handoff"]["state"] == "withdrawn" and doc["local"]["run_id"] is not None
    assert await qa_router.swarm_busy(db) is None
