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
    the APIs: needs-sim, needs-card-host, manual-only, needs-vault-caps,
    needs-sentry. A manual-only case (MANUAL) is a person's to run: it is not
    counted in "worker can test" or "a read-only worker can run".
    A needs-sentry case shows the read-only `testplan sentry-check` command
    for it, or who must get a Sentry token into Vault first.

    Exit codes: 0 the run awaits review and has cases a read-only gap worker
    can run (the set gap-ready announces);
    3 nothing for a worker (no gap, or only cases a worker cannot clear);
    4 open cases remain, but every one needs a simulator, a card host or a
    person (manual-only): nothing a read-only gap worker can run;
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
        pf_sentry = out["preflight"].get("sentry") or {}
        from ...app import sentry_check

        if pf_sentry.get("token_state") in sentry_check.OWNER_STATES:
            # Vault itself said there is no token (or no grant): every
            # needs-sentry case names who fixes it, so nobody waits silently.
            for g in out["gap"]:
                if g.get("sentry"):
                    g["sentry"] = {**g["sentry"], "ready": False, "note": pf_sentry["text"]}
    if as_json:
        print(json.dumps(out, indent=2, default=str))
    else:
        if out.get("group_member"):
            print(out["group_member"]["message"])
        c = out["counts"]
        print(f"run {out['run_id']} · {out['ticket_key']} · {out['status']} · plan v{out['plan_version']} "
              f"· passed {c.get('passed', 0)} failed {c.get('failed', 0)} not run {c.get('not_run', 0)} "
              f"skipped {c.get('skipped', 0)}")
        manual_ids = out.get("manual_case_ids") or []
        print(f"covered {out['covered']}/{out['total_cases']}; worker can test "
              f"{len(out['worker_case_ids'])}; manual {len(manual_ids)}; blocked {len(out['blocked_case_ids'])}")
        buckets = out.get("capability_buckets") or {}
        if out["worker_case_ids"] or manual_ids:
            print("by capability: " + " · ".join(f"{k} {len(v)}" for k, v in buckets.items())
                  + f"; a read-only worker can run {len(out.get('read_only_case_ids') or [])}")
        for g in out["gap"]:
            is_manual = g["worker_can_try"] and g["id"] in manual_ids
            tag = "MANUAL " if is_manual else "TEST " if g["worker_can_try"] else "SKIP "
            why = (f"a person runs it ({(g.get('capability_why') or {}).get('manual-only') or 'manual-only'}); "
                   f"last: {g['detail']}" if is_manual
                   else g["detail"] if g["worker_can_try"] else g["why_not"])
            if g.get("needs_build"):
                want = ", ".join(f"{f['repo']}@{f['commit'][:9]}" for f in g["needs_build"]["fix_commits"])
                why = f"with a build containing {want} (record with mark-gap.sh --build <sha>)"
            labels = f" [{', '.join(g['capabilities'])}]" if g.get("capabilities") else ""
            print(f"  {tag}[{g['id']}]{labels} {g['title']} — {g['code']}: {why}")
            hint = g.get("sentry")
            if hint and g["worker_can_try"] and not is_manual:
                print(f"        {hint['note']}" if hint.get("note") else f"        sentry: {hint['command']}")
                if hint.get("note"):
                    print(f"        (once it is set: {hint['command']})")
        if out.get("preflight"):
            print(out["preflight"]["line"])
    if not out["open"]:
        typer.echo(f"GAP CLOSED: run {out['run_id']} is {out['status']}; gap results go on a run "
                   "awaiting review", err=True)
        raise typer.Exit(5)
    # The same runnable set gap-ready announces (read_only_case_ids): a run
    # whose open cases all need a simulator, a card host or a person is not
    # "has cases a worker can test".
    if out.get("read_only_case_ids"):
        return
    if not out["worker_case_ids"] and not out.get("manual_case_ids"):
        typer.echo("NOTHING FOR A WORKER: every case is covered or blocked on something a worker "
                   "cannot clear", err=True)
        raise typer.Exit(3)
    from ...app.runner_capabilities import NOT_READ_ONLY

    needs = {k: len(v) for k, v in (out.get("capability_buckets") or {}).items() if k in NOT_READ_ONLY}
    typer.echo("NOTHING FOR A READ-ONLY WORKER: every open case needs "
               + (" · ".join(f"{k} {n}" for k, n in needs.items()) or "a simulator, a card host or a person"),
               err=True)
    raise typer.Exit(4)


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


def sentry_check_cmd(
    query: Annotated[Optional[str], typer.Option("--query", "-q", help="A Sentry issue search, e.g. a message: 'Age verification eligibility check timed out'. Sent as given (no default is:unresolved).")] = None,
    issue: Annotated[Optional[str], typer.Option("--issue", help="Count one issue's events instead (numeric id or short id, e.g. IOS-1A2).")] = None,
    project: Annotated[Optional[str], typer.Option("--project", "-p", help="Sentry project slug. Unset: all projects in SENTRY_ORG.")] = None,
    since: Annotated[str, typer.Option("--since", help="Window start: 2h, 90m, 7d, or an ISO time (no offset = this machine's local time).")] = "24h",
    until: Annotated[Optional[str], typer.Option("--until", help="Window end (same forms). Default: now.")] = None,
    environment: Annotated[Optional[str], typer.Option("--environment", "-e", help="Sentry environment, e.g. integ.")] = None,
    new_only: Annotated[bool, typer.Option("--new", help="Only issues first seen in the window (\"no new Sentry issue after X\").")] = False,
    control: Annotated[bool, typer.Option("--control", help="Also run one control search (any issue, no query filter, limit 5) in the same project and window, to show whether the project is ingesting at all. --query only. Never changes the exit code.")] = False,
    as_json: Annotated[bool, typer.Option("--json", help="Print the result as JSON.")] = False,
):
    """
    Answer a test case's Sentry question. Read-only: GET requests only.

    The Sentry token is read from Vault (SENTRY_VAULT_PATH via the
    UAT_PREFLIGHT_VAULT_SCRIPT wrapper, never a login), held in memory and
    sent only in a header; it is never printed or stored.

    Exit codes: 0 answered (found, or none found by a query that succeeded);
    4 unknown, not checked (Vault token expired or missing, no token at the
    path, Sentry 401/403/404/429/5xx, timeout): never read that as "none";
    2 bad arguments.

    --control adds one line (and a "control" object in --json): "N issue(s)
    seen in window" means the project is ingesting, so "none found" is a real
    no-match; "0 issues in window (ingestion unverified)"; or "not checked
    (<reason>)" when the control read failed (never read as 0). The exit code
    comes from the main search only, so it means the same with or without
    --control.

    Examples:
        testplan sentry-check --project ios-app --query 'Age verification eligibility check timed out' --since 2026-12-29T14:05
        testplan sentry-check --project ios-app --query 'is:unresolved' --new --since 2h
        testplan sentry-check --issue IOS-1A2 --since 2026-12-29T09:00-08:00
        testplan sentry-check --project ios-app --query 'Age verification eligibility check timed out' --since 2h --control
    """
    from ...app import sentry_check

    try:
        out = sentry_check.check(query=query, issue=issue, project=project, since=since, until=until,
                                 environment=environment, new_only=new_only,
                                 control=control)
    except ValueError as e:
        typer.echo(str(e), err=True)
        raise typer.Exit(2)
    if as_json:
        print(json.dumps(out, indent=2, default=str))
    else:
        print(out["line"])
        for i in out.get("issues") or []:
            print(f"  {i.get('short_id') or i.get('id')} · {i.get('title')} · first seen {i.get('first_seen')} "
                  f"· last seen {i.get('last_seen')} · {i.get('count')} event(s) · {i.get('permalink') or ''}".rstrip(" ·"))
        if out.get("control"):
            print(out["control"]["line"])
    if out["state"] == sentry_check.UNKNOWN:
        raise typer.Exit(4)
