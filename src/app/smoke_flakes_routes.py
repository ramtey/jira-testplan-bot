"""Smoke-flake tracker API (n35). Headless; never posts to Slack.

POST /smoke-flakes/alerts   {"text": "...", "at": ISO?, "ref": "slack ts/permalink"?, "dump": bool?, "dry_run": bool?}
GET  /smoke-flakes/top?days=14&limit=20&known=false
POST /smoke-flakes/{signature}/mark   {"known": true|false|null, "ticket": "SK-1", "note": "..."}
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from .db.mongo import get_db
from .services import smoke_flakes as svc

router = APIRouter(prefix="/smoke-flakes", tags=["smoke-flakes"])


class AlertIn(BaseModel):
    text: str
    at: datetime | None = None
    ref: str | None = None
    dump: bool = False
    dry_run: bool = False
    source: str = "api"


class MarkIn(BaseModel):
    known: bool | None = None
    ticket: str | None = None
    note: str | None = None


@router.post("/alerts")
async def post_alert(body: AlertIn):
    at = body.at if (body.at is None or body.at.tzinfo) else body.at.replace(tzinfo=timezone.utc)
    alerts = (svc.parse_channel_dump(body.text) if body.dump
              else [svc.parse_alert(body.text, at=at, source_ref=body.ref)])
    rows = await svc.ingest(get_db(), alerts, source=body.source, save=not body.dry_run)
    return {"alerts": len(alerts), "passing": sum(a.passed for a in alerts), "failures": rows}


@router.get("/top")
async def get_top(days: int = 14, limit: int = 20, known: bool = False):
    return {"days": days, "signatures": await svc.top(get_db(), days=days, limit=limit, known_only=known)}


@router.post("/{signature}/mark")
async def post_mark(signature: str, body: MarkIn):
    row = await svc.mark(get_db(), signature, known=body.known, ticket=body.ticket, note=body.note)
    if not row:
        raise HTTPException(404, f"no single signature matches {signature!r}")
    return row
