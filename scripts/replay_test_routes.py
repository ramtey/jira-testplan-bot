"""Replay the test router over real tickets, read-only, with sends mocked.

For each ticket: read its live plan and passes from Mongo, its PRs and deploy
state live (Jira, GitHub), decide the route (``qa_router.plan_route``) and,
for a Swarm or both route, build the handoff and run the PII scan. The "send"
goes to a fake Slack client that only records what it was given. Nothing is
written to Mongo, Jira or Slack.

Usage:
    PYTHONPATH=. .venv/bin/python scripts/replay_test_routes.py SK-2435 SK-3309 \
        [--out DIR] [--load 4.2]

``--out`` writes each handoff's JSON and DM text there. ``--load`` replays as
if the Mac had that 1-minute load (default: the real one).

Two options exist only to compare with a handoff built by hand in the past:
``--as-of 2026-12-09T16:18:00Z`` ignores case results recorded after that
time, and ``--legacy-as-passed`` treats legacy marks (``legacy_unknown``) as
passes, which the router itself never does (090a003 routes them).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.app import deploy_check  # noqa: E402
from src.app.db.mongo import get_db  # noqa: E402
from src.app.services import swarm_handoff, qa_router, uat_runs  # noqa: E402


class RecordingSlack:
    """Stands in for Slack: keeps what would have been posted."""

    def __init__(self):
        self.sent: list[dict] = []

    async def send(self, channel, text, file_name, content):
        self.sent.append({"channel": channel, "text": text, "file_name": file_name, "bytes": len(content)})
        return {"file_id": "F-MOCK", "permalink": None}


async def replay(key: str, *, out: Path | None, load: float | None, slack: RecordingSlack) -> dict:
    db = get_db()
    found = await uat_runs._live_run_plan(db, key)
    if found is None:
        return {"key": key, "route": "-", "rule": "-", "reason": "no plan of its own live", "decided_by": "-"}
    run_row, plan = found[:2]
    ticket = await uat_runs.read_ticket_builds(key) if qa_router.swarm_configured() else None
    decision, cases = await qa_router.plan_route(db, key, run_row, plan, ticket=ticket, load=load)
    row = {"key": key, "plan": plan.id, "route": decision.route, "rule": decision.rule,
           "reason": decision.reason, "decided_by": decision.decided_by,
           "swarm": len(decision.swarm), "local": len(decision.local),
           "risky": decision.risky, "model": decision.model}
    if decision.route in (qa_router.SWARM, qa_router.BOTH):
        route = {"ticket_key": key, "progress_key": None, **decision.as_doc(),
                 "summary": ticket.get("summary")}
        from src.app.services import progress_key as pk

        route["progress_key"] = pk.build_progress_key(list(run_row.ticket_keys or []), plan.body)
        check = deploy_check.evaluate(ticket, "uat")
        built = swarm_handoff.build(route, plan=plan, cases=cases, ticket=ticket, check=check)
        stored = swarm_handoff._stored(built, check, check.get("checked_at"))
        row.update(handoff=stored["state"], blocked=stored["blocked_reasons"], gate=stored["gate"]["status"],
                   pii=len(stored["pii_hits"]),
                   annotations=len(swarm_handoff.annotation_scan(built["json"], built["dm_text"])),
                   cases_handed=[c["id"] for c in built["json"]["cases"]])
        if stored["state"] == "pending_approval":
            await slack.send("D-MOCK", built["dm_text"], built["file_name"],
                             json.dumps(built["json"]).encode())
            row["mock_send"] = "recorded"
        if out:
            out.mkdir(parents=True, exist_ok=True)
            (out / built["file_name"]).write_text(json.dumps(built["json"], indent=2, ensure_ascii=False))
            (out / f"{key}-dm.txt").write_text(built["dm_text"])
    return row


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("keys", nargs="+")
    ap.add_argument("--out", type=Path)
    ap.add_argument("--load", type=float)
    ap.add_argument("--as-of")
    ap.add_argument("--legacy-as-passed", action="store_true")
    args = ap.parse_args()
    if args.as_of:
        from datetime import datetime

        from src.app.repositories import case_result_repository

        cutoff = datetime.fromisoformat(args.as_of.replace("Z", "+00:00"))
        real_list = case_result_repository.list_for_key

        async def list_as_of(db, *, progress_key):
            rows = await real_list(db, progress_key=progress_key)
            return [r for r in rows if r.created_at is None or uat_runs._aware(r.created_at) <= cutoff]

        case_result_repository.list_for_key = list_as_of
    if args.legacy_as_passed:
        real_skip = uat_runs.skip_for

        def skip_with_legacy(state, *, run_plan_id, remap=None):
            r = getattr(state, "effective", None)
            if getattr(r, "status", None) == "passed" and (r.actor or {}).get("kind") == "legacy_unknown":
                return {"code": "already_passed", "detail": "legacy mark (replay option)"}
            return real_skip(state, run_plan_id=run_plan_id, remap=remap)

        uat_runs.skip_for = skip_with_legacy
    slack = RecordingSlack()
    rows = []
    for key in args.keys:
        try:
            rows.append(await replay(key.upper(), out=args.out, load=args.load, slack=slack))
        except Exception as e:  # noqa: BLE001 — one ticket's failure is reported, not fatal
            rows.append({"key": key, "route": "error", "rule": "-", "reason": f"{type(e).__name__}: {e}",
                         "decided_by": "-"})
    for r in rows:
        print(json.dumps(r, default=str))
    print(f"mock Slack recorded {len(slack.sent)} send(s); nothing was posted")


if __name__ == "__main__":
    asyncio.run(main())
