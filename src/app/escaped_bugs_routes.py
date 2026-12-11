"""Escaped bugs per ticket (goal N4): API.

Headless by design (no UI): read the stored runs, their links and the
Markdown report, or start a new run. A run is read-only against Jira and
GitHub and writes only its own Mongo documents. Mounted in main.py.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from .db.mongo import get_db
from .repositories import escaped_bug_repository as repo

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/escaped-bugs", tags=["escaped-bugs"])

# One run at a time: a run reads a few hundred Jira issues.
_running: dict[str, asyncio.Task] = {}


def _public(run: dict) -> dict:
    out = {k: v for k, v in run.items() if k != "report_markdown"}
    for k in ("created_at", "finished_at"):
        if hasattr(out.get(k), "isoformat"):
            out[k] = out[k].isoformat()
    return out


def _clean_link(link: dict) -> dict:
    return {k: v for k, v in link.items() if k != "_id"}


class RunRequest(BaseModel):
    project: str
    since: date
    until: date | None = None
    use_model: bool = True
    use_github: bool = True
    max_model_calls: int = 60
    max_github_calls: int = 300
    # Override settings.escaped_bug_qa_statuses / _signoff_statuses for this
    # run (another team's workflow). Empty or omitted keeps the settings.
    qa_statuses: list[str] | None = None
    signoff_statuses: list[str] | None = None


@router.get("/runs")
async def list_runs(project: str | None = None, limit: int = 20):
    """Stored runs, newest first, with their headline numbers (for trends)."""
    runs = await repo.list_runs(get_db(), project=project, limit=min(max(limit, 1), 200))
    return {"runs": [_public(r) for r in runs], "running": sorted(k for k, t in _running.items() if not t.done())}


@router.get("/runs/latest")
async def latest(project: str | None = None):
    run = await repo.latest_run(get_db(), project=project)
    if run is None:
        raise HTTPException(404, "no escaped-bug run stored yet")
    links = await repo.links_for_run(get_db(), run["_id"])
    return {"run": _public(run), "links": [_clean_link(x) for x in links]}


@router.get("/runs/{run_id}")
async def get_run(run_id: str):
    run = await repo.get_run(get_db(), run_id)
    if run is None:
        raise HTTPException(404, f"no escaped-bug run {run_id}")
    links = await repo.links_for_run(get_db(), run_id)
    return {"run": _public(run), "links": [_clean_link(x) for x in links]}


@router.get("/runs/{run_id}/report.md", response_class=PlainTextResponse)
async def run_report(run_id: str):
    db = get_db()
    run = await (repo.latest_run(db) if run_id == "latest" else repo.get_run(db, run_id))
    if run is None:
        raise HTTPException(404, f"no escaped-bug run {run_id}")
    return PlainTextResponse(run.get("report_markdown") or "", media_type="text/markdown")


@router.get("/tickets/{ticket_key}")
async def for_ticket(ticket_key: str, run_id: str | None = None):
    """Escaped bugs traced to one ticket, from the given run or the latest."""
    db = get_db()
    run = await (repo.get_run(db, run_id) if run_id else repo.latest_run(db, project=ticket_key.split("-")[0]))
    if run is None:
        raise HTTPException(404, "no escaped-bug run stored yet")
    links = await repo.links_for_run(db, run["_id"], ticket_key=ticket_key)
    signed_off = next((t for t in run.get("tickets") or [] if t["key"] == ticket_key.upper()), None)
    return {"run_id": run["_id"], "ticket": signed_off, "in_window": signed_off is not None,
            "links": [_clean_link(x) for x in links]}


@router.post("/runs", status_code=202)
async def start_run(req: RunRequest):
    """Start a run in the background; poll ``GET /escaped-bugs/runs``."""
    from .services import escaped_bugs

    project = req.project.upper()
    if project in _running and not _running[project].done():
        raise HTTPException(409, f"an escaped-bug run for {project} is already running")

    async def _go():
        try:
            await escaped_bugs.run(project=project, since=req.since, until=req.until,
                                   use_model=req.use_model, use_github=req.use_github,
                                   max_model_calls=req.max_model_calls, max_github_calls=req.max_github_calls,
                                   qa_statuses=req.qa_statuses or None,
                                   signoff_statuses=req.signoff_statuses or None)
        except Exception:
            logger.exception("escaped-bug run for %s failed", project)
            raise

    _running[project] = asyncio.create_task(_go())
    return {"status": "started", "project": project}
