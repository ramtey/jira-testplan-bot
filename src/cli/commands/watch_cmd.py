"""Watch command — pre-generate plans for tickets landing in the QA queue."""

import asyncio
import os
from typing import List, Optional

import typer
from rich.console import Console
from rich.table import Table
from typing_extensions import Annotated

from ..cli_config import config_manager
from ...app import watch_schedule
from ...app.config import settings
from ...app.services import auto_intake, auto_post, queue_watcher

console = Console()

# Colour per outcome so a long sweep reads at a glance.
_ACTION_STYLE = {
    "generated": "green",
    "skipped": "dim",
    "failed": "red",
}

# Skip reasons in the operator's words. A sweep that skips everything should
# say why in terms of the guard that fired, not an enum name.
_REASON_LABEL = {
    queue_watcher.SKIP_ALREADY_PLANNED: "already has a plan",
    queue_watcher.SKIP_COOLDOWN: f"attempted in the last {settings.watch_retry_cooldown_hours}h",
    queue_watcher.SKIP_NO_MERGED_PR: "no merged PR linked — link it on the ticket or in a comment",
    queue_watcher.SKIP_NO_SOURCE: "generator found no PR — link it on the ticket or in a comment",
    queue_watcher.SKIP_GITHUB_UNREADABLE: "GitHub refuses the bot — held",
    queue_watcher.SKIP_ON_HOLD: "on hold — QA parked this ticket",
    queue_watcher.SKIP_CAP_REACHED: "per-sweep cap reached",
    queue_watcher.SKIP_NON_TESTABLE: "issue type isn't planned for",
    "dry_run": "would generate",
    "fetch_failed": "Jira fetch failed",
    "generate_failed": "generation failed",
    "db_unavailable": "database unavailable, retrying soon",
    "persist_failed": "plan generated but not saved, retrying soon",
}


def _apply_config_env() -> None:
    """Push the stored CLI config into the env the app settings read.

    Same shape as `health` and `generate` — the watcher runs outside the
    API process, so it has no other source for these.
    """
    config = config_manager.load()
    os.environ["JIRA_URL"] = config.jira_url or ""
    os.environ["JIRA_USERNAME"] = config.jira_email or ""
    os.environ["JIRA_API_TOKEN"] = config.jira_token or ""
    os.environ["ANTHROPIC_API_KEY"] = config.anthropic_key or ""
    os.environ["GITHUB_TOKEN"] = config.github_token or ""
    os.environ["FIGMA_TOKEN"] = config.figma_token or ""
    os.environ["LLM_PROVIDER"] = "claude"


def skip_lines(result: queue_watcher.SweepResult) -> list[str]:
    """`skipped <key> <reason>: <label>` per skipped ticket, for the log."""
    lines = []
    for o in result.skipped:
        label = _REASON_LABEL.get(o.reason)
        lines.append(f"skipped {o.ticket_key} {o.reason}" + (f": {label}" if label else ""))
    return lines


def _render(result: queue_watcher.SweepResult, *, quiet: bool) -> None:
    if result.queue_error:
        # An unreadable board is not an empty board — never let it read as
        # a quiet success.
        console.print(f"[red]✗ Could not read the queue:[/red] {result.queue_error}")

    if quiet:
        for outcome in result.generated:
            print(outcome.ticket_key)
        # One line per skip, every sweep: the quiet log used to show only
        # timestamps while a ticket with no PR sat unplanned for a day.
        for line in skip_lines(result):
            print(line)
        return

    if not result.outcomes:
        console.print(
            f"[dim]Queue empty — nothing in \"{settings.watch_status}\".[/dim]"
        )
        return

    table = Table(show_header=True, header_style="bold")
    table.add_column("Ticket", style="cyan", no_wrap=True)
    table.add_column("Action")
    table.add_column("Detail", style="dim")

    for outcome in result.outcomes:
        label = _REASON_LABEL.get(outcome.reason, outcome.reason or "")
        detail = " — ".join(p for p in (label, outcome.detail) if p)
        table.add_row(
            outcome.ticket_key,
            f"[{_ACTION_STYLE.get(outcome.action, 'white')}]{outcome.action}[/]",
            detail,
        )

    console.print(table)
    console.print(
        f"[dim]{result.scanned} scanned · "
        f"{len(result.generated)} generated · "
        f"{len(result.skipped)} skipped · "
        f"{len(result.failed)} failed[/dim]"
    )


_AUTO_POST_LABEL = {
    auto_post.SKIP_NO_OWN_PLAN: "no plan of its own yet",
    auto_post.SKIP_EMPTY_PLAN: "plan has no cases — not posted",
    auto_post.SKIP_ALREADY_LIVE: "a plan is already live",
    auto_post.POSTED_UPDATED: "regeneration updated in place",
    auto_post.SKIP_COMMENT_EXISTS: "ticket already has a plan comment",
    auto_post.SKIP_POST_IN_PROGRESS: "another process is posting it",
    "dry_run": "would post",
}


def _render_auto_post(result: queue_watcher.AutoPostSweepResult, *, quiet: bool) -> None:
    status = " / ".join(auto_post.posting_statuses()) or settings.auto_post_status
    if result.queue_error:
        console.print(f"[red]✗ Could not read \"{status}\":[/red] {result.queue_error}")
    # Always printed, quiet or not: a queued run is what the dispatcher acts
    # on, and a refusal is the only trace of why a ticket never ran.
    for key, route in result.routes.items():
        print(f"test route {key}: {route}")
    # Plans for tickets that reached testing with none (a watcher hold they
    # left mid-wait, or a queue they crossed unplanned): an unattended Opus
    # call or a failure, so printed even when quiet. A skip repeats every
    # sweep until the ticket ages out of the lookback, so only when not quiet.
    for o in result.planned:
        if quiet and o.action == "skipped":
            continue
        why = " — ".join(x for x in (o.reason, o.detail) if x)
        print(f"in-testing plan {o.action} {o.ticket_key}" + (f": {why}" if why else ""))
    for key in result.uat_queued:
        print(f"uat run queued {key}")
    for key, why in result.uat_errors.items():
        print(f"uat run not queued {key}: {why}")

    if quiet:
        # Failures print even when quiet: a post that didn't land is the
        # thing the log exists to show.
        for o in result.outcomes:
            if o.action == auto_post.POSTED:
                print(f"posted {o.ticket_key} ({o.detail})")
            elif o.action == auto_post.FAILED:
                print(f"auto-post failed {o.ticket_key}: {o.reason} — {o.detail}")
        return

    if not result.outcomes:
        console.print(
            f"[dim]Nothing entered \"{status}\" in the last "
            f"{settings.auto_post_lookback_hours}h.[/dim]"
        )
        return

    table = Table(show_header=True, header_style="bold", title=f"Auto-post on \"{status}\"")
    table.add_column("Ticket", style="cyan", no_wrap=True)
    table.add_column("Action")
    table.add_column("Detail", style="dim")
    style = {auto_post.POSTED: "green", auto_post.SKIPPED: "dim", auto_post.FAILED: "red"}
    for o in result.outcomes:
        label = _AUTO_POST_LABEL.get(o.reason, o.reason or "")
        detail = " — ".join(p for p in (label, o.detail) if p)
        table.add_row(o.ticket_key, f"[{style.get(o.action, 'white')}]{o.action}[/]", detail)
    console.print(table)


def watch(
    once: Annotated[
        bool,
        typer.Option("--once", help="Run a single sweep and exit instead of looping."),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option(
            "--dry-run",
            help="Run every guard but stop short of generating — shows what would be picked up.",
        ),
    ] = False,
    project: Annotated[
        Optional[List[str]],
        typer.Option(
            "--project",
            "-p",
            help="Jira project key to watch (repeatable). Defaults to the configured projects.",
        ),
    ] = None,
    status: Annotated[
        Optional[str],
        typer.Option(
            "--status",
            "-s",
            help=f'Status that means "in the QA queue". Default: "{settings.watch_status}".',
        ),
    ] = None,
    interval: Annotated[
        Optional[int],
        typer.Option(
            "--interval",
            "-i",
            help=f"Seconds between sweeps. Default: {settings.watch_interval_seconds}.",
        ),
    ] = None,
    max_per_sweep: Annotated[
        Optional[int],
        typer.Option(
            "--max",
            help=f"Cap on plans generated per sweep. Default: {settings.watch_max_per_cycle}.",
        ),
    ] = None,
    quiet: Annotated[
        bool,
        typer.Option("--quiet", "-q", help="Log-friendly output: keys that got a plan, then one line per skipped ticket."),
    ] = False,
    anytime: Annotated[
        bool,
        typer.Option(
            "--anytime",
            help="Sweep even outside WATCH_ACTIVE_DAYS / WATCH_ACTIVE_HOURS.",
        ),
    ] = False,
    key: Annotated[
        Optional[List[str]],
        typer.Option(
            "--key",
            "-k",
            help="With --once: plan-check and intake-check only this ticket (repeatable), "
                 "whatever its status; skips the auto-post, Swarm and gap-ready sweeps.",
        ),
    ] = None,
):
    """
    Pre-generate test plans for tickets sitting in the QA queue.

    Sweeps the configured projects for tickets in the queue status and
    generates a plan for any that don't have one — so the tester opens a
    ticket that already has its plan, critics and (for bugs) Bug Lens
    analysis waiting, instead of starting a multi-minute Opus run by hand.

    Each sweep generates real Opus calls with nobody watching, so tickets
    are skipped when they already have a plan, have no merged PR, are on
    hold, were attempted recently, or when the per-sweep cap is hit. Start
    with --dry-run to see what a real sweep would pick up.

    Examples:
        testplan watch --dry-run --once
        testplan watch --dry-run --once -k SK-3414
        testplan watch --once
        testplan watch --interval 600
        testplan watch -p SK -p SL --status "Ready for QA"
    """
    if not config_manager.is_configured():
        console.print("[red]✗ Configuration incomplete![/red]")
        console.print(
            "\nRun [cyan]testplan config show[/cyan] to see missing configuration."
        )
        raise typer.Exit(1)

    _apply_config_env()

    projects = [p.upper() for p in project] if project else queue_watcher.watched_projects()
    status_name = status or settings.watch_status

    if not projects:
        console.print(
            "[red]✗ No projects to watch.[/red] Pass --project or set WATCH_PROJECTS."
        )
        raise typer.Exit(1)

    if not quiet:
        mode = "dry run" if dry_run else "live"
        console.print(
            f"[bold blue]Watching[/bold blue] {', '.join(projects)} "
            f'for tickets in "{status_name}" [dim]({mode})[/dim]'
        )

    try:
        active = anytime or watch_schedule.is_active()
    except watch_schedule.ScheduleError as e:
        # A schedule that cannot be read must not quietly mean "always" or
        # "never" — either would hide the mistake for days.
        console.print(f"[red]✗ Bad watcher schedule:[/red] {e}")
        raise typer.Exit(1)

    keys = [k.upper() for k in key] if key else None
    if keys and not once:
        console.print("[red]✗ --key needs --once.[/red]")
        raise typer.Exit(1)

    if once and keys:
        async def _keys():
            generated = await queue_watcher.sweep_once(
                projects=projects, status_name=status_name, dry_run=dry_run,
                max_per_cycle=max_per_sweep, keys=keys,
            )
            intake = await auto_intake.sweep(projects=projects, dry_run=dry_run, keys=keys)
            return generated, intake

        result, intake = asyncio.run(_keys())
        _render(result, quiet=quiet)
        for line in intake.log_lines():
            print(line)
        return

    if once and not active:
        # launchd still fires every five minutes; this is the cheap exit.
        # Quiet keeps the log to its timestamp header overnight.
        if not quiet:
            console.print(
                f"[dim]Outside active hours ({watch_schedule.describe()}) — "
                "nothing swept. Pass --anytime to sweep now.[/dim]"
            )
        return

    if once:
        # launchd runs exactly this path every five minutes, so the token
        # check has to live here too — it is what the watcher actually is in
        # production. check_tokens_if_due reads its clock from disk, so this
        # costs a file read on the sweeps where nothing is due.
        asyncio.run(queue_watcher.check_tokens_if_due())
        async def _both():
            # One event loop for both: the Mongo client binds to the loop that
            # first used it, and a second asyncio.run would hand it a new one.
            generated = await queue_watcher.sweep_once(
                projects=projects,
                status_name=status_name,
                dry_run=dry_run,
                max_per_cycle=max_per_sweep,
            )
            # n31: move ready tickets into testing before the auto-post
            # sweep reads that status. Off unless WATCH_AUTO_INTAKE_ENABLED;
            # a dry run previews it either way. Never raises.
            for line in (await auto_intake.sweep(projects=projects, dry_run=dry_run)).log_lines():
                if line != f"auto-intake skipped {auto_intake.SKIP_DISABLED}":
                    print(line)
            posted = await queue_watcher.sweep_auto_post(
                projects=projects, dry_run=dry_run
            )
            # n16: Swarm send-lease settling, thread follow-up and auto-send.
            # Its trouble never fails the plan sweep; it prints what changed.
            for line in await queue_watcher.sweep_swarm(dry_run=dry_run):
                print(line)
            # n51: announce intaken runs that tested nothing to the In
            # Testing lead's T3 thread (once each). Off unless
            # WATCH_GAP_READY_ENABLED; never writes Jira or Slack.
            for line in await queue_watcher.sweep_gap_ready(dry_run=dry_run):
                print(line)
            # p3: one fresh run for a ticket whose watcher run closed as a
            # fail and that came back to testing since (trigger
            # retest_reentry). On with UAT_AUTO_QUEUE unless
            # UAT_RETEST_REENTRY_ENABLED=false; never writes Jira or Slack.
            for line in await queue_watcher.sweep_retest_reentry(dry_run=dry_run):
                print(line)
            # p3: re-queue a sweep run that closed on a wrong build once the
            # build landed (trigger auto_rebuild). On with UAT_AUTO_QUEUE
            # unless UAT_AUTO_REBUILD_ENABLED=false; never writes Jira or Slack.
            for line in await queue_watcher.sweep_auto_rebuild(dry_run=dry_run):
                print(line)
            # A dry run shows what a sweep would do; it says nothing about
            # whether the launchd job is alive, so it leaves no heartbeat.
            if not dry_run:
                await queue_watcher.record_heartbeat(
                    generated, posted,
                    interval_seconds=interval or settings.watch_interval_seconds,
                )
            return generated, posted

        result, posted = asyncio.run(_both())
        _render(result, quiet=quiet)
        _render_auto_post(posted, quiet=quiet)
        # A queue we couldn't read is a failed sweep — exit non-zero so a
        # cron/launchd wrapper notices instead of logging a silent success.
        if result.queue_error or posted.queue_error:
            raise typer.Exit(1)
        return

    every = interval or settings.watch_interval_seconds
    if not quiet:
        console.print(f"[dim]Sweeping every {every}s. Ctrl-C to stop.[/dim]\n")

    try:
        asyncio.run(
            queue_watcher.watch(
                projects=projects,
                status_name=status_name,
                interval_seconds=every,
                dry_run=dry_run,
                on_result=lambda r: _render(r, quiet=quiet),
                on_auto_post=lambda r: _render_auto_post(r, quiet=quiet),
            )
        )
    except KeyboardInterrupt:
        if not quiet:
            console.print("\n[dim]Stopped.[/dim]")
