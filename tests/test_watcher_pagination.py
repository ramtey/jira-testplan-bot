"""Both watcher searches must see Monday's whole queue or report a failed read."""
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import httpx
import pytest

from src.app import jira_client as jc
from src.app.services import queue_watcher as watcher


@pytest.fixture
def pages(monkeypatch):
    calls, replies = [], []

    class Client:
        async def post(self, url, headers, json):
            calls.append(json)
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return httpx.Response(200, request=httpx.Request("POST", url), json=reply)

    @asynccontextmanager
    async def fake(**kwargs):
        yield Client()

    monkeypatch.setattr(jc, "retrying_client", fake)
    monkeypatch.setattr(jc.JiraClient, "_ensure_authenticated", AsyncMock())
    monkeypatch.setattr(jc.JiraClient, "project_sprint_mode",
                        AsyncMock(return_value=jc.SprintMode(1, False, "board")))
    return calls, replies


def page(start, end, token=None):
    return {"issues": [{"key": f"QA-{i}"} for i in range(start, end)],
            **({"nextPageToken": token} if token else {})}


@pytest.mark.asyncio
@pytest.mark.parametrize("recent", [False, True])
@pytest.mark.parametrize("size,overlap", [(0, False), (100, False), (101, False), (101, True)])
async def test_complete_ordered_search(pages, recent, size, overlap):
    calls, replies = pages
    replies.append(page(0, min(100, size), "more" if size > 100 else None))
    if size > 100:
        replies.append(page(99 if overlap else 100, size))
    jira = jc.JiraClient()
    if recent:
        keys = await jira.search_keys_entered_status("QA", "In Testing", within_hours=72, settle_minutes=2)
        assert "AFTER -72h" in calls[-1]["jql"] and "AFTER -2m" in calls[-1]["jql"]
    else:
        keys = await watcher._find_queue("QA", "Ready To Test", jira=jira)
        assert "ORDER BY Rank" in calls[-1]["jql"]
    assert keys == [f"QA-{i}" for i in range(size)]
    assert not replies and "nextPageToken" not in calls[0]
    if size > 100:
        assert calls[1] == {**calls[0], "nextPageToken": "more"}


@pytest.mark.asyncio
async def test_ui_still_reads_one_page(pages):
    calls, replies = pages
    replies.append(page(0, 100, "more"))
    assert len(await jc.JiraClient().search_project_issues("QA", "Ready To Test")) == 100
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("recent", [False, True])
@pytest.mark.parametrize("second", [httpx.ReadTimeout("timeout"), page(99, 101, "more"), {"isLast": False, "issues": []}])
async def test_broken_page_invalidates_the_sweep(pages, monkeypatch, recent, second):
    calls, replies = pages
    replies.extend([page(0, 100, "more"), second])
    monkeypatch.setattr(watcher.auto_post, "posting_statuses", lambda: ["In Testing"])
    monkeypatch.setattr(watcher.integ_waits, "current_db", lambda: None)
    sweep = watcher.sweep_auto_post if recent else watcher.sweep_once
    result = await sweep(projects=["QA"], dry_run=True)
    assert result.queue_error and "Incomplete Jira search" in result.queue_error
    assert result.scanned == 0 and not result.outcomes and len(calls) == 2


@pytest.mark.asyncio
async def test_monday_sweep_reaches_weekend_move_on_page_two(pages, monkeypatch):
    from datetime import datetime
    from types import SimpleNamespace

    calls, replies = pages
    replies.extend([page(0, 100, "more"), page(99, 101)])
    monkeypatch.setattr(watcher.settings, "watch_active_days", "mon-fri")
    monkeypatch.setattr(watcher.settings, "watch_active_hours", "07:00-18:00")
    monkeypatch.setattr(watcher.settings, "auto_post_lookback_hours", 24)
    monkeypatch.setattr(watcher.watch_schedule, "current_time", lambda: datetime(2027, 1, 4, 7).astimezone())
    monkeypatch.setattr(watcher.auto_post, "posting_statuses", lambda: ["In Testing"])
    monkeypatch.setattr(watcher.integ_waits, "current_db", lambda: None)
    post = AsyncMock(return_value=SimpleNamespace(action="posted"))
    monkeypatch.setattr(watcher.auto_post, "auto_post_own_plan", post)
    result = await watcher.sweep_auto_post(projects=["QA"], dry_run=True)
    assert all("AFTER -63h" in call["jql"] for call in calls)
    assert not result.queue_error and result.scanned == 101
    assert [call.args[1] for call in post.await_args_list] == [f"QA-{n}" for n in range(101)]
