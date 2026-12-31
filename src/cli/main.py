"""Main CLI entry point for testplan command."""

import typer
from rich.console import Console
from typing_extensions import Annotated

from . import commands

# Create the main Typer app
app = typer.Typer(
    name="testplan",
    help="Generate structured QA test plans from Jira tickets using AI",
    no_args_is_help=True,
    add_completion=False,
    # A crash must never print local variables: they include the loaded
    # settings (database URI, API keys) on any command that reads them.
    pretty_exceptions_show_locals=False,
)

# Global console for rich output
console = Console()


# Add version callback
def version_callback(value: bool):
    """Show version and exit."""
    if value:
        console.print("[bold blue]testplan[/bold blue] version [green]0.1.0[/green]")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            "-v",
            help="Show version and exit",
            callback=version_callback,
            is_eager=True,
        ),
    ] = False,
):
    """
    Generate structured QA test plans from Jira tickets.

    Uses ticket details, development activity (commits, PRs), code changes,
    and repository context to automatically generate comprehensive test plans.
    """
    pass


# Register command groups
app.add_typer(commands.config_app, name="config", help="Manage configuration")
app.command(name="setup")(commands.setup)
app.command(name="health")(commands.health)
app.command(name="fetch")(commands.fetch)
app.command(name="generate")(commands.generate)
app.command(name="watch")(commands.watch)
app.command(name="auto-post")(commands.auto_post_status)
app.command(name="auto-intake")(commands.auto_intake_cmd)
app.command(name="gap-ready")(commands.gap_ready_cmd)
app.command(name="timings")(commands.timings)
app.command(name="uat-run")(commands.uat_run)
app.command(name="uat-dispatch")(commands.uat_dispatch)
app.command(name="uat-android-check")(commands.uat_android_check)
app.command(name="uat-gap")(commands.uat_gap_cmd)
app.command(name="uat-signoff")(commands.uat_signoff_cmd)
app.command(name="sentry-check")(commands.sentry_check_cmd)
app.command(name="uat-preflight")(commands.uat_preflight)
app.command(name="escaped-bugs")(commands.escaped_bugs)
app.command(name="quality-scorecard")(commands.quality_scorecard)
app.command(name="swarm-fix-brief")(commands.swarm_fix_brief_cmd)
app.command(name="swarm-radar")(commands.swarm_radar)
app.command(name="mission-control")(commands.mission_control)
app.command(name="load-check")(commands.load_check)
app.command(name="authz-check")(commands.authz_check)
app.command(name="api-check")(commands.api_check)
app.command(name="qa-fixtures-check")(commands.qa_fixtures_check)
app.command(name="qa-cleanup")(commands.qa_cleanup_cmd)
app.add_typer(commands.authz_setup_app, name="authz-setup")
app.add_typer(commands.smoke_flakes_app, name="smoke-flakes", help="Recurring smoke-test failures and known flakes")


if __name__ == "__main__":
    app()
