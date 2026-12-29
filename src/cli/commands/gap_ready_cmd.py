"""gap-ready command: preview or list the n51 announcements of runs that tested nothing."""

import asyncio

import typer
from typing_extensions import Annotated

from ..cli_config import config_manager
from ...app.config import settings
from ...app.db.mongo import get_db
from ...app.services import gap_ready
from .watch_cmd import _apply_config_env


def gap_ready_cmd(
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Show the message a sweep would send now. Writes nothing; works with the flag off."),
    ] = False,
    list_: Annotated[
        bool,
        typer.Option("--list", help="List runs already announced (or claimed), newest first."),
    ] = False,
):
    """
    After auto-intake, a UAT run that waits for review with nothing tested is
    announced once to the In Testing lead's T3 thread (WATCH_GAP_READY_THREAD_ID)
    so it starts read-only gap workers. The watcher sweep does this when
    WATCH_GAP_READY_ENABLED is on. Never writes to Jira or Slack.

    Examples:
        testplan gap-ready --dry-run
        testplan gap-ready --list
    """
    if not config_manager.is_configured():
        typer.echo("Configuration incomplete. Run `testplan config show`.", err=True)
        raise typer.Exit(1)
    _apply_config_env()

    async def _go():
        db = get_db()
        if list_:
            return await gap_ready.list_dispatches(db)
        return await gap_ready.sweep(db, dry_run=dry_run or None, force=dry_run)

    out = asyncio.run(_go())
    if list_:
        if not out:
            print("gap-ready: no runs announced yet")
        for d in out:
            when = d.get("sent_at") or d.get("attempted_at") or d.get("claimed_at") or d.get("recorded_at")
            # Rows from before p3 have no kind: they were all "zero".
            print(f"run {d['_id']} {d.get('ticket_key')} plan {d.get('plan_id')} "
                  f"[{d.get('kind') or 'zero'}]: {d.get('state')} "
                  f"at {when:%Y-%m-%d %H:%M}Z to {d.get('thread_id')}" if when else
                  f"run {d['_id']} {d.get('ticket_key')}: {d.get('state')}")
            if d.get("not_runnable_reason"):
                print(f"  not runnable by a read-only worker: {d['not_runnable_reason']}")
        return
    mode = "dry run" if out.dry_run else ("live" if settings.watch_gap_ready_enabled else "disabled")
    print(f"gap-ready ({mode})")
    lines = out.log_lines()
    if not lines:
        print("nothing to announce" if out.reason != gap_ready.SKIP_DISABLED
              else "WATCH_GAP_READY_ENABLED is off (use --dry-run to preview)")
    for line in lines:
        print(line)
    if out.error:
        raise typer.Exit(1)
