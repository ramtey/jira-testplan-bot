"""smoke-flakes — recurring smoke-test failures, one line per repeat (n35).

Feed it the alert text; it never posts anywhere.

    # a pasted alert (or several, from a Slack MCP channel read) on stdin
    pbpaste | testplan smoke-flakes ingest --dump
    # one alert, with when it was posted
    testplan smoke-flakes ingest --text "$ALERT" --at 2026-12-15T23:05:52Z
    # JSONL: {"ts": "<slack ts or ISO>", "text": "...", "ref": "<permalink>"}
    testplan smoke-flakes ingest --jsonl alerts.jsonl
    # read the channel itself (needs SLACK_USER_TOKEN with channels:history)
    testplan smoke-flakes from-slack --channel C0123 --days 14
    testplan smoke-flakes top --days 14
    testplan smoke-flakes mark 2000c0dc --known --ticket SK-1234 --note "Sauce iPhone keyboard"

--dry-run (ingest, from-slack) reads the store and prints the lines without
writing anything.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from typing_extensions import Annotated

from ...app.services import smoke_flakes as svc

app = typer.Typer(help="Recurring smoke-test failures: signatures, repeats, known flakes", no_args_is_help=True)
console = Console()


def _when(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    except ValueError:
        pass
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise typer.BadParameter(f"{value!r} is neither a Slack ts nor an ISO time")
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _alerts_from(text: str | None, dump: bool, jsonl: Path | None, at: str | None,
                 ref: str | None) -> list[svc.Alert]:
    if jsonl:
        alerts = []
        for n, line in enumerate(jsonl.expanduser().read_text().splitlines(), 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                raise typer.BadParameter(f"{jsonl}:{n} is not JSON")
            ts = row.get("ts")
            alerts.append(svc.parse_alert(row.get("text") or "", at=_when(str(ts)) if ts else None,
                                          source_ref=row.get("ref") or (f"slack:{ts}" if ts else None)))
        return alerts
    body = text if text is not None else sys.stdin.read()
    if dump:
        return svc.parse_channel_dump(body)
    return [svc.parse_alert(body, at=_when(at), source_ref=ref)]


def _print(rows: list[dict], *, header: str) -> None:
    console.print(f"[bold]{header}[/bold]")
    if not rows:
        console.print("  (no failures in the input)")
    for r in rows:
        tag = "[dim](already stored)[/dim] " if r.get("duplicate") else ""
        console.print(f"  {r['signature']}  {tag}{r['title']}")
        console.print(f"      → {r['line']}")


def _run(coro):
    async def go():
        from ...app.db.mongo import get_db
        return await coro(get_db())
    return asyncio.run(go())


@app.command("ingest")
def ingest(
    text: Annotated[Optional[str], typer.Option("--text", help="One alert's text (default: stdin)")] = None,
    dump: Annotated[bool, typer.Option("--dump", help="Input is a Slack MCP channel read (many alerts, stamped)")] = False,
    jsonl: Annotated[Optional[Path], typer.Option("--jsonl", help="JSONL of {ts, text, ref}")] = None,
    at: Annotated[Optional[str], typer.Option("--at", help="When the alert was posted (ISO or Slack ts)")] = None,
    ref: Annotated[Optional[str], typer.Option("--ref", help="Slack permalink or ts, so a re-feed is not counted twice")] = None,
    source: Annotated[str, typer.Option("--source", help="Where the text came from")] = "cli",
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print the lines, write nothing")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
):
    """Record alert text and print one line per failure in it."""
    alerts = _alerts_from(text, dump, jsonl, at, ref)
    rows = _run(lambda db: svc.ingest(db, alerts, source=source, save=not dry_run))
    if as_json:
        console.print_json(json.dumps(rows))
        return
    passed = sum(a.passed for a in alerts)
    _print(rows, header=f"{len(alerts)} alert(s), {passed} passing, {len(rows)} failure(s)"
           + (" — dry run, nothing written" if dry_run else ""))


@app.command("from-slack")
def from_slack(
    channel: Annotated[str, typer.Option("--channel", help="Slack channel id of the alerts channel")],
    days: Annotated[int, typer.Option("--days")] = 14,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
):
    """Read the alerts channel (user token with channels:history) and ingest it."""
    from ...app.slack_client import read_channel_history

    oldest = (datetime.now(timezone.utc) - timedelta(days=days)).timestamp()
    messages, error = asyncio.run(read_channel_history(channel, oldest=oldest))
    if error and not messages:
        console.print(f"[red]✗[/red] {error}. Feed the text instead: "
                      "`testplan smoke-flakes ingest --dump` with a channel read on stdin.")
        raise typer.Exit(2)
    alerts = []
    for m in messages:
        body = m.get("text") or ""
        for att in m.get("attachments") or []:
            body += "\n" + (att.get("text") or att.get("fallback") or "")
        alerts.append(svc.parse_alert(body, at=_when(m.get("ts")), source_ref=f"slack:{channel}:{m.get('ts')}"))
    rows = _run(lambda db: svc.ingest(db, alerts, source="slack", save=not dry_run))
    _print(rows, header=f"{len(alerts)} message(s) since {days} days ago" + (f" (partial: {error})" if error else ""))


@app.command("top")
def top(
    days: Annotated[int, typer.Option("--days")] = 14,
    limit: Annotated[int, typer.Option("--limit")] = 20,
    known_only: Annotated[bool, typer.Option("--known", help="Only known flakes")] = False,
    as_json: Annotated[bool, typer.Option("--json")] = False,
):
    """The most-repeated failure signatures in the window."""
    rows = _run(lambda db: svc.top(db, days=days, limit=limit, known_only=known_only))
    if as_json:
        console.print_json(json.dumps(rows))
        return
    console.print(f"[bold]Top smoke failures, last {days} days[/bold]")
    if not rows:
        console.print("  (none stored)")
    for r in rows:
        console.print(f"  {r['in_window']:>3}×  {r['signature']}  {r['title']}")
        console.print(f"        → {r['line']}")


@app.command("mark")
def mark(
    signature: Annotated[str, typer.Argument(help="Signature (or a unique prefix of 4+)")],
    known: Annotated[Optional[bool], typer.Option("--known/--not-known", help="Your call; omit to clear it")] = None,
    ticket: Annotated[Optional[str], typer.Option("--ticket")] = None,
    note: Annotated[Optional[str], typer.Option("--note")] = None,
):
    """Mark a signature a known flake (or not), with a ticket and note."""
    row = _run(lambda db: svc.mark(db, signature, known=known, ticket=ticket, note=note))
    if not row:
        console.print(f"[red]✗[/red] no single signature matches {signature!r}")
        raise typer.Exit(1)
    console.print(f"{row['signature']}  {row['title']}\n  → {row['line']}")
