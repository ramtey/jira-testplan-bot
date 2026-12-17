"""swarm-fix-brief: package a failed UAT case as a Swarm fix brief. Dry run only.

Builds the brief (``src/app/services/swarm_fix_brief.py``) and saves it as a
draft next to the run's evidence and in ``swarm_fix_briefs``. It never posts
to Slack or messages Swarm: there is no send option, by design (c5 step 1).
"""

from __future__ import annotations

import asyncio
import json
from typing import Optional

import typer
from typing_extensions import Annotated

from .uat_gap_cmd import _setup


def swarm_fix_brief_cmd(
    ticket_key: Annotated[str, typer.Argument(help="Ticket key, e.g. SK-3415")],
    run_id: Annotated[Optional[int], typer.Option("--run", help="A UAT run id; default: the newest failures.")] = None,
    case_id: Annotated[Optional[str], typer.Option("--case", help="One case id, e.g. happy_path:1.")] = None,
    out: Annotated[Optional[str], typer.Option("--out", help="A .md path or a folder; default: the run's evidence folder.")] = None,
    no_diff: Annotated[bool, typer.Option("--no-diff", help="Skip the GitHub diff read.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Print the brief JSON too.")] = False,
):
    """
    Draft a Swarm fix brief for each failed case. Saves drafts; sends nothing.

    Exit codes: 0 drafted; 6 no failed case found.

    Examples:
        testplan swarm-fix-brief SK-3415
        testplan swarm-fix-brief SK-3261 --case edge_cases:6 --out ~/briefs/
    """
    _setup()
    from ...app.db.mongo import get_db
    from ...app.services import swarm_fix_brief

    if out and case_id is None and out.lower().endswith(".md"):
        typer.echo("--out with a .md file needs --case (one brief per file)", err=True)
        raise typer.Exit(2)

    async def go():
        db = get_db()
        built = await swarm_fix_brief.briefs(db, ticket_key, run_id=run_id, case_id=case_id,
                                             with_diff=not no_diff)
        saved = [await swarm_fix_brief.save(db, b, evidence_dir=b["evidence_dir"], out=out) for b in built]
        return built, saved

    try:
        built, saved = asyncio.run(go())
    except swarm_fix_brief.BriefRefused as e:
        typer.echo(f"NO BRIEF: {e.message}", err=True)
        raise typer.Exit(6)
    for b, s in zip(built, saved):
        j = b["json"]
        print(f"DRAFT (not sent) {j['ticket']} {j['case']['id']} · {j['source']}")
        print(f"  {s['markdown_path']}")
        print(f"  {s['json_path']}")
        for why in b["before_send"]:
            print(f"  before a live send: {why}")
        if as_json:
            print(json.dumps(j, indent=2, default=str))
