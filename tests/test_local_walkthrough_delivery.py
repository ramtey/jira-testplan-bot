"""Fix 6 (audit 2026-11-30): a narrated walkthrough on this machine reaches the
ticket on pass-to-UAT, and tickets moved to Ready for UAT outside the bot with
no video and no reason are found.

No headless run was ever approved (runs 60-130), so `uat_video.publish` never
ran and no recorded video ever reached Jira; SK-3071 passed with "nothing new
to show". These tests stub Jira and Drive; the files are real, in tmp_path.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from src.app.config import settings
from src.app.services import uat_video, walkthrough_audit
from src.app.services.walkthrough_audit import classify

from .test_walkthrough_surface_gate import _jira_stub, _pass_to_uat, _ui_plan


def _video(root: Path, rel: str, *, age_days: float = 0) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\x00" * 128)
    if age_days:
        t = time.time() - age_days * 86400
        os.utime(p, (t, t))
    return p


def _root() -> Path:
    return Path(settings.uat_evidence_root)


# --- finding the local walkthrough -----------------------------------------


def test_finds_the_newest_narrated_walkthrough_in_the_ticket_or_its_runs():
    _video(_root(), "sk3014/07-sk3014-walkthrough-narrated.mp4", age_days=3)
    newer = _video(_root(), "sk3014/run-93/24-sk3014-walkthrough-narrated.mp4", age_days=1)
    assert uat_video.find_local_walkthrough("SK-3014") == newer.parent


@pytest.mark.parametrize("rel, age", [
    ("sk3014/07-sk3014-walkthrough.mp4", 0),                       # not narrated
    ("sk3014/14-sk3014-bug-walkthrough-narrated.mp4", 0),          # a bug video
    ("sk3014/07-sk3014-walkthrough-narrated.mp4", 20),             # an earlier pass
    ("sk9999/07-sk9999-walkthrough-narrated.mp4", 0),              # another ticket
])
def test_ignores_what_is_not_this_passs_walkthrough(rel, age):
    _video(_root(), rel, age_days=age)
    assert uat_video.find_local_walkthrough("SK-3014") is None


# --- pass-to-UAT -----------------------------------------------------------


def test_local_walkthrough_clears_the_gate_and_its_drive_link_is_in_the_comment():
    _video(_root(), "sk3014/24-sk3014-walkthrough-narrated.mp4")
    publish = AsyncMock(return_value={"host": "drive_folder", "name": "pass-walkthrough.mp4",
                                      "link": "https://drive.google.com/file/d/abc/view"})
    with patch.object(uat_video, "publish", publish):
        response, jira = _pass_to_uat(_ui_plan())
    assert response.status_code == 200, response.text
    assert publish.await_args.kwargs["ticket_key"] == "SK-3014"
    assert publish.await_args.kwargs["label"].startswith("pass-")
    looms = jira.post_qa_pass_comment.await_args.args[1]
    assert "https://drive.google.com/file/d/abc/view" in looms
    jira.transition_issue.assert_awaited_once()


def test_jira_attachment_is_named_in_the_comment():
    _video(_root(), "sk3014/24-sk3014-walkthrough-narrated.mp4")
    publish = AsyncMock(return_value={"host": "jira", "name": "walkthrough-final.mp4",
                                      "bytes": 900_000, "attachment_id": "77"})
    with patch.object(uat_video, "publish", publish):
        response, jira = _pass_to_uat(_ui_plan())
    assert response.status_code == 200, response.text
    summary = jira.post_qa_pass_comment.await_args.args[2]
    assert "Walkthrough video: walkthrough-final.mp4 (attached to this ticket)." in summary


def test_a_given_video_link_wins_and_nothing_is_published():
    _video(_root(), "sk3014/24-sk3014-walkthrough-narrated.mp4")
    publish = AsyncMock()
    with patch.object(uat_video, "publish", publish):
        response, _ = _pass_to_uat(_ui_plan(), payload='{"loom_urls": ["https://www.loom.com/share/abc123"]}')
    assert response.status_code == 200, response.text
    publish.assert_not_awaited()


def test_no_local_video_and_no_link_still_gets_409():
    publish = AsyncMock()
    with patch.object(uat_video, "publish", publish):
        response, jira = _pass_to_uat(_ui_plan())
    assert response.status_code == 409
    publish.assert_not_awaited()
    jira.transition_issue.assert_not_awaited()


# --- tickets moved outside the bot ------------------------------------------

MOVED = {"at": "2026-11-30T14:20:00.000-0800", "by": "Dev One"}


def _comment(text: str, created: str = "2026-11-30T14:25:00.000-0800") -> dict:
    return {"created": created, "body": {"type": "doc", "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": text}]}]}}


@pytest.mark.parametrize("comments, attachments, flagged", [
    ([], [], True),
    ([_comment("Moved, looks good")], [], True),
    ([_comment("Video: https://www.loom.com/share/abc123")], [], False),
    ([_comment("https://drive.google.com/file/d/xyz/view")], [], False),
    ([_comment("No walkthrough video: backend only")], [], False),
    # A video from an earlier pass does not cover this move.
    ([_comment("https://www.loom.com/share/old", created="2026-11-19T10:00:00.000-0800")], [], True),
    ([], [{"filename": "walk.mp4", "created": "2026-11-30T14:10:00.000-0800"}], False),  # within grace
    ([], [{"filename": "shot.png", "created": "2026-11-30T14:30:00.000-0800"}], True),
])
def test_classify(comments, attachments, flagged):
    assert (classify(MOVED, comments, attachments) is not None) is flagged


def test_never_moved_there_is_not_judged():
    assert classify(None, [], []) is None


def test_find_missing_only_flags_tickets_that_need_a_walkthrough(monkeypatch):
    monkeypatch.setattr(settings, "workflow_project_prefixes", ["SK"])
    jira = _jira_stub()
    jira.search_project_issues = AsyncMock(return_value=[{"key": "SK-1"}, {"key": "SK-2"}])
    jira.last_entered_status = AsyncMock(return_value=MOVED)
    jira.get_comments = AsyncMock(return_value=[])
    needs = {"SK-1": True, "SK-2": False}
    readiness = AsyncMock(side_effect=lambda db, ticket_key, load_attachments: {
        "needs_walkthrough": needs[ticket_key]})
    with patch.object(walkthrough_audit.uat_readiness, "fetch_readiness", readiness):
        found = asyncio.run(walkthrough_audit.find_missing(db=None, jira=jira))
    assert [t["ticket_key"] for t in found] == ["SK-1"]
    assert found[0]["moved_by"] == "Dev One"
