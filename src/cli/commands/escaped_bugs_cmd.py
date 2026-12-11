"""escaped-bugs command — goal N4: bugs that escaped QA, per ticket.

Reads Jira (and, within a budget, GitHub) read-only, works out which bugs
filed after a ticket left QA trace back to it, whether its test plan had a
case for each, and how long after sign-off and where each was found. Writes a
Markdown report and saves the run to Mongo so the next run can be compared
with it. No Jira, Slack or GitHub writes.

    .venv/bin/python -m src.cli.main escaped-bugs --since 2026-10-01 --project SK \\
        --out ~/uat-walkthroughs/n4-escaped-bugs/

Another team's workflow: name its QA and sign-off statuses (repeatable), e.g.
Books' ZIP (Ready To Test -> Testing -> UAT -> Done):

    ... escaped-bugs --since 2026-10-01 --project ZIP --qa-status Testing \\
        --signoff-status UAT --signoff-status Done --signoff-status Closed
"""

from __future__ import annotations

import asyncio
import os
from datetime import date, datetime
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from typing_extensions import Annotated

console = Console()


def _date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise typer.BadParameter(f"{value!r} is not a YYYY-MM-DD date")


def escaped_bugs(
    since: Annotated[str, typer.Option("--since", help="Tickets that left QA on or after this date (YYYY-MM-DD)")],
    project: Annotated[str, typer.Option("--project", "-p", help="Jira project key")] = "SK",
    until: Annotated[Optional[str], typer.Option("--until", help="…and on or before this date")] = None,
    out: Annotated[Optional[str], typer.Option("--out", "-o", help="Report file, or a folder to write it into")] = None,
    model: Annotated[bool, typer.Option("--model/--no-model", help="Ask the small model when text can't decide")] = True,
    max_model_calls: Annotated[int, typer.Option("--max-model-calls")] = 60,
    github: Annotated[bool, typer.Option("--github/--no-github", help="Read PR files/branches (shared token)")] = True,
    max_github_calls: Annotated[int, typer.Option("--max-github-calls")] = 300,
    save: Annotated[bool, typer.Option("--save/--no-save", help="Store the run in Mongo for trends")] = True,
    qa_status: Annotated[Optional[list[str]], typer.Option(
        "--qa-status", help="A QA status a ticket leaves when signed off (repeatable). "
                            "Default: settings.escaped_bug_qa_statuses (SK: In Testing)")] = None,
    signoff_status: Annotated[Optional[list[str]], typer.Option(
        "--signoff-status", help="A status that counts as signed off (repeatable). Default: "
                                 "settings.escaped_bug_signoff_statuses (SK: Ready for UAT, Ready for Release, "
                                 "Waiting on Release, Done, Closed)")] = None,
    weekly: Annotated[bool, typer.Option(
        "--weekly", help="Scheduled mode: do nothing if a run of this window was already saved this ISO week "
                         "(read from Mongo); refuse to save a run whose headline numbers missed inputs")] = False,
):
    """Escaped bugs per ticket: which bugs got past QA, whether the plan had a case, and when."""
    from ...app.services import escaped_bugs as svc

    start, end = _date(since), _date(until)
    path = folder = None
    if out:
        p = Path(os.path.expanduser(out))
        if p.is_dir() or out.endswith("/"):
            # Named after the run id once it exists, so reruns never overwrite.
            p.mkdir(parents=True, exist_ok=True)
            folder = str(p)
        else:
            p.parent.mkdir(parents=True, exist_ok=True)
            path = str(p)

    async def go():
        # One event loop for both Mongo reads: the client binds to the loop that made it.
        if weekly:
            from ...app.db.mongo import get_db

            done = await svc.ran_this_week(get_db(), project=project, since=start)
            if done:
                return done, None
        return None, await svc.run(project=project, since=start, until=end, persist=save, report_path=path,
                                   report_dir=folder, refuse_degraded=weekly,
                                   use_model=model, max_model_calls=max_model_calls, use_github=github,
                                   max_github_calls=max_github_calls,
                                   qa_statuses=qa_status or None, signoff_statuses=signoff_status or None)

    try:
        done, result = asyncio.run(go())
    except svc.DegradedRun as e:
        console.print(f"ERROR: escaped-bugs run NOT saved, its numbers would mislead: {e}")
        raise typer.Exit(1)
    if done:
        console.print(f"SKIP: run {done['_id']} of {project.upper()} since {since} was already saved this "
                      f"week ({done['created_at']:%Y-%m-%d %H:%M} UTC); nothing to do.")
        return
    path = path or result["run"].get("report_path")
    if path:
        Path(path).write_text(result["markdown"])
    s = result["run"]["summary"]
    params = result["run"]["params"]
    console.print(f"[bold]Run {result['run']['_id']}[/bold] {project.upper()} since {since}")
    console.print(f"  signed off = moved from {' / '.join(params['qa_statuses'])} to "
                  f"{' / '.join(params['signoff_statuses'])}")
    console.print(f"  signed-off tickets {s['signed_off_tickets']} · escaped bugs {s['escaped_bugs']} · "
                  f"per ticket {s['escaped_bugs_per_ticket']} · escape rate {s['escape_rate_pct']}%")
    console.print(f"  had a case {s['had_case_pct']}% (missed {s['missed_pct']}%, not run {s['not_run_pct']}%) · "
                  f"gap {s['gap_pct']}% · no plan {s['no_plan_pct']}% · median days {s['median_days_to_escape']}")
    c = result["run"]["counts"]
    console.print(f"  handoff tickets excluded {c['excluded_handoff_tickets']} "
                  f"({c['bugs_set_aside']} bug(s) set aside): "
                  + (", ".join(t["key"] for t in result["run"]["excluded_tickets"]) or "none"))
    if not s["signed_off_tickets"]:
        hint = next((n for n in result["run"]["notes"] if n.startswith("0 signed-off tickets")), None)
        hint = hint or (f"0 signed-off tickets once {c['excluded_handoff_tickets']} handoff ticket(s) were excluded"
                        if c["excluded_handoff_tickets"] else
                        "0 signed-off tickets; check --qa-status / --signoff-status")
        console.print(f"[yellow]  {hint}[/yellow]")
    console.print(f"  saved: {'yes' if save else 'no'} · report: {path or '(not written; pass --out)'}")
