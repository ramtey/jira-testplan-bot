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
import logging
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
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
U = "https://example.atlassian.net/browse"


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


def test_the_pass_block_is_the_locked_format(jira_url):
    text = results_slack.render(_facts(deploy_note="Deploy check: SK-7 fix not on integ. Ram chose to proceed anyway."))
    assert text == (
        "✅ <https://example.atlassian.net/browse/SK-7|SK-7> Tabs &lt;scroll&gt; &amp; wrap — Passed → Ready for UAT\n"
        "Results: 9 passed · 0 failed · 1 not run\n"
        "Tested by: Swarm + local runner\n"
        "Jira: <https://example.atlassian.net/browse/SK-7?focusedCommentId=9|comment> · "
        "Video: <https://drive.example/v|video> · "
        "Bugs: <https://example.atlassian.net/browse/SK-8|SK-8>\n"
        "⚠️ Signed off before the fix was on integ (proceed anyway)")


@pytest.mark.parametrize("outcome,words", [
    ("passed_uat", "Passed → Ready for UAT"), ("passed_release", "Passed → Ready for Release"),
    ("passed_done", "Passed → Done")])
def test_every_pass_outcome_uses_the_pass_wording(jira_url, outcome, words):
    assert results_slack.render(_facts(outcome=outcome)).splitlines()[0] == (
        f"✅ <{U}/SK-7|SK-7> Tabs &lt;scroll&gt; &amp; wrap — {words}")


def test_the_fail_back_block_is_the_locked_format(jira_url):
    text = results_slack.render(_facts(
        outcome="failed_in_progress", reason="Toast never appears after Save",
        counts={"passed": 6, "failed": 1, "not_run": 0}, testers=["local runner"],
        tested_by=["local runner"], video=None, bugs=[]))
    assert text == (
        "❌ <https://example.atlassian.net/browse/SK-7|SK-7> Tabs &lt;scroll&gt; &amp; wrap — Failed → In Progress\n"
        "Reason: Toast never appears after Save\n"
        "Results: 6 passed · 1 failed · 0 not run\n"
        "Tested by: local runner\n"
        "Jira: <https://example.atlassian.net/browse/SK-7?focusedCommentId=9|comment> · Video: — · Bugs: none")


def test_pass_ticket_progress_fail_reads_failed_to_in_progress(jira_url):
    line = results_slack.render(_facts(outcome="failed", reason="x broke")).splitlines()[0]
    assert line.endswith(" — Failed → In Progress")


def test_a_fail_with_no_reason_says_not_recorded_and_no_counts_never_zeros(jira_url):
    text = results_slack.render(_facts(outcome="failed_in_progress", reason=None,
                                       counts={"passed": 0, "failed": 0, "not_run": 4}, testers=[],
                                       comment_url=None, video=None, bugs=[]))
    assert text.splitlines()[1:] == [
        "Reason: not recorded", "Results: not recorded", "Tested by: not recorded",
        "Jira: — · Video: — · Bugs: none"]


def test_zero_counts_are_printed_when_any_verdict_exists(jira_url):
    text = results_slack.render(_facts(counts={"passed": 0, "failed": 2, "not_run": 0}))
    assert text.splitlines()[1] == "Results: 0 passed · 2 failed · 0 not run"


def test_an_update_is_the_same_block_with_update_in_front(jira_url):
    f = _facts(outcome="failed_in_progress", reason="Save spins forever", counts={"passed": 6, "failed": 1})
    text = results_slack.render(f, update=True)
    assert text == "Update: " + results_slack.render(f)
    assert text.splitlines()[0] == (
        f"Update: ❌ <{U}/SK-7|SK-7> Tabs &lt;scroll&gt; &amp; wrap — Failed → In Progress")
    assert text.splitlines()[2] == "Results: 6 passed · 1 failed · 0 not run"
    # Threaded or standalone (a webhook has no thread), the block is the same.
    assert results_slack.render(f, update=True, standalone=True) == text


def test_needs_info_and_to_do_stay_truthful(jira_url):
    assert results_slack.render(_facts(outcome="needs_info")).splitlines()[0].endswith(
        " — Results posted → stays in testing")
    todo = results_slack.render(_facts(outcome="failed_todo", reason="wrong copy")).splitlines()
    assert todo[0].startswith("❌ ") and todo[0].endswith(" — Failed → To Do")
    assert todo[1] == "Reason: wrong copy"


def test_link_labels_and_an_attached_video(jira_url):
    line = results_slack.render(_facts(video={"attached": True}, bugs=["SK-9", "SK-8"])).splitlines()[-1]
    assert line == (f"Jira: <{U}/SK-7?focusedCommentId=9|comment> · "
                    f"Video: <{U}/SK-7?focusedCommentId=9|video> · "
                    f"Bugs: <{U}/SK-8|SK-8>, <{U}/SK-9|SK-9>")
    # Attached with no comment link: the ticket.
    line = results_slack.render(_facts(video={"attached": True}, comment_url=None)).splitlines()[-1]
    assert line.startswith(f"Jira: — · Video: <{U}/SK-7|video> · ")


def test_a_long_title_is_cut_at_a_word(jira_url):
    title = "Calculator defaults: the seller credit field keeps the old value after switching the deal type twice"
    head = results_slack.render(_facts(title=title)).splitlines()[0]
    shown = head.split("|SK-7> ", 1)[1].split(" — ", 1)[0]
    assert len(shown) <= results_slack.TITLE_MAX and shown.endswith("…")
    assert title.startswith(shown[:-1]) and title[len(shown) - 1] == " "
    no_title = results_slack.render(_facts(title=None)).splitlines()[0]
    assert no_title == f"✅ <{U}/SK-7|SK-7> — Passed → Ready for UAT"


@pytest.mark.parametrize("kinds,line", [
    (["Swarm"], "Tested by: Swarm"), (["local runner"], "Tested by: local runner"),
    (["hand-tested"], "Tested by: hand-tested"),
    (["hand-tested", "Swarm", "local runner"], "Tested by: Swarm + local runner + hand-tested"),
    ([], "Tested by: not recorded")])
def test_tested_by_holds_only_the_three_kinds(jira_url, kinds, line):
    assert results_slack.render(_facts(tested_by=kinds)).splitlines()[2] == line


@pytest.mark.parametrize("testers,counts_source,line", [
    (["Swarm", "local runner"], "bot", "Tested by: Swarm + local runner"),
    (["Hand-tested by Ram"], "bot", "Tested by: hand-tested"),
    (["Hand-tested"], "signoff", "Tested by: hand-tested"),
    (["Sam Tester"], "bot", "Tested by: hand-tested"),  # a person's marks in the bot
    (["Ram Teymouri"], "signoff", "Tested by: not recorded"),  # the signer, named as a guess
    (["earlier checklist marks"], "bot", "Tested by: not recorded"),
    ([], "bot", "Tested by: not recorded")])
def test_stored_entries_map_their_tester_labels(jira_url, testers, counts_source, line):
    text = results_slack.render(_facts(testers=testers, counts_source=counts_source))
    assert text.splitlines()[2] == line
    assert "Ram" not in text and "Sam" not in text


def test_stored_signer_with_no_case_results_is_not_recorded(jira_url):
    text = results_slack.render(_dec10(testers=["Ram Teymouri"]))
    assert text.splitlines()[1:3] == ["Results: not recorded", "Tested by: not recorded"]


@pytest.mark.parametrize("note,reason", [
    ("❌ QA Failed — back to In Progress\nBuild/env: Integ, 1.2.3\nIssue: Save button stays disabled after "
     "editing the price. Steps follow.\nSteps: 1. a 2. b", "Save button stays disabled after editing the price."),
    ("**Toast is missing** on save! Second sentence.", "Toast is missing on save!"),
    ("Issue: toast missing for qa.person@example.com", "toast missing for"),
    ("Build/env: Integ\n- The list jumps to the top when a row is deleted\nEvidence: attached",
     "The list jumps to the top when a row is deleted"),
    ("❌ QA Failed — back to In Progress\nBuild/env: Integ\nSteps: 1. open", None),
    ("", None), (None, None)])
def test_one_line_reason_takes_the_issue_from_the_fail_note(note, reason):
    assert results_slack.one_line_reason(note) == reason


def test_one_line_reason_cuts_long_text_at_a_word():
    note = "Issue: " + " ".join(["the upload dialog closes"] * 12)
    reason = results_slack.one_line_reason(note)
    assert len(reason) <= results_slack.FAIL_REASON_MAX and reason.endswith("…")
    assert not reason[:-1].endswith(" ") and "closes" in reason


def test_a_given_reason_is_printed_as_given_without_emails(jira_url):
    text = results_slack.render(_facts(outcome="failed", reason="Expected: 3 rows, got 2 (ask a@b.io)"))
    assert text.splitlines()[1] == "Reason: Expected: 3 rows, got 2 (ask )"


def test_testers_come_from_verdicts_and_the_hand_tested_flag():
    def r(kind, source, status="passed", name=None):
        return CaseResult(progress_key="k", case_id="c", status=status, source=source,
                          actor={"kind": kind, "name": name})
    results = [r("agent", "runner", "not_run", "qa-runner"), r("agent", "swarm-pilot", name="swarm"),
               r("agent", "runner", "failed"), r("human", "ui"), r("agent", "router", "not_run")]
    assert results_slack.testers_for(results, None) == ["Swarm", "local runner", "by hand"]
    assert results_slack.testers_for(results, None, "Ram Teymouri") == ["Swarm", "local runner", "Ram Teymouri"]
    assert results_slack.testers_for(results, {"by": "Ram"}) == ["Swarm", "local runner", "Hand-tested by Ram"]
    # A runner that only reported Not Run tested nothing.
    assert results_slack.testers_for(results[:1], None) == []


def test_who_passed_a_skipped_case_still_tested_it():
    skipped = [results_slack._SkipResult({"by": "Swarm (approved)", "actor_kind": "agent"}),
               results_slack._SkipResult({"by": "the runner (run 9, approved)", "actor_kind": "agent"}),
               results_slack._SkipResult({"by": "Sam", "actor_kind": "human"})]
    assert results_slack.testers_for(skipped, None) == ["Swarm", "local runner", "Sam"]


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
    assert f["testers"] == ["local runner"] and f["tested_by"] == ["local runner"]
    assert f["comment_url"] == "https://example.atlassian.net/browse/SK-1?focusedCommentId=c-9"
    assert poster.calls == []

    # Re-posting the same run is the same sign-off: still one message.
    await uat_review.repost(db, run, jira=TrackerJira(), transition=_transition([]))
    assert await db[results_slack.COLLECTION].count_documents({}) == 1

    view = await results_slack.view(db, "sk-1")
    assert view["mode"] == "draft" and view["current"]["state"] == "draft"
    assert view["current"]["text"] == (
        "✅ <https://example.atlassian.net/browse/SK-1|SK-1> — Passed → Ready for UAT\n"
        "Results: 1 passed · 0 failed · 4 not run\n"
        "Tested by: local runner\n"
        "Jira: <https://example.atlassian.net/browse/SK-1?focusedCommentId=c-9|comment> · Video: — · Bugs: none")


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
    assert "— Results posted → stays in testing" in poster.calls[0][1]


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
    assert thread2 == "1700000000.000001" and text2.startswith("Update: ❌ ")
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
    assert f["reason"] == "toast missing"
    assert results_slack.render(f).splitlines()[:2] == [
        "❌ <https://example.atlassian.net/browse/SK-42|SK-42> — Failed → In Progress", "Reason: toast missing"]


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
    # The channel gets the short form; the Jira comment keeps the full line.
    text = results_slack.render(row["facts"])
    assert text.splitlines()[-1] == "⚠️ Signed off before the fix was on integ (proceed anyway): verified on a local build"
    assert "chose to proceed anyway" not in text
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
    assert f["counts"]["passed"] == 1 and f["testers"] == ["Hand-tested by Ram"]
    assert f["tested_by"] == ["hand-tested"] and f["reason"] is None
    assert f["video"] == {"attached": True}
    assert results_slack.render(f).splitlines()[:3] == [
        "✅ <https://example.atlassian.net/browse/SK-1|SK-1> — Passed → Ready for Release",
        "Results: 1 passed · 0 failed · 5 not run", "Tested by: hand-tested"]


@pytest.mark.asyncio
async def test_pass_ticket_fail_back_carries_its_reason(db, monkeypatch, jira_url):
    from tests.test_uat_runs import _live_plan

    _mode(monkeypatch, "draft")
    await _live_plan(db)
    entry = await results_slack.on_pass_ticket(db, "SK-1", "progress", comment_id="90", video_attached=False,
                                               deploy_note=None, attestation=None,
                                               reason="Save   spins\nforever for qa@x.io")
    f = entry["facts"]
    assert f["outcome"] == "failed_in_progress" and f["reason"] == "Save spins forever for"
    assert results_slack.render(f) == (
        "❌ <https://example.atlassian.net/browse/SK-1|SK-1> — Failed → In Progress\n"
        "Reason: Save spins forever for\n"
        "Results: not recorded\n"
        "Tested by: not recorded\n"
        "Jira: <https://example.atlassian.net/browse/SK-1?focusedCommentId=90|comment> · Video: — · Bugs: none")


# ---------------------------------------------------------------------------
# Incoming-webhook posting (no token): N3 "B now"
# ---------------------------------------------------------------------------

HOOK = "https://hooks.slack.com/services/T0AAAAAAA/B0BBBBBBB/SECRETsecretSECRET123"


class Hook:
    """A mock Slack webhook: records each request, answers as told. Nothing
    leaves the process."""

    def __init__(self, status=200, body="ok", exc=None):
        self.status, self.body, self.exc = status, body, exc
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.exc:
            raise self.exc
        return httpx.Response(self.status, text=self.body)

    @property
    def sent(self):
        return [json.loads(r.content) for r in self.requests]


# The class itself is patched above; keep the real one reachable.
_RealWebhookPoster = results_slack.SlackWebhookPoster


@pytest.fixture
def hook(monkeypatch):
    def make(**kw):
        h = Hook(**kw)
        monkeypatch.setattr(settings, "results_slack_webhook_url", HOOK)
        monkeypatch.setattr(results_slack, "SlackWebhookPoster",
                            lambda: _RealWebhookPoster(HOOK, transport=httpx.MockTransport(h)))
        return h
    return make


@pytest.mark.asyncio
async def test_webhook_posts_the_text_once_and_records_it(db, monkeypatch, hook, jira_url):
    _mode(monkeypatch, "post", channel="")  # the webhook has its own channel
    h = hook()
    first = await results_slack.record(db, _facts())
    assert first["state"] == "posted" and first["error"] is None
    assert len(h.requests) == 1 and str(h.requests[0].url) == HOOK
    assert h.sent[0] == {"text": first["posted"]["text"]}
    assert first["posted"]["ts"] is None and first["posted"]["update"] is False
    assert HOOK not in json.dumps(first, default=str)

    # Idempotent: the same sign-off again posts nothing.
    again = await results_slack.record(db, _facts())
    assert again["_id"] == first["_id"] and len(h.requests) == 1
    assert await db[results_slack.COLLECTION].count_documents({}) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 403, 404, 410, 429, 500, 503])
async def test_webhook_error_codes_are_a_failure_not_a_post(db, monkeypatch, hook, status):
    _mode(monkeypatch, "post", channel="")
    h = hook(status=status, body="no_service")
    entry = await results_slack.record(db, _facts())
    assert entry["state"] == "post_failed" and f"HTTP {status}" in entry["error"]
    assert "posted" not in entry
    assert len(h.requests) == 1
    # Never retried by itself: recording the same sign-off again does nothing.
    await results_slack.record(db, _facts())
    assert len(h.requests) == 1
    view = await results_slack.view(db, "SK-7")
    assert view["current"]["state"] == "post_failed" and f"HTTP {status}" in view["current"]["error"]
    assert view["current"]["text"]  # the draft is kept


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["", "OK", "okay", "ok\nok", "no_text", "<html>proxy</html>",
                                  '{"ok": false, "error": "invalid_workflow"}', '{"ok": "true"}', "[true]"])
async def test_a_200_whose_body_is_not_ok_is_a_failure(db, monkeypatch, hook, body):
    _mode(monkeypatch, "post", channel="")
    hook(status=200, body=body)
    entry = await results_slack.record(db, _facts())
    assert entry["state"] == "post_failed" and "not ok" in entry["error"]


@pytest.mark.asyncio
async def test_a_redirect_is_a_failure(db, monkeypatch, hook):
    _mode(monkeypatch, "post", channel="")
    hook(status=302, body="")
    entry = await results_slack.record(db, _facts())
    assert entry["state"] == "post_failed" and "HTTP 302" in entry["error"]


@pytest.mark.asyncio
async def test_a_timeout_says_it_may_have_arrived_and_a_person_can_retry_once(db, monkeypatch, hook):
    _mode(monkeypatch, "post", channel="")
    h = hook(exc=httpx.ReadTimeout("slow", request=httpx.Request("POST", HOOK)))
    entry = await results_slack.record(db, _facts())
    assert entry["state"] == "post_failed" and "may still have arrived" in entry["error"]
    assert HOOK not in entry["error"]
    assert len(h.requests) == 1
    h.exc = None
    retried = await results_slack.post_entry(db, entry["_id"])
    assert retried["state"] == "posted" and len(h.requests) == 2


@pytest.mark.asyncio
async def test_a_connection_error_carrying_the_url_is_masked(db, monkeypatch, hook, caplog):
    _mode(monkeypatch, "post", channel="")
    hook(exc=httpx.ConnectError(f"All connection attempts failed for {HOOK}"))
    with caplog.at_level(logging.DEBUG):
        entry = await results_slack.record(db, _facts())
    assert entry["state"] == "post_failed" and "could not be reached" in entry["error"]
    assert "SECRET" not in entry["error"] and "SECRET" not in caplog.text


@pytest.mark.asyncio
async def test_a_token_is_preferred_over_the_webhook(db, monkeypatch, hook):
    _mode(monkeypatch, "post")
    h = hook()
    monkeypatch.setattr(settings, "results_slack_token", "xoxb-test")
    chat = FakePoster()
    monkeypatch.setattr(results_slack, "SlackChatPoster", lambda: chat)
    assert results_slack.transport() == "token"
    entry = await results_slack.record(db, _facts())
    assert entry["state"] == "posted" and len(chat.calls) == 1 and h.requests == []
    assert (await results_slack.view(db, "SK-7"))["transport"] == "token"


@pytest.mark.asyncio
async def test_without_a_token_or_a_webhook_post_mode_fails_loudly(db, monkeypatch):
    _mode(monkeypatch, "post")
    assert results_slack.transport() is None
    entry = await results_slack.record(db, _facts())
    # conftest refuses the real poster; the failure is on the card, the draft stays.
    assert entry["state"] == "post_failed" and entry["error"]


@pytest.mark.asyncio
async def test_a_webhook_update_is_standalone_and_names_the_ticket_and_outcome(db, monkeypatch, hook, jira_url):
    _mode(monkeypatch, "post", channel="")
    h = hook()
    await results_slack.record(db, _facts())
    second = await results_slack.record(
        db, _facts(signoff_id="workflow:fail-to-in-progress:c-2", outcome="failed_in_progress",
                   counts={"passed": 5, "failed": 2, "not_run": 1}))
    assert second["state"] == "posted" and second["posted"]["update"] is True
    assert second["posted"]["thread_ts"] is None
    text = h.sent[1]["text"]
    assert text.splitlines()[0] == ("Update: ❌ <https://example.atlassian.net/browse/SK-7|SK-7> "
                                    "Tabs &lt;scroll&gt; &amp; wrap — Failed → In Progress")
    assert text.splitlines()[1:3] == ["Reason: not recorded", "Results: 5 passed · 2 failed · 1 not run"]
    assert "thread_ts" not in h.sent[1] and set(h.sent[1]) == {"text"}
    assert len(h.requests) == 2

    # The card shows exactly this standalone text.
    view = await results_slack.view(db, "SK-7")
    assert view["transport"] == "webhook" and view["current"]["text"] == text


@pytest.mark.asyncio
async def test_the_webhook_url_is_never_in_logs_or_the_api(db, api, monkeypatch, hook, caplog):
    _mode(monkeypatch, "post", channel="")
    hook(status=404, body=f"no_service {HOOK}")
    with caplog.at_level(logging.DEBUG):
        entry = await results_slack.record(db, _facts())
        await results_slack.record(db, _facts(signoff_id="uat_run:2"))
    assert entry["state"] == "post_failed"
    stored = json.dumps([r async for r in db[results_slack.COLLECTION].find({})], default=str)
    async with api as c:
        r = await c.get("/tickets/SK-7/results-slack")
    assert r.status_code == 200
    for blob in (caplog.text, stored, r.text, entry["error"]):
        assert HOOK not in blob and "SECRET" not in blob and "hooks.slack.com/services" not in blob
    assert r.json()["transport"] == "webhook" and r.json()["channel_set"] is True


@pytest.mark.asyncio
async def test_httpx_request_logging_does_not_leak_the_url(monkeypatch, caplog):
    h = Hook()
    monkeypatch.setattr(settings, "results_slack_webhook_url", HOOK)
    poster = _RealWebhookPoster(HOOK, transport=httpx.MockTransport(h))
    with caplog.at_level(logging.DEBUG, logger="httpx"):
        await poster.post(None, "hi")
    assert caplog.text and "SECRET" not in caplog.text and h.sent == [{"text": "hi"}]


def test_scrub_masks_the_url_its_path_and_any_hooks_url(monkeypatch):
    monkeypatch.setattr(settings, "results_slack_webhook_url", HOOK)
    path = "/services/T0AAAAAAA/B0BBBBBBB/SECRETsecretSECRET123"
    assert results_slack.scrub(f"bad {HOOK} x") == "bad <webhook> x"
    assert "SECRET" not in results_slack.scrub(f"bad {path} x")
    assert "SECRET" not in results_slack.scrub("see https://hooks.slack.com/services/T1/B1/OTHER now")


def test_the_env_example_documents_the_webhook_with_a_placeholder_only():
    text = (Path(__file__).resolve().parents[1] / ".env.example").read_text()
    line = next(l for l in text.splitlines() if "RESULTS_SLACK_WEBHOOK_URL" in l and "=" in l)
    assert line.startswith("# RESULTS_SLACK_WEBHOOK_URL=") and "hooks.slack.com/services/T" not in line
    assert Settings.model_fields["results_slack_webhook_url"].default is None


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["ok", '{"ok": true}', '{"ok":true,"warning":"x"}'])
async def test_classic_and_workflow_builder_webhook_answers_count_as_posted(db, monkeypatch, hook, body):
    # /services/... answers plain "ok"; Workflow Builder /triggers/... answers {"ok": true}.
    _mode(monkeypatch, "post", channel="")
    h = hook(status=200, body=body)
    entry = await results_slack.record(db, _facts())
    assert entry["state"] == "posted"
    assert len(h.requests) == 1
    sent = json.loads(h.requests[0].content)
    assert list(sent) == ["text"] and sent["text"]


def test_workflow_builder_trigger_url_is_masked():
    url = "https://hooks.slack.com/triggers/T0000/123/abcSECRETdef"
    assert "abcSECRETdef" not in results_slack.scrub(f"failed posting to {url}")


# ---------------------------------------------------------------------------
# Dec 10 drafts (SK-3325, SK-3381): counts, who tested, no email
# ---------------------------------------------------------------------------

SK3325_DEPLOY = (
    "Deploy check: files-ui fix 14c0299 is not on staging or prod (staging runs hotfixv2.56.4-f03c49e; "
    "prod runs hotfixv2.56.4-f03c49e). qa.person@example.com chose to proceed anyway at 2026-12-10 17:39 UTC. "
    "Reason: Security ticket: Ready for Release per QA rule; fix (files-ui #572, 14c0299) verified on integ "
    "dev-33faeb0, not yet on staging/prod — ships with the next files-ui release")


def _dec10(**over):
    """A pass-ticket draft as stored on Dec 10: no case marks, no testers."""
    base = {"source": "pass_ticket", "outcome": "passed_release", "testers": [], "bugs": [],
            "counts": {"passed": 0, "failed": 0, "not_run": 19, "skipped": 0}, "video": {"attached": True}}
    return _facts(**{**base, **over})


def test_a_pass_with_no_case_results_never_prints_zero_passed(jira_url):
    text = results_slack.render(_dec10())
    assert text.splitlines()[0].endswith(" — Passed → Ready for Release")
    assert "0 passed" not in text and "not run" not in text
    assert text.splitlines()[1] == "Results: not recorded"
    # The update forms say the same.
    for kw in ({"update": True}, {"update": True, "standalone": True}):
        line = results_slack.render(_dec10(), **kw)
        assert "Results: not recorded" in line and "0 passed" not in line


def test_counts_the_sign_off_reported_print_the_results_line(jira_url):
    text = results_slack.render(_dec10(counts={"passed": 8, "failed": 0, "not_run": 0}, counts_source="signoff"))
    assert text.splitlines()[1] == "Results: 8 passed · 0 failed · 0 not run"


def test_the_deploy_override_is_one_short_line_with_no_email_or_time(jira_url):
    text = results_slack.render(_dec10(deploy_note=SK3325_DEPLOY))
    warn = text.splitlines()[-1]
    assert text.splitlines()[-2].startswith("Jira: ")
    assert warn.startswith("⚠️ Signed off before the fix was on staging / prod (proceed anyway): "
                           "Security ticket: Ready for Release per QA rule;")
    reason = warn.split("(proceed anyway): ", 1)[1]
    assert len(reason) <= results_slack.REASON_MAX and reason.endswith("…")
    assert reason.endswith("14c0299)…")  # cut at a word, not mid-word
    assert "@" not in text and "17:39" not in text and "UTC" not in text and "chose" not in text


def test_an_unconfirmed_deploy_and_no_reason_read_short_too():
    assert results_slack.short_deploy_note(
        "Deploy check (couldn't confirm): couldn't confirm deploy: the ticket's PRs could not be read from Jira. "
        "the tester chose to proceed anyway.") == "Signed off before the deploy was confirmed (proceed anyway)"
    assert results_slack.short_deploy_note(None) is None


def test_no_email_survives_anywhere_in_the_message(jira_url):
    text = results_slack.render(_facts(title="Ping someone@example.com", testers=["a.b@example.org"],
                                       deploy_note="Deploy check: x fix 1 is not on integ. Reason: ask c@d.io"))
    assert "@" not in text
    assert results_slack.person_name("a.b@example.org") is None


def test_done_target_says_done():
    assert results_slack.render(_dec10(outcome="passed_done")).splitlines()[0].endswith(" — Passed → Done")


@pytest.mark.asyncio
async def test_pass_ticket_with_no_marks_names_the_signer_from_jira_never_the_email(db, monkeypatch, jira_url):
    from tests.test_uat_runs import _live_plan

    _mode(monkeypatch, "draft")
    monkeypatch.setattr(settings, "qa_actor_email", "qa.person@example.com")
    looked_up = []

    async def jira_name(email):
        looked_up.append(email)
        return "Ram Teymouri"

    monkeypatch.setattr(results_slack, "_jira_display_name", jira_name)
    await _live_plan(db)
    entry = await results_slack.on_pass_ticket(db, "SK-1", "release", comment_id="88", video_attached=True,
                                               deploy_note=SK3325_DEPLOY, attestation=None)
    f = entry["facts"]
    assert f["signed_by"] == "Ram Teymouri" and f["testers"] == ["Ram Teymouri"]
    assert f["tested_by"] == []
    text = (await results_slack.view(db, "SK-1"))["current"]["text"]
    lines = text.splitlines()
    assert lines[1] == "Results: not recorded"
    assert lines[2] == "Tested by: not recorded"
    assert "@" not in text and "Ram" not in text
    # Looked up once per process, not per message.
    await results_slack.signer_name(db)
    assert looked_up == ["qa.person@example.com"]


@pytest.mark.asyncio
async def test_hand_tested_and_reported_counts_through_pass_ticket(db, monkeypatch, jira_url):
    from tests.test_uat_runs import _live_plan

    _mode(monkeypatch, "draft")
    await _live_plan(db)
    entry = await results_slack.on_pass_ticket(
        db, "SK-1", "done", comment_id="89", video_attached=False, deploy_note=None,
        attestation={"by": "Sam Tester"}, reported_counts={"passed": 3, "not_run": 0})
    text = results_slack.render(entry["facts"])
    lines = text.splitlines()
    assert lines[0].endswith(" — Passed → Done")
    assert lines[1] == "Results: 3 passed · 0 failed · 0 not run"
    assert lines[2] == "Tested by: hand-tested"
    assert "Sam" not in text


@pytest.mark.asyncio
async def test_a_failed_name_lookup_is_said_not_guessed_and_retried_later(db, monkeypatch):
    monkeypatch.setattr(settings, "qa_actor_email", "qa.person@example.com")

    async def down(email):
        raise RuntimeError("Jira 503")

    monkeypatch.setattr(results_slack, "_jira_display_name", down)
    assert await results_slack.signer_name(db) is None
    assert results_slack._display_names == {}
    assert results_slack.testers_for([], None, None) == []
    assert "Tested by: not recorded" in results_slack.render(_dec10())


@pytest.mark.asyncio
async def test_drafts_stored_before_the_fix_render_the_signer_on_the_card(db, monkeypatch, jira_url):
    """The Dec 10 drafts have no ``signed_by``: the card re-renders them with
    the signer, the honest counts line and the short deploy line."""
    _mode(monkeypatch, "draft")
    monkeypatch.setattr(settings, "qa_actor_email", "qa.person@example.com")

    async def jira_name(email):
        return "Ram Teymouri"

    monkeypatch.setattr(results_slack, "_jira_display_name", jira_name)
    old = _dec10(deploy_note=SK3325_DEPLOY)
    old.pop("signed_by", None)
    await db[results_slack.COLLECTION].insert_one(
        {"_id": "SK-7:pass_ticket:release:1", "ticket_key": "SK-7", "signoff_id": "pass_ticket:release:1",
         "source": "pass_ticket", "facts": old, "state": "draft", "seq": 1})
    text = (await results_slack.view(db, "SK-7"))["current"]["text"]
    lines = text.splitlines()
    assert lines[1:3] == ["Results: not recorded", "Tested by: not recorded"]
    assert lines[-1].startswith("⚠️ Signed off before the fix was on staging / prod (proceed anyway)")
    assert "@" not in text


@pytest.mark.asyncio
async def test_a_stored_done_pass_reads_passed_to_done(db, monkeypatch, jira_url):
    _mode(monkeypatch, "draft")
    await db[results_slack.COLLECTION].insert_one(
        {"_id": "SK-7:pass_ticket:done:2", "ticket_key": "SK-7", "signoff_id": "pass_ticket:done:2",
         "source": "pass_ticket", "facts": _dec10(outcome="passed"), "state": "draft", "seq": 1})
    text = (await results_slack.view(db, "SK-7"))["current"]["text"]
    assert text.splitlines()[0].endswith(" — Passed → Done")


@pytest.mark.asyncio
async def test_a_stored_bare_pass_takes_its_target_from_the_signoff_id(db, monkeypatch, jira_url):
    _mode(monkeypatch, "draft")
    await db[results_slack.COLLECTION].insert_one(
        {"_id": "SK-7:pass_ticket:release:3", "ticket_key": "SK-7", "signoff_id": "pass_ticket:release:3",
         "source": "pass_ticket", "facts": _dec10(outcome="passed"), "state": "draft", "seq": 1})
    text = (await results_slack.view(db, "SK-7"))["current"]["text"]
    assert text.splitlines()[0].endswith(" — Passed → Ready for Release")


@pytest.mark.asyncio
async def test_a_uat_fail_back_takes_its_reason_from_the_review_notes(db, monkeypatch, jira_url):
    _mode(monkeypatch, "draft")
    run = await _finished_run(db, monkeypatch)
    run = await uat_review.approve(
        db, run, next_step="fail-to-in-progress", jira=TrackerJira(), transition=_transition([]),
        notes="Build/env: Integ\nThe price field rejects decimals. Seen on iPhone 16.")
    assert run.tracker["outcome"] == "posted"
    row, = await db[results_slack.COLLECTION].find({}).to_list(None)
    f = row["facts"]
    assert f["outcome"] == "failed_in_progress" and f["reason"] == "The price field rejects decimals."
    lines = results_slack.render(f).splitlines()
    assert lines[0] == "❌ <https://example.atlassian.net/browse/SK-1|SK-1> — Failed → In Progress"
    assert lines[1] == "Reason: The price field rejects decimals."


def test_a_uat_fail_back_with_no_notes_names_the_failed_case():
    failed = CaseResult(progress_key="k", case_id="happy_path:1", status="failed", source="runner",
                        actor={"kind": "agent"}, case_title="Save a draft",
                        evidence=[{"kind": "assertion", "text": "Draft list stayed empty. Then more."}])
    passed = CaseResult(progress_key="k", case_id="happy_path:0", status="passed", source="runner",
                        actor={"kind": "agent"})
    reason = results_slack.uat_fail_reason({"notes": None}, {"happy_path:0": passed, "happy_path:1": failed})
    assert reason == "Save a draft failed: Draft list stayed empty."
    assert results_slack.uat_fail_reason({}, {"happy_path:0": passed}) is None
