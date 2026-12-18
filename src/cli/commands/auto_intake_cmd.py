"""auto-intake command: move ready tickets from the QA queue into testing (n31)."""

import asyncio
from typing import List, Optional

import typer
from typing_extensions import Annotated

from ..cli_config import config_manager
from ...app.config import settings
from ...app.services import auto_intake, queue_watcher
from .watch_cmd import _apply_config_env


def auto_intake_cmd(
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Check every gate and list what would move. Writes nothing."),
    ] = False,
    project: Annotated[
        Optional[List[str]],
        typer.Option("--project", "-p", help="Jira project key (repeatable). Defaults to the watched projects."),
    ] = None,
    key: Annotated[
        Optional[List[str]],
        typer.Option("--key", "-k", help="Check only this ticket (repeatable) instead of reading the queue."),
    ] = None,
):
    """
    Move tickets from the QA queue (WATCH_STATUS) to AUTO_POST_STATUS and
    assign them, once each has a counted live plan and every PR that is its
    change has merged. The watcher sweep runs this when
    WATCH_AUTO_INTAKE_ENABLED is on; --dry-run previews it whether or not it is.

    Examples:
        testplan auto-intake --dry-run
        testplan auto-intake --dry-run -k SK-3414
    """
    if not config_manager.is_configured():
        typer.echo("Configuration incomplete. Run `testplan config show`.", err=True)
        raise typer.Exit(1)
    _apply_config_env()
    projects = [p.upper() for p in project] if project else queue_watcher.watched_projects()
    if not projects:
        typer.echo("No projects to look at. Pass --project or set WATCH_PROJECTS.", err=True)
        raise typer.Exit(1)
    result = asyncio.run(auto_intake.sweep(projects=projects, dry_run=dry_run,
                                           keys=[k.upper() for k in key] if key else None))
    mode = "dry run" if dry_run else ("live" if settings.watch_auto_intake_enabled else "disabled")
    print(f"auto-intake ({mode}): {settings.watch_status!r} -> {settings.auto_post_status!r}, "
          f"{result.scanned} in the queue across {', '.join(projects)}")
    for line in result.log_lines():
        print(line)
    if result.queue_error:
        raise typer.Exit(1)
