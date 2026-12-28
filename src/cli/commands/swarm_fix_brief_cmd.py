"""swarm-fix-brief: package a failed UAT case as a Swarm fix brief.

Builds the brief (``src/app/services/swarm_fix_brief.py``) and saves it as a
draft next to the run's evidence and in ``swarm_fix_briefs``.

* default: draft only, nothing sent.
* ``--dry-run-send``: also runs every pre-send check
  (``src/app/services/swarm_fix_send.py``) and prints the exact Slack messages.
  Claims nothing, posts nothing.
* ``--send``: the one live send of a fix brief (c5 step 2). Run it ONLY after
  Ram's explicit go for that brief. Needs one brief (``--case``), every check
  passing, and the target repo in ``SWARM_FIX_REPOS`` (the dev opt-in, plan
  item d3). Nothing else in the bot calls it.
* ``--same-ticket``: a regression on the ticket under test; no separate bug
  ticket is needed, and the ticket must be in progress or in testing.
"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Optional

import typer
from typing_extensions import Annotated

from .uat_gap_cmd import _setup

EXIT_NO_FAILURE = 6
EXIT_REFUSED = 7
EXIT_NOT_SENT = 8


def _repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


def _read_dm() -> dict:
    """One read-only read of Swarm's DM (the ⏳ marker gate). A failed read is
    returned as such: the gate is then UNCHECKED and nothing is sendable."""
    from ...app.config import settings
    from ...app.services import swarm_autosend

    channel = settings.swarm_slack_channel
    if not channel:
        return {"ok": False, "error": "SWARM_SLACK_CHANNEL is not set"}
    try:
        return swarm_autosend.read_dm(channel, cwd=_repo_root(), runner=swarm_autosend.run_headless)
    except Exception as e:  # noqa: BLE001 — said as an unread DM, never a pass
        return {"ok": False, "error": f"{type(e).__name__}: {e}"[:200]}


def swarm_fix_brief_cmd(
    ticket_key: Annotated[str, typer.Argument(help="Ticket key, e.g. SK-3415")],
    run_id: Annotated[Optional[int], typer.Option("--run", help="A UAT run id; default: the newest failures.")] = None,
    case_id: Annotated[Optional[str], typer.Option("--case", help="One case id, e.g. happy_path:1.")] = None,
    out: Annotated[Optional[str], typer.Option("--out", help="A .md path or a folder; default: the run's evidence folder.")] = None,
    no_diff: Annotated[bool, typer.Option("--no-diff", help="Skip the GitHub diff read.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Print the brief JSON too.")] = False,
    same_ticket: Annotated[bool, typer.Option("--same-ticket", help="A regression on this ticket (in progress/testing): no separate bug ticket.")] = False,
    dry_run_send: Annotated[bool, typer.Option("--dry-run-send", help="Run every pre-send check and print the exact Slack messages. Posts nothing.")] = False,
    send: Annotated[bool, typer.Option("--send", help="LIVE: post this one brief to Swarm. Only after Ram's explicit go.")] = False,
):
    """
    Draft a Swarm fix brief for each failed case; optionally check or send one.

    Exit codes: 0 drafted (or sent); 6 no failed case found; 7 a pre-send
    check refused; 8 claimed but not (fully) posted, or the claim was taken.

    Examples:
        testplan swarm-fix-brief SK-3415
        testplan swarm-fix-brief SK-3261 --case edge_cases:6 --out ~/briefs/
        testplan swarm-fix-brief SK-3415 --case happy_path:1 --dry-run-send
        testplan swarm-fix-brief SK-3415 --case happy_path:1 --send   # after Ram's go only
    """
    _setup()
    from ...app.db.mongo import get_db
    from ...app.services import swarm_fix_brief

    if out and case_id is None and out.lower().endswith(".md"):
        typer.echo("--out with a .md file needs --case (one brief per file)", err=True)
        raise typer.Exit(2)
    if send and dry_run_send:
        typer.echo("--send and --dry-run-send are exclusive", err=True)
        raise typer.Exit(2)

    async def go():
        db = get_db()
        built = await swarm_fix_brief.briefs(db, ticket_key, run_id=run_id, case_id=case_id,
                                             with_diff=not no_diff, same_ticket=same_ticket)
        saved = [await swarm_fix_brief.save(db, b, evidence_dir=b["evidence_dir"], out=out) for b in built]
        preps = []
        if send or dry_run_send:
            from ...app.services import swarm_fix_send

            slack_read = await asyncio.to_thread(_read_dm)
            preps = [await swarm_fix_send.prepare(db, b, row_id=s["id"], same_ticket=same_ticket,
                                                  slack_read=slack_read)
                     for b, s in zip(built, saved)]
        sent = None
        if send and len(preps) == 1:
            from ...app.services import swarm_fix_send

            try:
                sent = await swarm_fix_send.send_live(db, preps[0], cwd=_repo_root())
            except swarm_fix_send.SendRefused as e:
                sent = {"refused": e}
        return built, saved, preps, sent

    try:
        built, saved, preps, sent = asyncio.run(go())
    except swarm_fix_brief.BriefRefused as e:
        typer.echo(f"NO BRIEF: {e.message}", err=True)
        raise typer.Exit(EXIT_NO_FAILURE)
    for b, s in zip(built, saved):
        j = b["json"]
        if s.get("locked"):
            print(f"LOCKED ({s['locked']}) {j['ticket']} {j['case']['id']} · {j['source']}: already past draft, "
                  "left as it was sent")
        else:
            print(f"DRAFT (not sent) {j['ticket']} {j['case']['id']} · {j['source']}"
                  + (" · same-ticket" if j.get("same_ticket") else ""))
        print(f"  {s['markdown_path']}")
        print(f"  {s['json_path']}")
        for why in b["before_send"]:
            print(f"  before a live send: {why}")
        if as_json:
            print(json.dumps(j, indent=2, default=str))

    if dry_run_send:
        from ...app.services import swarm_fix_send

        for p in preps:
            print()
            print(swarm_fix_send.render(p))
        return

    if send:
        _report_send(preps, sent)


def _report_send(preps: list[dict], result: dict | None) -> None:
    """The live send's outcome: exactly one brief, every check passed, then the claim."""
    if len(preps) != 1:
        typer.echo(f"REFUSED: --send posts one brief; {len(preps)} matched. Pick one with --case.", err=True)
        raise typer.Exit(EXIT_REFUSED)
    prep = preps[0]
    if result and result.get("refused"):
        e = result["refused"]
        typer.echo(f"REFUSED ({e.code}): {e.message}", err=True)
        raise typer.Exit(EXIT_REFUSED)
    if not result or not result.get("sent"):
        typer.echo(f"NOT SENT: {(result or {}).get('error') or result}", err=True)
        raise typer.Exit(EXIT_NOT_SENT)
    print(f"SENT {prep['ticket_key']} {prep['case_id']} to Swarm: ts {result.get('ts')} "
          f"{result.get('permalink') or ''}".rstrip())
