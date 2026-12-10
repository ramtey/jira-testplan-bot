"""Only the opt-in sign-off forms can add the hand-testing label."""

import json
from datetime import datetime
from unittest.mock import AsyncMock

import httpx
import pytest

from src.app import jira_client, workflow_routes
from src.app.config import settings
from src.app.services import auto_post, qa_router, queue_watcher, swarm_handoff, uat_review
from tests.test_auto_post import _Harness as AutoPostHarness
from tests.test_qa_router import FakeSlack, NoModel, _sk2435, swarm  # noqa: F401
from tests.test_queue_watcher import _Harness as WatcherHarness
from tests.test_uat_review import _finished_run, _transition, TrackerJira
from tests.test_uat_runs import api, db  # noqa: F401
from tests.test_workflow_action_endpoint import _jira_stub

BROWSER = {"Origin": "http://localhost:5173", "Sec-Fetch-Mode": "cors"}


@pytest.fixture(autouse=True)
def local_operator(monkeypatch):
    # A configured operator is only a form prefill; it must never leak into a note.
    monkeypatch.setattr(settings, "human_tested_by", "Configured Operator")
    monkeypatch.setattr(settings, "frontend_origins", [BROWSER["Origin"]])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("opt_in", "headers", "status"),
    [(None, BROWSER, 200), (False, BROWSER, 200), (True, {}, 403),
     (True, {**BROWSER, "Origin": "https://untrusted.example"}, 403),
     ("true", BROWSER, 400), (True, BROWSER, 200)],
)
async def test_pass_form_requires_an_explicit_browser_opt_in(
    api, monkeypatch, enable_sk_workflow, opt_in, headers, status,
):
    add_label = AsyncMock()
    jira = _jira_stub(add_human_tested_label=add_label)
    monkeypatch.setattr(workflow_routes, "JiraClient", lambda: jira)
    monkeypatch.setattr(workflow_routes, "_enforce_pass_to_uat_walkthrough_gate", AsyncMock())
    body = {"summary": "Checked save"}
    if opt_in is not None:
        body["human_tested"] = opt_in
        body["human_tested_by"] = "Dana Tester"
        body["human_tested_by_account_id"] = "acct-dana"
    response = await api.post("/issue/SK-42/workflow/pass-to-uat", headers=headers,
                              data={"payload": json.dumps(body)})
    assert response.status_code == status, response.text
    if opt_in is True and status == 200:
        assert response.json()["human_tested_label_added"] is True
        key, attestation = add_label.await_args.args
        assert key == "SK-42"
        assert datetime.fromisoformat(attestation["at"]).utcoffset().total_seconds() == 0
        assert attestation["by"] == "Dana Tester"
        assert attestation["by_account_id"] == "acct-dana"
        assert attestation["source"] == "pass-to-uat"
        assert attestation["origin"] == BROWSER["Origin"]
        assert jira.post_qa_pass_comment.await_args.args[2] == "Checked save\n\nHand-tested by Dana Tester"
    else:
        add_label.assert_not_awaited()
        if status == 200:
            assert jira.post_qa_pass_comment.await_args.args[2] == "Checked save"
        else:
            jira.transition_issue.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("sent", "named", "line"),
    [({}, None, "Hand-tested"),
     ({"human_tested_by": None}, None, "Hand-tested"),
     ({"human_tested_by": "   "}, None, "Hand-tested"),
     ({"human_tested_by": "  Sam   Lee\n\nQA Passed "}, "Sam Lee QA Passed", "Hand-tested by Sam Lee QA Passed")],
)
async def test_pass_form_names_whoever_checked_the_box(
    api, monkeypatch, enable_sk_workflow, sent, named, line,
):
    """No name reads neutral; the configured operator is never filled in server-side."""
    add_label = AsyncMock()
    jira = _jira_stub(add_human_tested_label=add_label)
    monkeypatch.setattr(workflow_routes, "JiraClient", lambda: jira)
    monkeypatch.setattr(workflow_routes, "_enforce_pass_to_uat_walkthrough_gate", AsyncMock())
    response = await api.post("/issue/SK-42/workflow/pass-to-uat", headers=BROWSER, data={
        "payload": json.dumps({"summary": "Checked save", "human_tested": True, **sent})})
    assert response.status_code == 200, response.text
    assert add_label.await_args.args[1]["by"] == named
    note = jira.post_qa_pass_comment.await_args.args[2]
    assert note == f"Checked save\n\n{line}"
    assert "Configured Operator" not in note


@pytest.mark.asyncio
async def test_pass_form_refuses_an_overlong_name(api, monkeypatch, enable_sk_workflow):
    jira = _jira_stub(add_human_tested_label=AsyncMock())
    monkeypatch.setattr(workflow_routes, "JiraClient", lambda: jira)
    monkeypatch.setattr(workflow_routes, "_enforce_pass_to_uat_walkthrough_gate", AsyncMock())
    response = await api.post("/issue/SK-42/workflow/pass-to-uat", headers=BROWSER, data={
        "payload": json.dumps({"human_tested": True, "human_tested_by": "x" * 101})})
    assert response.status_code == 400
    jira.transition_issue.assert_not_awaited()


@pytest.mark.asyncio
async def test_review_without_a_name_is_neutral(api, db, monkeypatch):
    run = await _finished_run(db, monkeypatch)
    jira = TrackerJira()
    jira.add_human_tested_label = AsyncMock()
    monkeypatch.setattr(uat_review, "JiraClient", lambda: jira)
    monkeypatch.setattr(workflow_routes, "transition_and_assign", _transition([]))
    done = await api.post(f"/uat-runs/{run.id}/approve", headers=BROWSER,
                          json={"human_tested": True})
    assert done.json()["tracker"]["human_tested_label_added"] is True
    assert done.json()["review"]["human_tested"]["by"] is None
    assert done.json()["review"]["human_tested"]["origin"] == BROWSER["Origin"]
    lines = jira.comments[0][1].splitlines()
    assert lines.count("Hand-tested") == 1
    assert not any(line.startswith("Hand-tested by") for line in lines)


@pytest.mark.asyncio
async def test_review_deploy_override_and_label_retry(api, db, monkeypatch):
    run = await _finished_run(db, monkeypatch)
    jira, moves = TrackerJira(), []
    jira.add_human_tested_label = AsyncMock(side_effect=[ConnectionError("dropped"), None])
    monkeypatch.setattr(uat_review, "JiraClient", lambda: jira)
    monkeypatch.setattr(workflow_routes, "transition_and_assign", _transition(moves))
    checked = {"status": "warning", "needs_confirmation": True, "lines": ["fix missing"]}
    monkeypatch.setattr(uat_review, "_deploy_check", AsyncMock(return_value=checked))
    monkeypatch.setattr(uat_review.deploy_check, "record_override", AsyncMock(return_value={
        "actor": {"name": "Dana Tester"}, "at": "2026-12-10T15:00:00+00:00",
    }))
    url = f"/uat-runs/{run.id}"
    body = {"next_step": "pass-to-uat", "human_tested": True, "human_tested_by": "Dana Tester"}
    assert (await api.post(f"{url}/approve", json=body)).status_code == 403
    warning = await api.post(f"{url}/approve", json=body, headers=BROWSER)
    assert warning.status_code == 409
    assert warning.json()["detail"]["error"] == "deploy_unconfirmed"
    jira.add_human_tested_label.assert_not_awaited()
    assert not jira.comments and not moves

    first = await api.post(f"{url}/approve", headers=BROWSER, json={**body, "proceed_anyway": True})
    assert first.json()["tracker"]["outcome"] == "human_tested_label_failed"
    assert first.json()["review"]["human_tested"]["by"] == "Dana Tester"
    assert (await api.post(f"{url}/repost")).status_code == 409
    assert (await api.post(f"{url}/approve", json={})).status_code == 409
    assert jira.add_human_tested_label.await_count == 1

    retry = await api.post(f"{url}/approve", headers=BROWSER, json={"human_tested": True})
    assert retry.json()["tracker"]["human_tested_label_added"] is True
    assert retry.json()["tracker"]["outcome"] == "posted"
    assert moves == [("SK-1", "pass-to-uat")]
    assert all(text.splitlines().count("Hand-tested by Dana Tester") == 1 for _, text in jira.comments)
    assert all("Deploy check" in text for _, text in jira.comments)
    assert jira.add_human_tested_label.await_count == 2

    repost = await api.post(f"{url}/repost")
    assert repost.json()["tracker"]["outcome"] == "posted"
    assert jira.add_human_tested_label.await_count == 2
    assert jira.comments[-1][1].splitlines().count("Hand-tested by Dana Tester") == 1


@pytest.mark.asyncio
async def test_automated_paths_never_add_a_label(api, db, monkeypatch, swarm):
    add_label = AsyncMock()
    monkeypatch.setattr(jira_client.JiraClient, "add_human_tested_label", add_label)
    with WatcherHarness() as watcher:
        sweep = await queue_watcher.sweep_once(projects=["SK"])
    assert watcher.generated == ["SK-1"]
    assert sweep.outcomes[0].action == "generated"

    with AutoPostHarness() as poster:
        poster.jira.add_human_tested_label = add_label
        result = await auto_post.auto_post_own_plan(poster.jira, "SK-1")
    assert result.action == auto_post.POSTED

    await _sk2435(db, monkeypatch)
    routed = await qa_router.route_ticket(db, "SK-2435", llm=NoModel())
    assert routed.route == "both"
    slack = FakeSlack()
    monkeypatch.setattr(settings, "swarm_slack_channel", "D123")
    await swarm_handoff.send(db, "SK-2435", confirm=True, sender=slack)
    await swarm_handoff.results_received(db, "SK-2435")
    assert len(slack.sent) == 1

    run = await _finished_run(db, monkeypatch)
    assert run.status == "awaiting_review"
    jira = TrackerJira()
    jira.add_human_tested_label = add_label
    monkeypatch.setattr(uat_review, "JiraClient", lambda: jira)
    # Approving agent results without the explicit checkbox is also unlabelled.
    approval = await api.post(f"/uat-runs/{run.id}/approve", headers=BROWSER, json={})
    assert approval.json()["tracker"]["outcome"] == "posted"
    assert "Hand-tested by" not in jira.comments[0][1]
    add_label.assert_not_awaited()


@pytest.mark.asyncio
async def test_label_write_preserves_existing_labels(monkeypatch):
    labels = ["existing", "triage"]
    attestation = {"by": "Dana Tester", "at": "2026-12-10T15:00:00+00:00", "source": "pass-to-uat"}

    def jira(request):
        assert request.method == "PUT"
        assert request.url.path == "/rest/api/3/issue/SK-42"
        payload = json.loads(request.content)
        assert payload == {
            "update": {"labels": [{"add": "configured-hand-test"}]},
            "properties": [{"key": "jira-testplan-bot.human-tested", "value": attestation}],
        }
        labels.extend(operation["add"] for operation in payload["update"]["labels"])
        return httpx.Response(204)

    monkeypatch.setattr(settings, "human_tested_label", "configured-hand-test")
    monkeypatch.setattr(settings, "jira_url", "https://jira.example")
    monkeypatch.setattr(jira_client, "retrying_client",
                        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(jira), **kw))
    await jira_client.JiraClient().add_human_tested_label("SK-42", attestation)
    assert labels == ["existing", "triage", "configured-hand-test"]


def test_script_attestation_is_named_or_neutral():
    """pass-ticket builds its record and note line with these two helpers."""
    from src.app.human_signoff import append_attestation, record_attestation

    named = record_attestation("pass-ticket", by=" Dana  Tester ")
    assert named["by"] == "Dana Tester" and named["source"] == "pass-ticket"
    assert append_attestation("QA Passed", named) == "QA Passed\n\nHand-tested by Dana Tester"
    unnamed = record_attestation("pass-ticket")
    assert unnamed["by"] is None
    assert append_attestation("QA Passed", unnamed) == "QA Passed\n\nHand-tested"
    assert append_attestation(None, unnamed) == "Hand-tested"
    assert append_attestation("QA Passed\n\nHand-tested", unnamed) == "QA Passed\n\nHand-tested"
