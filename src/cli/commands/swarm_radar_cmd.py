"""swarm-radar command (n81): open AI/Swarm PRs scored for QA routing.

Zero-LLM and read-only (GitHub GraphQL reads, capped). Prints a table, and
optionally writes the run as JSON and as one self-contained HTML page.

    scripts/wt-cli.sh testplan swarm-radar --days 7
    ... swarm-radar --author kszombathy-skyslope --author callmemorgan --days 2 \\
        --json --html ~/uat-walkthroughs/n81-swarm-pr-radar/radar.html

Exit: 0 complete · 1 partial (some reads failed; those rows say "not
checked") · 2 not checked (the search itself failed; no PR list at all).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table
from rich.text import Text
from typing_extensions import Annotated

console = Console()

_RISK_STYLE = {"HIGH": "bold red", "MED": "yellow", "LOW": "green", "UNKNOWN": "magenta"}


def _default_orgs() -> list[str]:
    from ...app.pr_links import github_orgs

    return sorted(github_orgs())


def _table(result: dict) -> Table:
    from ...app.services import swarm_radar as svc

    t = Table(show_lines=False, header_style="bold", expand=False)
    for col in ("Risk", "Routing", "PR", "Author", "CI", "Proof", "Overlap", "Why"):
        t.add_column(col, overflow="fold")
    for pr in svc.sorted_prs(result):
        tier = pr["risk"]["tier"]
        title = pr["title"] if len(pr["title"]) <= 60 else pr["title"][:59] + "…"
        pr_cell = Text(f"{pr['repo']}#{pr['number']}\n{title}")
        if svc._safe_url(pr["url"]):
            pr_cell.stylize(f"link {pr['url']}", 0, len(f"{pr['repo']}#{pr['number']}"))
        if pr.get("checked"):
            ci = pr["ci"]["state"]
            proof = pr["proof"]["level"]
            ov = str(len(pr["overlap"]["with"])) if pr["overlap"]["checked"] else "not checked"
        else:
            ci = proof = ov = "not checked"
        why = "; ".join(pr["routing"]["reasons"])[:160]
        # Text cells: PR titles are untrusted and must not be read as markup.
        t.add_row(Text(tier, style=_RISK_STYLE.get(tier, "")), Text(pr["routing"]["route"]), pr_cell,
                  Text(pr["author"]), Text(ci), Text(proof), Text(ov), Text(why))
    return t


def _write(path_opt: str, default_name: str, content: str) -> str:
    p = Path(os.path.expanduser(path_opt))
    if p.is_dir() or path_opt.endswith("/"):
        p.mkdir(parents=True, exist_ok=True)
        p = p / default_name
    else:
        p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return str(p)


def swarm_radar(
    org: Annotated[Optional[list[str]], typer.Option(
        "--org", help="GitHub org to search (repeatable). Default: GITHUB_ORGS / the bot's configured orgs")] = None,
    days: Annotated[int, typer.Option("--days", help="Open PRs updated in the last N days")] = 7,
    author: Annotated[Optional[list[str]], typer.Option(
        "--author", help="Only PRs by this login (repeatable). Their PRs count as targets even "
                         "without an AI signal; bots as name\\[bot]")] = None,
    repo: Annotated[Optional[list[str]], typer.Option(
        "--repo", help="Only this repo, owner/name or name (repeatable)")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print the run as JSON instead of the table")] = False,
    json_out: Annotated[Optional[str], typer.Option("--json-out", help="Also write the JSON to this file")] = None,
    html_out: Annotated[Optional[str], typer.Option("--html", help="Write the HTML dashboard to this file")] = None,
    limit: Annotated[int, typer.Option("--limit", help="Most detected PRs to score in detail")] = 50,
    any_ai: Annotated[bool, typer.Option(
        "--any-ai", help="Also target PRs whose only signal is a generic agent disclosure "
                         "(\"Claude ... posting on behalf of\"); most of the org's PRs carry one")] = False,
    max_calls: Annotated[int, typer.Option("--max-calls", help="GraphQL call cap (shared token)")] = 40,
    min_remaining: Annotated[int, typer.Option(
        "--min-remaining", help="Stop reading when the shared token has fewer GraphQL points left")] = 300,
):
    """Open AI/Swarm PRs with risk tier, CI/review state, test proof, overlap and QA routing."""
    from ...app.config import settings
    from ...app.services import swarm_radar as svc

    params = svc.RadarParams(orgs=list(org or _default_orgs()), days=days, authors=list(author or []),
                             repos=list(repo or []), limit=limit, max_calls=max_calls, min_remaining=min_remaining,
                             any_ai=any_ai)
    result = svc.run(params, token=settings.github_token)
    stamp = result["generated_at"][:10]
    written = []
    if html_out:
        written.append(_write(html_out, f"radar-{stamp}.html", svc.render_html(result)))
    if json_out:
        written.append(_write(json_out, f"radar-{stamp}.json", json.dumps(result, indent=2)))
    if as_json:
        typer.echo(json.dumps(result, indent=2))
    else:
        console.print(Text(svc.headline(result), style="bold"))
        if result["status"] != "not_checked":
            s = result["summary"]
            console.print(Text("routing: " + " · ".join(f"{k} {v}" for k, v in s["routing"].items() if v)))
            console.print(Text("repos: " + ", ".join(f"{k} {v}" for k, v in s["repos"].items())))
            if result["prs"]:
                console.print(_table(result))
            for n in result["notes"]:
                console.print(Text(f"note: {n}", style="yellow"))
        gh = result.get("github") or {}
        console.print(Text(f"GitHub GraphQL calls used: {gh.get('graphql_calls')} of {gh.get('max_calls')} "
                           f"({gh.get('points')} points; {gh.get('remaining')} left)"))
        for w in written:
            console.print(Text(f"wrote {w}"))
    if result["status"] == "not_checked":
        raise typer.Exit(2)
    if result["status"] == "partial":
        raise typer.Exit(1)
