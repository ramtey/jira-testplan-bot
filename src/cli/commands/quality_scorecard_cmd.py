"""quality-scorecard command (n69): a monthly quality scorecard, headless.

Escaped bugs, QA bounce / fail-back rate, UAT automation and shared-env
friction, and CI / smoke stability, each bucketed by Pacific calendar month.
Read-only against Mongo, Jira and GitHub; writes only the report file.

    testplan quality-scorecard                          # last 3 months, Markdown to stdout
    testplan quality-scorecard --since 2026-10-01 --until 2026-12-28 \\
        --format json --out ~/scorecard.json \\
        --workflow "acme/web:smoke.yml" --workflow "acme/app:smoke-daily.yml|dispatch only"
    testplan quality-scorecard --no-github --no-jira    # local Mongo only
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from typing_extensions import Annotated

from ...app.quality_scorecard import DEFAULT_BOUNCE_FROM, DEFAULT_BOUNCE_TO

console = Console(stderr=True)


def _date(value: str | None, flag: str):
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise typer.BadParameter(f"{flag} {value!r} is not a YYYY-MM-DD date")


def quality_scorecard(
    months: Annotated[int, typer.Option("--months", help="Calendar months ending with the current month (PT)")] = 3,
    since: Annotated[Optional[str], typer.Option("--since", help="First day, YYYY-MM-DD (PT); needs --until")] = None,
    until: Annotated[Optional[str], typer.Option("--until", help="Last day, YYYY-MM-DD (PT), inclusive")] = None,
    fmt: Annotated[str, typer.Option("--format", help="markdown or json")] = "markdown",
    out: Annotated[Optional[str], typer.Option("--out", "-o", help="Write the report here instead of stdout")] = None,
    project: Annotated[str, typer.Option("--project", "-p", help="Jira project key")] = "SK",
    jira: Annotated[bool, typer.Option("--jira/--no-jira", help="Read Jira (bug counts, bounces)")] = True,
    github: Annotated[bool, typer.Option("--github/--no-github", help="Read GitHub Actions smoke runs")] = True,
    workflow: Annotated[Optional[list[str]], typer.Option(
        "--workflow", help='Smoke workflow "owner/repo:file.yml[|note]" (repeatable). '
                           "Default: settings.quality_scorecard_workflows")] = None,
    testing_status: Annotated[str, typer.Option("--testing-status")] = "In Testing",
    bounce_from: Annotated[str, typer.Option("--bounce-from", help="Comma-separated")] = ",".join(DEFAULT_BOUNCE_FROM),
    bounce_to: Annotated[str, typer.Option("--bounce-to", help="Comma-separated")] = ",".join(DEFAULT_BOUNCE_TO),
    min_github_remaining: Annotated[int, typer.Option(
        "--min-github-remaining", help="Skip GitHub when the shared token has fewer core calls left")] = 500,
    max_github_pages: Annotated[int, typer.Option("--max-github-pages", help="Per workflow, 100 runs a page")] = 5,
    max_jira_changelogs: Annotated[int, typer.Option("--max-jira-changelogs")] = 200,
):
    """Monthly quality scorecard: escaped bugs, bounce rate, UAT automation, CI smoke stability."""
    from ...app import quality_scorecard as qs
    from ...app.db.mongo import get_db
    from ...app.services import quality_scorecard as svc

    if fmt not in ("markdown", "json"):
        raise typer.BadParameter("--format must be markdown or json")
    start, end = _date(since, "--since"), _date(until, "--until")
    if bool(start) != bool(end):
        raise typer.BadParameter("--since and --until go together")
    try:
        window = qs.window_for_dates(start, end) if start else qs.window_for_months(months, datetime.now(timezone.utc))
        workflows = [qs.parse_workflow(w) for w in workflow] if workflow else None
    except ValueError as e:
        raise typer.BadParameter(str(e))

    card = asyncio.run(svc.build(
        db=get_db(), window=window, project=project.upper(), use_jira=jira, use_github=github,
        workflows=workflows, testing_status=testing_status,
        bounce_from=[s.strip() for s in bounce_from.split(",") if s.strip()],
        bounce_to=[s.strip() for s in bounce_to.split(",") if s.strip()],
        min_github_remaining=min_github_remaining, max_github_pages=max_github_pages,
        max_jira_changelogs=max_jira_changelogs))
    text = json.dumps(card, indent=1, default=str) + "\n" if fmt == "json" else qs.to_markdown(card, window)
    if out:
        path = Path(os.path.expanduser(out))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        console.print(f"Wrote {path} ({window.first_day} to {window.last_day}, "
                      f"{len(window.months)} month(s), {len(card['notes'])} note(s))")
        for k, v in card["meta"]["sources"].items():
            console.print(f"  {k}: {v}")
    else:
        typer.echo(text)
