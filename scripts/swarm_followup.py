"""n16 step 2: follow up a sent Swarm handoff's thread (ack, window, questions,
results.json, one nudge), or run the whole Swarm sweep the watcher runs.

Reads the thread through a headless ``claude -p`` with the Slack connector
(read tools only, writes denied). --dry-run never writes the database or Slack.

Usage:
    PYTHONPATH=src .venv/bin/python scripts/swarm_followup.py SK-1234 --dry-run
    PYTHONPATH=src .venv/bin/python scripts/swarm_followup.py SK-1234 --dry-run --force   # read a settled one too
    PYTHONPATH=src .venv/bin/python scripts/swarm_followup.py SK-1234 --as-of 2026-12-14T09:01:00-08:00  # replay
    PYTHONPATH=src .venv/bin/python scripts/swarm_followup.py --sweep [--dry-run]

Exit codes: 0 ok, 3 the thread could not be read, 4 no route.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.app.db.mongo import get_db  # noqa: E402
from src.app.services import qa_router, swarm_followup  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _show(out: dict) -> str:
    lines = [f"Swarm follow-up: {out['ticket_key']}"]
    if out.get("verdict"):
        lines.append(f"  state: {out['verdict']}")
    if out.get("read"):
        r = out["read"]
        lines.append(f"  thread read: ok={r.get('ok')} cost=${r.get('_cost_usd')} denials={r.get('_permission_denials')}"
                     + (f" error={r.get('error')}" if r.get("error") else ""))
    d = out.get("decision") or {}
    if d.get("facts"):
        lines.append("  facts: " + json.dumps(d["facts"], default=str, ensure_ascii=False, indent=1).replace("\n", "\n  "))
    a = dict(d.get("action") or {})
    if "results" in a:
        a["results"] = [f"{r['case_id']}: {r['status']} — {r['note'][:90]}" for r in a["results"]]
    lines.append("  decision: " + json.dumps(a, default=str, ensure_ascii=False, indent=1).replace("\n", "\n  "))
    if out.get("verdict"):
        lines.append(f"Verdict: {out['verdict']} (shown only; nothing written)")
    elif out.get("replay"):
        lines.append(f"Replay as of {out['replay']}: shown only; nothing written or posted")
    for line in out.get("lines") or []:
        lines.append(f"  log: {line}")
    return "\n".join(lines)


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("ticket", nargs="?")
    ap.add_argument("--sweep", action="store_true", help="run the watcher's whole Swarm sweep once")
    ap.add_argument("--dry-run", action="store_true", help="write nothing (database or Slack)")
    ap.add_argument("--force", action="store_true", help="read the thread even if the handoff is not 'sent'")
    ap.add_argument("--as-of", help="replay: the thread as it stood at this ISO time (implies --dry-run)")
    a = ap.parse_args()
    db = get_db()
    if a.sweep:
        for line in await swarm_followup.sweep(db, cwd=REPO, dry_run=a.dry_run):
            print(line)
        return 0
    if not a.ticket:
        ap.error("a ticket key or --sweep")
    doc = await qa_router.latest_for_ticket(db, a.ticket)
    if doc is None:
        print(f"{a.ticket.upper()} has not been routed")
        return 4
    as_of = None
    if a.as_of:
        from datetime import datetime

        as_of = datetime.fromisoformat(a.as_of)
        if as_of.tzinfo is None:
            ap.error("--as-of needs a UTC offset, e.g. 2026-12-14T09:01:00-08:00")
    out = await swarm_followup.follow_one(db, doc, cwd=REPO, dry_run=a.dry_run, force=a.force, as_of=as_of)
    if as_of:
        out["replay"] = as_of.isoformat()
    print(_show(out))
    return 3 if out.get("read") and not out["read"].get("ok") else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
