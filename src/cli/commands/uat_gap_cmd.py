"""uat-gap and uat-signoff: one QA pipeline around the automatic UAT run (n34).

``uat-gap KEY`` lists what the ticket's run left uncovered, so a hand worker
tests only those cases (and records onto the same run through
``POST /uat-runs/{id}/gap/results``). ``uat-signoff KEY --outcome pass``
closes the run awaiting review when the ticket is signed off, so the sign-off
counts as the run's review. Both talk to the store directly, like
``auto-intake``: they work whether or not the backend has been restarted.
"""

from __future__ import annotations

import asyncio
import json
from typing import Optional

import typer
from typing_extensions import Annotated

from ..cli_config import config_manager
from .watch_cmd import _apply_config_env


def _setup() -> None:
    if not config_manager.is_configured():
        typer.echo("Configuration incomplete. Run `testplan config show`.", err=True)
        raise typer.Exit(1)
    _apply_config_env()


def uat_gap_cmd(
    ticket_key: Annotated[str, typer.Argument(help="Ticket key, e.g. SK-1234")],
    run_id: Annotated[Optional[int], typer.Option("--run", help="A specific run id instead of the ticket's run awaiting review.")] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print the full gap payload (case steps included).")] = False,
    preflight: Annotated[bool, typer.Option(
        "--preflight", help="Also check the Vault npe token (and caps on any Vault path the open cases "
                            "name) and count the cases that need a simulator, a card host or Sentry. "
                            "Read-only; never logs in.")] = False,
    vault_path: Annotated[Optional[list[str]], typer.Option(
        "--vault-path", help="A Vault KV path <mount>/<path> to check caps on (with --preflight); "
                             "repeatable.")] = None,
):
    """
    List the cases the ticket's UAT run left uncovered. Read-only.

    Each open case is labelled with what a runner needs beyond a browser and
    the APIs: needs-sim, needs-card-host, needs-vault-caps, needs-sentry.

    Exit codes: 0 the run awaits review and has cases a worker can test;
    3 nothing for a worker (no gap, or only cases a worker cannot clear);
    5 the run is not awaiting review (gap closed); 6 no run for the ticket.

    Examples:
        testplan uat-gap SK-3268
        testplan uat-gap SK-3268 --preflight
        testplan uat-gap SK-3023 --preflight --vault-path mobile/pipelines/ios-client
        testplan uat-gap SK-3268 --run 235 --json
    """
    from ...app import preflight as preflight_mod

    bad = [p for p in vault_path or [] if not preflight_mod.valid_vault_path(p)]
    if bad:
        typer.echo(f"--vault-path must be <mount>/<path> (letters, digits, . _ - and /): {bad[0]!r}",
                   err=True)
        raise typer.Exit(2)
    _setup()
    from ...app.db.mongo import get_db
    from ...app.repositories import uat_run_repository
    from ...app.services import uat_gap

    async def go():
        db = get_db()
        if run_id is not None:
            run = await uat_run_repository.get(db, run_id)
            if run is not None and ticket_key.upper() not in (run.ticket_key, *run.covered_keys):
                typer.echo(f"run {run_id} is on {run.ticket_key}, not {ticket_key.upper()}", err=True)
                raise typer.Exit(6)
        else:
            run = await uat_gap.run_for_gap(db, ticket_key)
        if run is None:
            return None
        return await uat_gap.gap(db, run, ticket_key=ticket_key)

    out = asyncio.run(go())
    if out is None:
        typer.echo(f"NO RUN: no UAT run for {ticket_key.upper()}", err=True)
        raise typer.Exit(6)
    if preflight:
        out["preflight"] = preflight_mod.run(out, vault_paths=list(vault_path or []))
    if as_json:
        print(json.dumps(out, indent=2, default=str))
    else:
        if out.get("group_member"):
            print(out["group_member"]["message"])
        c = out["counts"]
        print(f"run {out['run_id']} · {out['ticket_key']} · {out['status']} · plan v{out['plan_version']} "
              f"· passed {c.get('passed', 0)} failed {c.get('failed', 0)} not run {c.get('not_run', 0)} "
              f"skipped {c.get('skipped', 0)}")
        print(f"covered {out['covered']}/{out['total_cases']}; worker can test "
              f"{len(out['worker_case_ids'])}; blocked {len(out['blocked_case_ids'])}")
        buckets = out.get("capability_buckets") or {}
        if out["worker_case_ids"]:
            print("by capability: " + " · ".join(f"{k} {len(v)}" for k, v in buckets.items())
                  + f"; a read-only worker can run {len(out.get('read_only_case_ids') or [])}")
        for g in out["gap"]:
            tag = "TEST " if g["worker_can_try"] else "SKIP "
            why = g["detail"] if g["worker_can_try"] else g["why_not"]
            if g.get("needs_build"):
                want = ", ".join(f"{f['repo']}@{f['commit'][:9]}" for f in g["needs_build"]["fix_commits"])
                why = f"with a build containing {want} (record with mark-gap.sh --build <sha>)"
            labels = f" [{', '.join(g['capabilities'])}]" if g.get("capabilities") else ""
            print(f"  {tag}[{g['id']}]{labels} {g['title']} — {g['code']}: {why}")
        if out.get("preflight"):
            print(out["preflight"]["line"])
    if not out["open"]:
        typer.echo(f"GAP CLOSED: run {out['run_id']} is {out['status']}; gap results go on a run "
                   "awaiting review", err=True)
        raise typer.Exit(5)
    if not out["worker_case_ids"]:
        typer.echo("NOTHING FOR A WORKER: every case is covered or blocked on something a worker "
                   "cannot clear", err=True)
        raise typer.Exit(3)


def uat_signoff_cmd(
    ticket_key: Annotated[str, typer.Argument(help="Ticket key, e.g. SK-1234")],
    outcome: Annotated[str, typer.Option("--outcome", help="pass or fail: what the sign-off did to the ticket.")],
    source: Annotated[str, typer.Option("--source", help="What signed it off; recorded on the review.")] = "pass-ticket",
    notes: Annotated[Optional[str], typer.Option("--notes", help="Recorded on the review.")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="List the runs it would close. Writes nothing.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Print the result as JSON.")] = False,
):
    """
    Close the ticket's UAT run awaiting review because the ticket was signed off.

    The review is recorded as approved by QA_ACTOR_EMAIL via --source, with the
    outcome; the run's agent results then count. Nothing is posted to Jira (the
    sign-off already did that), and the bot refuses to post that run later.
    Exit 0 when a run was closed (or would be), 3 when none was awaiting review.

    Examples:
        testplan uat-signoff SK-3268 --outcome pass --dry-run
        testplan uat-signoff SK-3268 --outcome fail
    """
    if outcome not in ("pass", "fail"):
        typer.echo("--outcome must be pass or fail", err=True)
        raise typer.Exit(2)
    _setup()
    from ...app.db.mongo import get_db
    from ...app.services import uat_gap

    out = asyncio.run(uat_gap.close_for_signoff(
        get_db(), ticket_key=ticket_key, outcome=outcome, source=source, notes=notes,
        dry_run=dry_run))
    if as_json:
        print(json.dumps(out, indent=2, default=str))
    else:
        verb = "would close" if dry_run else "closed"
        who = out["reviewer"].get("email") or "the app's person (QA_ACTOR_EMAIL unset)"
        for r in out["closed"]:
            c = r["counts"]
            print(f"{verb} run {r['run_id']} on {r['ticket_key']} as reviewed by {who} via "
                  f"{out['source']} ({outcome}); passed {c.get('passed', 0)} failed {c.get('failed', 0)} "
                  f"not run {c.get('not_run', 0)}" + ("" if r["plan_live"] else "; its plan is no longer live"))
        for r in out["left_active"]:
            print(f"left alone: run {r['run_id']} is {r['status']}")
    if not out["closed"]:
        typer.echo(f"NO RUN AWAITING REVIEW on {out['ticket_key']}; nothing closed", err=True)
        raise typer.Exit(3)
