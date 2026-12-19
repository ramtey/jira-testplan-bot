"""authz-check: the n38 "authz pair" check on integ read routes.

All the guardrails live in ``src/app/authz_check.py``; this file wires them up.
``--preflight`` lists what setup is missing (``src/app/authz_setup.py``),
``--dry-run`` prints every planned request and the approval token, and
``--sample-report`` renders what a run records. None of the three sends anything.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import typer
from typing_extensions import Annotated

from ...app import authz_check as ac

EXIT_PASS, EXIT_FINDING, EXIT_REFUSED, EXIT_STOPPED, EXIT_UNSURE = 0, 1, 2, 3, 4


def _protected(path: Optional[str]) -> list[dict]:
    from ...app import account_guard

    try:
        return account_guard.load_accounts(path)
    except account_guard.GuardConfigError as e:
        raise ac.Refused(f"the protected-accounts file is unreadable ({e}); the shared-account guard cannot run")


async def _run_exists(run_id: int) -> bool:
    from ...app.db.mongo import get_db

    return await get_db()["uat_runs"].count_documents({"_id": run_id}, limit=1) > 0


async def _record(run_id: int, record: dict) -> bool:
    from ...app.db.mongo import get_db

    return await ac.record_on_run(get_db(), run_id, record)


def authz_check(
    route: Annotated[Optional[list[str]], typer.Option("--route", help="Only this route id (repeatable).")] = None,
    product: Annotated[Optional[str], typer.Option("--product", help="Only this product's routes.")] = None,
    run_id: Annotated[Optional[int], typer.Option("--run-id", help="Record the result on this UAT run (else a standalone report only).")] = None,
    go: Annotated[Optional[str], typer.Option("--go", help="Ram's approval token for this exact route set, today (the dry run prints it).")] = None,
    heads_up_sent: Annotated[bool, typer.Option("--heads-up-sent", help="Ram confirmed the owners were told before the first run.")] = False,
    local_base_url: Annotated[Optional[str], typer.Option("--local-base-url", help="Loopback mock server only (http://127.0.0.1:<port>); uses mock tokens.")] = None,
    targets_file: Annotated[Optional[str], typer.Option("--targets-file", help="Default: AUTHZ_TARGETS_FILE or ~/.config/jira-testplan-bot/authz_targets.yaml.")] = None,
    protected_accounts_file: Annotated[Optional[str], typer.Option("--protected-accounts-file", help="Default: the n35 protected-accounts file from settings.")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print every planned request and the go token; send nothing.")] = False,
    preflight: Annotated[bool, typer.Option("--preflight", help="List what setup is missing, with the command that fixes each; send nothing.")] = False,
    check_tokens: Annotated[bool, typer.Option("--check-tokens", help="With --preflight: also decode the stored tokens locally (issuer, expiry, not protected, A != B). Never printed; no network.")] = False,
    sample_report: Annotated[bool, typer.Option("--sample-report", help="With --dry-run: also print the report and UAT-run record a run would write, from made-up observations.")] = False,
):
    """
    For each integ read route: account B reads its own object (control), account
    A reads B's object (must be denied), and an anonymous call (must be denied).
    Reads only, one request per route per role, integ hosts only.

    Exit codes: 0 every route passed; 1 a finding (A or anonymous read B's
    object: a private draft is written, never posted); 2 refused by a guardrail;
    3 stopped by the kill switch; 4 inconclusive or needs review.

    Examples:
        testplan authz-check --preflight
        testplan authz-check --dry-run --sample-report
        testplan authz-check --go go-authz-1a2b3c4d5e-5r-20261218 --heads-up-sent --run-id 812
        testplan authz-check --local-base-url http://127.0.0.1:8766 --targets-file securitytests/authz_targets.example.yaml
    """
    started = datetime.now(timezone.utc)
    secrets: list[str] = []

    def say(line: str = "") -> None:
        typer.echo(ac.scrub(line, secrets))

    if preflight:
        from ...app import authz_setup

        items = authz_setup.preflight(ac.targets_path(targets_file), protected_accounts_file,
                                      check_tokens=check_tokens)
        for line in authz_setup.render(items):
            say(line)
        raise typer.Exit(EXIT_REFUSED if any(i.status == "gap" for i in items) else EXIT_PASS)

    try:
        config = ac.load_targets(ac.targets_path(targets_file))
        plan = ac.build_plan(config, only=route, product=product, local_base_url=local_base_url, preview=dry_run)
    except ac.Refused as e:
        say(f"REFUSED: {e}")
        raise typer.Exit(EXIT_REFUSED)
    today = ac.pt_today(started)
    stop = ac.stop_file(config)

    if dry_run:
        for line in ac.dry_run_lines(config, plan, today, stop):
            say(line)
        if sample_report:
            sample = ac.sample_summary(config, plan, now=started)
            say("")
            say("--- sample report.md (made-up observations; nothing was sent) ---")
            say(ac.report_md(sample).rstrip())
            say("")
            say("--- sample record on the UAT run (security_exploratory, with --run-id) ---")
            record = ac.run_record(sample, {"report": "<evidence dir>/<UTC time>/report.md", "drafts": []})
            say(json.dumps({k: v for k, v in record.items() if k != "routes"}))
            for r in record["routes"]:
                say("  " + json.dumps(r))
        return

    preflight: list[str] = []
    try:
        if stop.exists():
            raise ac.Refused(f"kill switch is on ({stop} exists); remove it to allow runs")
        preflight.append(f"kill switch off ({stop} absent)")
        if not plan.local:
            if go != plan.go_token(today):
                raise ac.Refused(f"--go must be Ram's approval token for this route set today: {plan.go_token(today)}")
            preflight.append(f"approved: {go}")
            if not heads_up_sent:
                raise ac.Refused("pass --heads-up-sent once Ram has told the owners (the first run needs it)")
            preflight.append("heads-up confirmed by Ram")
        protected = _protected(protected_accounts_file)
        preflight.append(f"protected accounts loaded: {len(protected)}")
        tokens, lines = ac.resolve_tokens(config, plan, protected)
        secrets.extend(t for pair in tokens.values() for t in pair.values())
        preflight += lines
        if run_id is not None and not asyncio.run(_run_exists(run_id)):
            raise ac.Refused(f"UAT run {run_id} does not exist")
    except ac.Refused as e:
        say(f"REFUSED: {e}")
        raise typer.Exit(EXIT_REFUSED)

    allow = set() if plan.local else ac.allowed_hosts(config)
    client = ac.make_client()
    try:
        results = ac.probe(plan, tokens, client=client, allow_list=allow, stop=stop, log=say)
    except ac.Refused as e:
        say(f"REFUSED: {e}")
        raise typer.Exit(EXIT_REFUSED)
    finally:
        client.close()
    verdicts = [ac.judge(r, results[r.id]) for r in plan.routes]
    ended = datetime.now(timezone.utc)
    summary = ac.summarize(plan, verdicts, started=started, ended=ended, approval=None if plan.local else go,
                           preflight=preflight, secrets=secrets)
    run_dir = ac.evidence_dir(config) / started.strftime("%Y%m%dT%H%M%SZ")
    paths = ac.write_outputs(config, summary, run_dir, secrets)

    say(f"Outcome: {summary['outcome']}")
    for v in summary["routes"]:
        c = v["calls"]
        say(f"  {v['route']}: {v['outcome']} (B own {ac._status(c['b_own'])}, A cross {ac._status(c['a_cross'])}, "
            f"anon {ac._status(c['anon'])})")
    say(f"Report: {paths['report']}")
    for d in paths["drafts"]:
        say(f"Private finding draft for Ram (not filed, not posted): {d}")
    if run_id is not None:
        ok = asyncio.run(_record(run_id, ac.run_record(summary, paths)))
        say(f"Recorded on UAT run {run_id}." if ok else f"Could not record on UAT run {run_id}; the report above stands.")
    else:
        say("No --run-id: standalone report only.")

    code = {"pass": EXIT_PASS, "finding": EXIT_FINDING, "stopped": EXIT_STOPPED}.get(summary["outcome"], EXIT_UNSURE)
    raise typer.Exit(code)
