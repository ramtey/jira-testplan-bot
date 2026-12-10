"""Test results to the team channel (goal N3).

What these tests hold:

* the message is built only after a sign-off's Jira post succeeded: a failed
  comment, a reject or a held run gets none;
* RESULTS_SLACK_MODE: off builds nothing, draft (the default, and what a
  typo means) stores it and never calls Slack, post posts it once;
* one message per ticket per sign-off: a retried, resumed or re-posted
  sign-off finds its entry; a later sign-off is an update line threaded under
  the first message;
* a failed post keeps the draft, says why, and is not retried by itself;
* it never DMs: a channel id that is not a channel is refused before Slack;
* the text: key and title linked, outcome, counts, testers, links, and the
  "Proceed anyway" line.

Every Slack call goes through a fake poster; conftest makes the real one raise.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

from src.app import workflow_routes
from src.app.config import Settings, settings
from src.app.db.models.case_result import CaseResult
from src.app.services import results_slack, uat_review
from tests.test_deploy_check import RESKIN, RESKIN_LINE, _builds, _reads, _state
from tests.test_uat_review import TrackerJira, _finished_run, _transition
from tests.test_uat_runs import api, db  # noqa: F401
from tests.test_workflow_action_endpoint import _jira_stub

CHANNEL = "C0TEST1234"


class FakePoster:
    def __init__(self, fail: str | None = None):
        self.fail = fail
        self.calls: list[tuple[str, str, str | None]] = []

    async def post(self, channel, text, thread_ts=None):
        self.calls.append((channel, text, thread_ts))
        if self.fail:
            raise RuntimeError(f"Slack refused the message: {self.fail}")
        return {"ts": f"1700000000.00000{len(self.calls)}", "channel": channel}


@pytest.fixture
def jira_url(monkeypatch):
    monkeypatch.setattr(settings, "jira_url", "https://example.atlassian.net")


def _mode(monkeypatch, mode, channel=CHANNEL):
    monkeypatch.setattr(settings, "results_slack_mode", mode)
    monkeypatch.setattr(settings, "results_slack_channel", channel)


def _facts(**over):
    f = {"ticket_key": "SK-7", "title": "Tabs <scroll> & wrap", "source": "uat_review",
         "signoff_id": "uat_run:1", "outcome": "passed_uat",
         "counts": {"passed": 7, "failed": 0, "not_run": 1, "skipped": 2},
         "testers": ["Swarm", "local runner"],
         "comment_url": "https://example.atlassian.net/browse/SK-7?focusedCommentId=9",
         "video": {"url": "https://drive.example/v"}, "bugs": ["SK-8"], "deploy_note": None}
    f.update(over)
    return f


# ---------------------------------------------------------------------------
# The text
# ---------------------------------------------------------------------------


def test_the_full_block_links_the_key_and_says_everything_once(jira_url):
    text = results_slack.render(_facts(deploy_note="Deploy check: SK-7 fix not on integ. Ram chose to proceed anyway."))
    lines = text.splitlines()
    assert lines[0] == (":white_check_mark: *<https://example.atlassian.net/browse/SK-7|SK-7>* "
                        "Tabs &lt;scroll&gt; &amp; wrap: *passed to UAT*")
    assert lines[1] == "7 passed · 0 failed · 1 not run · 2 already passed"
    assert lines[2] == "Tested by: Swarm, local runner"
    assert lines[3] == ("<https://example.atlassian.net/browse/SK-7?focusedCommentId=9|Jira results> · "
                        "<https://drive.example/v|Walkthrough video> · "
                        "Bugs: <https://example.atlassian.net/browse/SK-8|SK-8>")
    assert lines[4].startswith(":warning: Deploy check: <https://example.atlassian.net/browse/SK-7|SK-7> fix")
    assert len(lines) == 5


def test_an_update_is_one_line(jira_url):
    text = results_slack.render(_facts(outcome="failed_in_progress", counts={"passed": 6, "failed": 1}),
                                update=True)
    assert "\n" not in text
    assert text.startswith(":arrows_counterclockwise: Update: *<https://example.atlassian.net/browse/SK-7|SK-7>* "
                           ":x: *failed back to In Progress* · 6 passed · 1 failed · 0 not run")
    assert "Jira results" in text


def test_no_already_passed_when_none_and_needs_info_wording(jira_url):
    text = results_slack.render(_facts(outcome="needs_info", counts={"passed": 1, "failed": 0, "not_run": 3},
                                       video={"attached": True}, bugs=[], testers=[]))
    assert "already passed" not in text and "Tested by" not in text
    assert "*needs info, stays in testing*" in text
    assert "|Walkthrough video (on the ticket)>" in text


def test_testers_come_from_verdicts_and_the_hand_tested_flag():
    def r(kind, source, status="passed", name=None):
        return CaseResult(progress_key="k", case_id="c", status=status, source=source,
                          actor={"kind": kind, "name": name})
    results = [r("agent", "runner", "not_run", "qa-runner"), r("agent", "swarm-pilot", name="swarm"),
               r("agent", "runner", "failed"), r("human", "ui"), r("agent", "router", "not_run")]
    assert results_slack.testers_for(results, None) == ["Swarm", "local runner", "by hand"]
    assert results_slack.testers_for(results, {"by": "Ram"}) == ["Swarm", "local runner", "hand-tested by Ram"]
    # A runner that only reported Not Run tested nothing.
    assert results_slack.testers_for(results[:1], None) == []


def test_who_passed_a_skipped_case_still_tested_it():
    skipped = [results_slack._SkipResult({"by": "Swarm (approved)", "actor_kind": "agent"}),
               results_slack._SkipResult({"by": "the runner (run 9, approved)", "actor_kind": "agent"}),
               results_slack._SkipResult({"by": "Sam", "actor_kind": "human"})]
    assert results_slack.testers_for(skipped, None) == ["Swarm", "local runner", "by hand"]


def test_a_typo_in_the_mode_never_turns_posting_on():
    assert Settings(results_slack_mode="Post ").results_slack_mode == "post"
    assert Settings(results_slack_mode="psot").results_slack_mode == "draft"
    assert Settings(results_slack_mode="OFF").results_slack_mode == "off"
    assert Settings.model_fields["results_slack_mode"].default == "draft"


def test_only_channel_ids_are_postable():
    assert results_slack.channel_ok("C0CR4C1J9FU") and results_slack.channel_ok("G01ABCDEF")
    for bad in ("D01ABCDEF", "U01ABCDEF", "W01ABCDEF", "", None, "#skunks-testing"):
        assert not results_slack.channel_ok(bad)


# ---------------------------------------------------------------------------
# UAT review Approve & post
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_draft_mode_stores_one_message_after_the_post_and_never_calls_slack(db, monkeypatch, jira_url):
    _mode(monkeypatch, "draft")
    poster = FakePoster()
    monkeypatch.setattr(results_slack, "SlackChatPoster", lambda: poster)
    run = await _finished_run(db, monkeypatch)
    run = await uat_review.approve(db, run, next_step="pass-to-uat", notes=None, jira=TrackerJira(),
                                   transition=_transition([]))
    assert run.tracker["outcome"] == "posted"

    rows = await db[results_slack.COLLECTION].find({}).to_list(None)
    assert [r["_id"] for r in rows] == [f"SK-1:uat_run:{run.id}"]
    assert rows[0]["state"] == "draft"
    f = rows[0]["facts"]
    assert f["outcome"] == "passed_uat" and f["counts"]["passed"] == 1
    assert f["testers"] == ["local runner"]
    assert f["comment_url"] == "https://example.atlassian.net/browse/SK-1?focusedCommentId=c-9"
    assert poster.calls == []

    # Re-posting the same run is the same sign-off: still one message.
    await uat_review.repost(db, run, jira=TrackerJira(), transition=_transition([]))
    assert await db[results_slack.COLLECTION].count_documents({}) == 1

    view = await results_slack.view(db, "sk-1")
    assert view["mode"] == "draft" and view["current"]["state"] == "draft"
    assert view["current"]["text"].startswith(":white_check_mark: *<https://example.atlassian.net/browse/SK-1|SK-1>*")


@pytest.mark.asyncio
async def test_a_failed_jira_post_builds_no_message(db, monkeypatch):
    _mode(monkeypatch, "post")
    poster = FakePoster()
    monkeypatch.setattr(results_slack, "SlackChatPoster", lambda: poster)
    run = await _finished_run(db, monkeypatch)
    run = await uat_review.approve(db, run, next_step=None, notes=None, jira=TrackerJira(fail={"comment"}),
                                   transition=_transition([]))
    assert run.tracker["outcome"] == "comment_failed"
    assert await db[results_slack.COLLECTION].count_documents({}) == 0
    assert poster.calls == []
    # Resuming posts the comment, and only then is the message built: once.
    run = await uat_review.approve(db, run, next_step=None, notes=None, jira=TrackerJira(),
                                   transition=_transition([]))
    assert run.tracker["outcome"] == "posted"
    assert len(poster.calls) == 1
    assert "*needs info, stays in testing*" in poster.calls[0][1]


@pytest.mark.asyncio
async def test_reject_and_off_mode_build_nothing(db, monkeypatch):
    _mode(monkeypatch, "off")
    run = await _finished_run(db, monkeypatch)
    await uat_review.approve(db, run, next_step=None, notes=None, jira=TrackerJira(), transition=_transition([]))
    assert await db[results_slack.COLLECTION].count_documents({}) == 0
    assert (await results_slack.view(db, "SK-1"))["current"] is None

    _mode(monkeypatch, "draft")
    other = await _finished_run(db, monkeypatch)
    await uat_review.reject(db, other, notes="wrong account")
    assert await db[results_slack.COLLECTION].count_documents({}) == 0


# ---------------------------------------------------------------------------
# Post mode
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_post_mode_posts_once_then_threads_an_update(db, monkeypatch, jira_url):
    _mode(monkeypatch, "post")
    poster = FakePoster()
    first = await results_slack.record(db, _facts(), poster=poster)
    assert first["state"] == "posted" and first["posted"]["ts"] == "1700000000.000001"
    channel, text, thread = poster.calls[0]
    assert channel == CHANNEL and thread is None and "\n" in text

    # The same sign-off again (a retry) posts nothing.
    again = await results_slack.record(db, _facts(), poster=poster)
    assert again["_id"] == first["_id"] and len(poster.calls) == 1

    # A new sign-off of the same ticket is one update line in the thread.
    second = await results_slack.record(
        db, _facts(signoff_id="workflow:fail-to-in-progress:c-2", outcome="failed_in_progress"), poster=poster)
    assert second["state"] == "posted" and second["posted"]["update"] is True
    _channel, text2, thread2 = poster.calls[1]
    assert thread2 == "1700000000.000001" and text2.startswith(":arrows_counterclockwise: Update:")
    assert len(poster.calls) == 2


@pytest.mark.asyncio
async def test_a_refused_post_keeps_the_draft_says_why_and_does_not_retry(db, monkeypatch, jira_url):
    _mode(monkeypatch, "post")
    poster = FakePoster(fail="missing_scope")
    entry = await results_slack.record(db, _facts(), poster=poster)
    assert entry["state"] == "post_failed" and "missing_scope" in entry["error"]
    assert len(poster.calls) == 1
    # Recording the same sign-off again does not try again.
    await results_slack.record(db, _facts(), poster=poster)
    assert len(poster.calls) == 1
    view = await results_slack.view(db, "SK-7")
    assert view["current"]["state"] == "post_failed" and view["current"]["text"]

    # A person's retry is one more attempt; marking it posted by hand ends it.
    entry = await results_slack.post_entry(db, entry["_id"], poster=poster)
    assert entry["state"] == "post_failed" and len(poster.calls) == 2
    done = await results_slack.mark_posted(db, entry["_id"], confirm=True)
    assert done["state"] == "posted_by_hand" and done["error"] is None


@pytest.mark.asyncio
async def test_a_dm_id_is_never_posted_to(db, monkeypatch):
    _mode(monkeypatch, "post", channel="D0DMDMDMDM")
    poster = FakePoster()
    entry = await results_slack.record(db, _facts(), poster=poster)
    assert poster.calls == []
    assert entry["state"] == "post_failed" and "DMs are never posted" in entry["error"]
    _mode(monkeypatch, "post", channel="")
    entry = await results_slack.record(db, _facts(signoff_id="uat_run:2"), poster=poster)
    assert poster.calls == [] and "not set" in entry["error"]


@pytest.mark.asyncio
async def test_a_ticket_being_posted_is_not_posted_twice_at_once(db, monkeypatch):
    from src.app.repositories import ticket_lease_repository

    _mode(monkeypatch, "post")
    poster = FakePoster()
    assert await ticket_lease_repository.claim(db[results_slack.CLAIMS], ticket_key="SK-7",
                                               owner="other", lease_seconds=60)
    entry = await results_slack.record(db, _facts(), poster=poster)
    assert entry["state"] == "draft" and poster.calls == []


@pytest.mark.asyncio
async def test_draft_mode_refuses_a_post_and_a_new_signoff_replaces_an_unposted_draft(db, monkeypatch):
    _mode(monkeypatch, "draft")
    first = await results_slack.record(db, _facts())
    with pytest.raises(Exception) as e:
        await results_slack.post_entry(db, first["_id"], poster=FakePoster())
    assert getattr(e.value, "status_code", None) == 409
    second = await results_slack.record(db, _facts(signoff_id="uat_run:2"))
    states = {r["_id"]: r["state"] async for r in db[results_slack.COLLECTION].find({})}
    assert states == {first["_id"]: "superseded", second["_id"]: "draft"}
    view = await results_slack.view(db, "SK-7")
    assert view["current"]["id"] == second["_id"] and view["current"]["update"] is False
    assert [h["state"] for h in view["history"]] == ["superseded"]


@pytest.mark.asyncio
async def test_marked_by_hand_with_a_link_threads_the_next_update(db, monkeypatch):
    _mode(monkeypatch, "draft")
    first = await results_slack.record(db, _facts())
    with pytest.raises(Exception) as e:
        await results_slack.mark_posted(db, first["_id"], confirm=False)
    assert e.value.status_code == 422
    link = "https://acme.slack.com/archives/C0TEST1234/p1700000123000100"
    done = await results_slack.mark_posted(db, first["_id"], confirm=True, permalink=link)
    assert done["posted"]["ts"] == "1700000123.000100" and done["posted"]["by_hand"] is True

    _mode(monkeypatch, "post")
    poster = FakePoster()
    second = await results_slack.record(db, _facts(signoff_id="uat_run:2"), poster=poster)
    assert poster.calls[0][2] == "1700000123.000100" and second["posted"]["update"] is True


# ---------------------------------------------------------------------------
# Pass to UAT / Fail back buttons, and the routes
# ---------------------------------------------------------------------------

@pytest.fixture
def _workflow(monkeypatch):
    monkeypatch.setattr(settings, "workflow_project_prefixes", ["SK"])
    monkeypatch.setattr(workflow_routes.auto_post, "auto_post_own_plan", AsyncMock())


@pytest.mark.asyncio
async def test_fail_back_stores_a_message_with_its_comment_and_video(monkeypatch, _workflow, db, api, jira_url):
    _mode(monkeypatch, "draft")
    jira = _jira_stub()
    with patch("src.app.workflow_routes.JiraClient", return_value=jira):
        async with api as c:
            r = await c.post("/issue/SK-42/workflow/fail-to-in-progress", data={"payload": json.dumps(
                {"reason": "toast missing", "loom_urls": ["https://www.loom.com/share/abc"]})})
    assert r.status_code == 200, r.text
    row, = await db[results_slack.COLLECTION].find({}).to_list(None)
    assert row["_id"] == "SK-42:workflow:fail-to-in-progress:c-2"
    f = row["facts"]
    assert f["outcome"] == "failed_in_progress" and f["source"] == "workflow"
    assert f["comment_url"].endswith("/browse/SK-42?focusedCommentId=c-2")
    assert f["video"] == {"url": "https://www.loom.com/share/abc"}


@pytest.mark.asyncio
async def test_no_comment_in_jira_means_no_message(monkeypatch, _workflow, db, api):
    _mode(monkeypatch, "draft")
    jira = _jira_stub()
    jira.post_qa_fail_comment = AsyncMock(side_effect=RuntimeError("ADF 400"))
    with patch("src.app.workflow_routes.JiraClient", return_value=jira):
        async with api as c:
            r = await c.post("/issue/SK-42/workflow/fail-to-todo",
                             data={"payload": json.dumps({"reason": "broken"})})
    assert r.status_code == 200 and r.json()["comment_posted"] is False
    assert await db[results_slack.COLLECTION].count_documents({}) == 0


@pytest.mark.asyncio
async def test_pass_to_uat_proceed_anyway_carries_the_deploy_line(monkeypatch, _workflow, db, api):
    _mode(monkeypatch, "draft")
    monkeypatch.setattr(settings, "uat_test_env", "integ,integ-west")
    _reads(monkeypatch, _builds(_state(RESKIN)))
    jira = _jira_stub()
    payload = {"override_missing_walkthrough": True, "override_reason": "backend only",
               "environments": ["Integ"], "summary": "Tabs scroll on one line",
               "override_deploy_check": True, "override_deploy_reason": "verified on a local build"}
    with patch("src.app.workflow_routes.JiraClient", return_value=jira):
        async with api as c:
            r = await c.post("/issue/SK-2435/workflow/pass-to-uat", data={"payload": json.dumps(payload)})
    assert r.status_code == 200, r.text
    row, = await db[results_slack.COLLECTION].find({}).to_list(None)
    note = row["facts"]["deploy_note"]
    assert RESKIN_LINE in note and "chose to proceed anyway" in note
    assert note.endswith("Reason: verified on a local build")
    assert row["facts"]["outcome"] == "passed_uat"


@pytest.mark.asyncio
async def test_routes_show_the_card_and_need_confirmation(db, api, monkeypatch):
    _mode(monkeypatch, "draft")
    monkeypatch.setattr(settings, "results_slack_channel_name", "qa-results")
    entry = await results_slack.record(db, _facts())
    async with api as c:
        r = await c.get("/tickets/SK-7/results-slack")
        assert r.status_code == 200
        body = r.json()
        assert body["mode"] == "draft" and body["channel_label"] == "#qa-results"
        assert body["current"]["id"] == entry["_id"] and body["current"]["text"]
        r = await c.post(f"/tickets/SK-7/results-slack/{entry['_id']}/post", json={"confirm": True})
        assert r.status_code == 409
        r = await c.post(f"/tickets/SK-7/results-slack/{entry['_id']}/mark-posted", json={})
        assert r.status_code == 422
        r = await c.post(f"/tickets/SK-9/results-slack/{entry['_id']}/mark-posted", json={"confirm": True})
        assert r.status_code == 404
        r = await c.post(f"/tickets/SK-7/results-slack/{entry['_id']}/mark-posted", json={"confirm": True})
        assert r.status_code == 200 and r.json()["current"]["state"] == "posted_by_hand"


@pytest.mark.asyncio
async def test_pass_ticket_counts_the_checklist_and_names_the_hand_tester(db, monkeypatch, jira_url):
    from src.app.repositories import case_result_repository
    from src.app.services import progress_key as pk
    from tests.test_uat_runs import BODY, _live_plan

    _mode(monkeypatch, "draft")
    plan = await _live_plan(db)
    key = pk.build_progress_key(["SK-1"], json.dumps(BODY)).upper()
    await case_result_repository.record(db, progress_key=key, plan_id=plan.id, case_id="happy_path:0",
                                        status="passed", actor={"kind": "agent", "name": "swarm"},
                                        source="swarm-pilot")
    await case_result_repository.record(db, progress_key=key, plan_id=plan.id, case_id="happy_path:1",
                                        status="passed", actor={"kind": "human", "name": "Sam"}, source="ui")
    entry = await results_slack.on_pass_ticket(db, "sk-1", "release", comment_id="77", video_attached=True,
                                               deploy_note=None, attestation={"by": "Ram"})
    f = entry["facts"]
    assert entry["_id"] == "SK-1:pass_ticket:release:77" and f["outcome"] == "passed_release"
    # The Swarm row is an unapproved agent proposal: it does not count on the checklist.
    assert f["counts"]["passed"] == 1 and f["testers"] == ["hand-tested by Ram"]
    assert f["video"] == {"attached": True}
    assert "*passed to Ready for Release*" in results_slack.render(f)
