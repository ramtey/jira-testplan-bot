"""qa-fixtures-check and qa-cleanup (n75): the shared QA fixture pack.

    testplan qa-fixtures-check                      # every fixture, one line each
    testplan qa-fixtures-check --json               # machine-readable, same exit code
    testplan qa-fixtures-check --fixture mcp-auth-creds

    testplan qa-cleanup                             # dry-run: what would be deleted
    testplan qa-cleanup --from dump.json            # add a read tool's saved answer
    testplan qa-cleanup --apply --go go-cleanup-…   # Ram's approved set only

qa-fixtures-check is read-only (Vault check/caps/list, HTTP GET). Exit 0 every
fixture present, 4 something missing, 3 nothing missing but something unknown,
2 usage. qa-cleanup exits 0 when every source was read, 3 when one was not,
5 when --apply was refused, 2 on usage.
"""

from __future__ import annotations

import json
from typing import Optional

import typer
from rich.console import Console
from rich.markup import escape
from typing_extensions import Annotated

from ...app import qa_cleanup, qa_fixtures

console = Console()
MARK = {"present": "[green]✓ present[/green]", "missing": "[red]✗ missing[/red]",
        "unknown": "[yellow]? unknown[/yellow]"}


def qa_fixtures_check(
    fixture: Annotated[Optional[list[str]], typer.Option(
        "--fixture", "-f", help=f"Check only this fixture (repeatable): {', '.join(qa_fixtures.FIXTURES)}")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON instead of lines")] = False,
):
    """Report each shared QA fixture as present / missing / unknown. Read-only."""
    try:
        report = qa_fixtures.check_all(fixture or None)
    except ValueError as e:
        console.print(f"[red]✗[/red] {escape(str(e))}")
        raise typer.Exit(qa_fixtures.EXIT_USAGE)
    if as_json:
        print(json.dumps(report, indent=2))
        raise typer.Exit(report["exit_code"])
    console.print(f"[dim]{escape(report['vault'])}[/dim]")
    for f in report["fixtures"]:
        console.print(f"{MARK[f['state']]}  [bold]{escape(f['id'])}[/bold] — {escape(f['title'])}")
        console.print(f"    {escape(f['reason'])}")
        for d in f["details"]:
            console.print(f"    [dim]· {escape(d)}[/dim]")
    s = report["summary"]
    console.print(f"\n{s['present']} present · {s['missing']} missing · {s['unknown']} unknown "
                  f"(exit {report['exit_code']})")
    raise typer.Exit(report["exit_code"])


def qa_cleanup_cmd(
    dumps: Annotated[Optional[list[str]], typer.Option(
        "--from", help="A JSON dump of records or of a read tool's answer (repeatable)")] = None,
    do_apply: Annotated[bool, typer.Option("--apply", help="Delete the approved set (needs --go)")] = False,
    go: Annotated[Optional[str], typer.Option("--go", help="The go token today's dry-run printed")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON instead of lines")] = False,
):
    """List throwaway test records (dry-run). --apply --go deletes only the approved set."""
    if do_apply and not go:
        console.print("[red]✗[/red] --apply needs --go <token> from today's dry-run, approved by Ram")
        raise typer.Exit(qa_cleanup.EXIT_USAGE)
    report = qa_cleanup.inventory(dumps or [])
    partial = any(not s["ok"] for s in report["sources"])
    if not do_apply:
        path = qa_cleanup.save_state(report)
    if as_json and not do_apply:
        print(json.dumps(report, indent=2))
        raise typer.Exit(qa_cleanup.EXIT_PARTIAL if partial or not report["sources"] else qa_cleanup.EXIT_OK)
    if not report["sources"]:
        console.print("[yellow]–[/yellow] no source configured: pass --from <dump.json> or set QA_CLEANUP_MCP_*")
    for s in report["sources"]:
        mark = "[green]✓[/green]" if s["ok"] else "[yellow]?[/yellow]"
        console.print(f"{mark} {escape(s['name'])}: " + (f"{s['count']} record(s)" if s["ok"]
                                                          else f"not read ({escape(s['reason'])})"))
    eligible = [m for m in report["matches"] if m["eligible"]]
    console.print(f"\n{len(report['matches'])} name match(es), {len(eligible)} old enough to delete "
                  f"(≥ {report['min_age_hours']} h):")
    for m in report["matches"]:
        mark = "[red]would delete[/red]" if m["eligible"] else "[dim]keep[/dim]"
        console.print(f"  {mark} {escape(m['product'])}:{escape(m['kind'])} {escape(m['id'])} "
                      f"“{escape(m['name'])}” — {escape(m['why'])}; {escape(m['delete_via'])}")
    if not do_apply:
        console.print(f"\n[bold]Dry-run[/bold]: nothing deleted. Listing saved to {escape(str(path))}.")
        if report["go"]:
            console.print(f"To delete the {report['go'].split('-')[3]} record(s) with a route, Ram approves and runs:\n"
                          f"  testplan qa-cleanup --apply --go {report['go']}")
        if partial:
            console.print("[yellow]A source was not read: this listing is incomplete, not proof of a clean account.[/yellow]")
        raise typer.Exit(qa_cleanup.EXIT_PARTIAL if partial or not report["sources"] else qa_cleanup.EXIT_OK)
    result = qa_cleanup.apply(report, go or "")
    if result["refused"]:
        console.print(f"[red]✗ refused[/red]: {escape(result['refused'])}")
        raise typer.Exit(qa_cleanup.EXIT_REFUSED)
    for d in result["deleted"]:
        console.print(f"[green]deleted[/green] {escape(d['id'])} “{escape(d['name'])}”")
    for d in result["failed"]:
        console.print(f"[red]not deleted[/red] {escape(d['id'])} “{escape(d['name'])}”: {escape(d['why'])}")
    raise typer.Exit(qa_cleanup.EXIT_PARTIAL if result["failed"] else qa_cleanup.EXIT_OK)
