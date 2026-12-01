"""Tickets that reached Ready for UAT with no walkthrough video and no reason.

The pass-to-UAT gate only sees moves made through the bot. A ticket moved
straight in Jira (by a dev, a PM, or QA by hand) skips it: no gate, no
comment, no video, and nothing noticed (audit 2026-11-30). This check finds
them after the fact. It only reads Jira; the dispatcher alerts on what it
finds and ``/health/uat`` shows it in the header.

A ticket is flagged when all of these hold:

* it is in Ready for UAT now and its plan needs a walkthrough (the same
  readiness rule the gate uses, so backend-only plans are never flagged);
* no comment since it last entered Ready for UAT holds a video link (Loom,
  Drive, a ``PR_VIDEO_URL_PREFIXES`` host) or a ``No walkthrough video:`` line;
* no video file was attached since then.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta
from typing import Any

from motor.motor_asyncio import AsyncIOMotorDatabase

from .. import uat_readiness
from ..config import settings
from ..db.base import utcnow
from ..jira_client import JiraClient
from ..models import video_url_re

logger = logging.getLogger(__name__)

STATUS = "Ready for UAT"
STORE_COLLECTION = "watcher_heartbeats"
STORE_ID = "walkthrough_audit"
# A comment or attachment a few minutes before the move counts: the bot uploads
# before it transitions, and people often comment just before moving.
GRACE = timedelta(minutes=15)
DRIVE_RE = re.compile(r"https?://drive\.google\.com/(?:file/d|open\?id=)", re.IGNORECASE)
REASON_RE = re.compile(r"no walkthrough video\s*:", re.IGNORECASE)
VIDEO_EXT = (".mp4", ".mov", ".webm", ".m4v")


def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        # Jira writes offsets as +0000, which fromisoformat rejects before 3.11.
        try:
            return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z")
        except ValueError:
            return None


def _has_video_or_reason(comment: dict) -> bool:
    text = json.dumps(comment.get("body") or "", ensure_ascii=False)
    return bool(video_url_re().search(text) or DRIVE_RE.search(text) or REASON_RE.search(text))


def classify(entered: dict | None, comments: list[dict], attachments: list[dict]) -> str | None:
    """None when the ticket is covered, else why it is flagged."""
    since = _ts((entered or {}).get("at"))
    if since is None:
        return None  # never moved there per the changelog: nothing to judge
    since -= GRACE
    for c in comments:
        at = _ts(c.get("created"))
        if at and at >= since and _has_video_or_reason(c):
            return None
    for a in attachments:
        at = _ts(a.get("created"))
        if at and at >= since and (a.get("filename") or "").lower().endswith(VIDEO_EXT):
            return None
    return "no video link, video attachment or 'No walkthrough video:' line since it moved"


async def find_missing(db: AsyncIOMotorDatabase, jira: JiraClient | None = None) -> list[dict[str, Any]]:
    """Every ticket in Ready for UAT that is missing a walkthrough (read-only)."""
    jira = jira or JiraClient()
    found: list[dict[str, Any]] = []
    for project in settings.workflow_project_prefixes or []:
        try:
            rows = await jira.search_project_issues(project.upper(), STATUS)
        except Exception as exc:
            logger.warning("walkthrough audit: %s search failed: %s", project, exc)
            continue
        for row in rows:
            key = getattr(row, "key", None) or (row.get("key") if isinstance(row, dict) else None)
            if not key:
                continue
            try:
                readiness = await uat_readiness.fetch_readiness(
                    db, ticket_key=key, load_attachments=jira.get_attachments)
                if not readiness.get("needs_walkthrough"):
                    continue
                entered = await jira.last_entered_status(key, STATUS)
                why = classify(entered, await jira.get_comments(key), await jira.get_attachments(key))
            except Exception as exc:
                logger.warning("walkthrough audit: %s skipped: %s", key, exc)
                continue
            if why:
                found.append({"ticket_key": key, "entered_at": entered.get("at"),
                              "moved_by": entered.get("by"), "reason": why})
    return found


async def run_and_store(db: AsyncIOMotorDatabase, jira: JiraClient | None = None) -> list[dict[str, Any]]:
    tickets = await find_missing(db, jira)
    await db[STORE_COLLECTION].update_one(
        {"_id": STORE_ID}, {"$set": {"at": utcnow(), "tickets": tickets}}, upsert=True)
    return tickets


async def stored(db: AsyncIOMotorDatabase) -> list[dict[str, Any]]:
    doc = await db[STORE_COLLECTION].find_one({"_id": STORE_ID})
    return list((doc or {}).get("tickets") or [])
