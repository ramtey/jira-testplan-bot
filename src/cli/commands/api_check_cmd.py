"""api-check: n39 read-only and "must be refused" checks on a partner API,
sent from inside a signed-in browser page.

The guardrails live in ``src/app/api_check.py`` and the executor
(``agents/qa-runner/scripts/api-check.cjs``); this file wires them up.
``--refresh-routes``, ``--preflight`` and ``--dry-run`` send nothing.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import typer
from typing_extensions import Annotated

from ...app import api_check as api
from ...app import authz_check as ac
from ...app.authz_check import Refused

EXIT_PASS, EXIT_FINDING, EXIT_REFUSED, EXIT_STOPPED, EXIT_UNSURE = 0, 1, 2, 3, 4


def _protected(path: Optional[str]) -> list[dict]:
    from ...app import account_guard

    try:
        return account_guard.load_accounts(path)
    except account_guard.GuardConfigError as e:
        raise Refused(f"the protected-accounts file is unreadable ({e}); the shared-account guard cannot run")


def _changed(files: Optional[list[str]], from_file: Optional[str]) -> Optional[list[str]]:
    if not files and not from_file:
        return None
    out = list(files or [])
    if from_file:
        out += [ln.strip() for ln in Path(from_file).expanduser().read_text().splitlines() if ln.strip()]
    return out


def refresh_routes(config: dict, *, from_openapi: Optional[str], from_source: Optional[str],
                   prefix: Optional[str]) -> tuple[Path, dict]:
    target = api._expand(config.get("routes_file"), Path(config["_path"]))
    if target is None:
        raise Refused("the targets file names no routes_file to write the snapshot to")
    pre = prefix if prefix is not None else (config.get("routes_prefix") or "")
    if from_openapi:
        spec = json.loads(Path(from_openapi).expanduser().read_text())
        snap = api.snapshot(api.routes_from_openapi(spec, pre), source=f"openapi {Path(from_openapi).name}")
    elif from_source:
        d = Path(from_source).expanduser()
        if not d.is_dir():
            raise Refused(f"{d} is not a directory")
        snap = api.snapshot(api.routes_from_source(d, pre), source=f"source {d}{_git_label(d)}")
    else:
        raise Refused("--refresh-routes needs --from-openapi <spec.json> or --from-source <service src dir>")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(snap, indent=1) + "\n")
    return target, snap


def _git_label(d: Path) -> str:
    """`` @ <short commit>`` when ``d`` is in a git checkout, so a snapshot says
    which revision of the API it came from."""
    import subprocess

    try:
        r = subprocess.run(["git", "-C", str(d), "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                           timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return f" @ {r.stdout.strip()}" if r.returncode == 0 and r.stdout.strip() else ""


def preflight_lines(config: dict, plan: api.Plan, protected_file: Optional[str], routes: Optional[dict]) -> list[tuple[str, str]]:
    """``[(ok|gap, text)]``. Reads the Keychain's metadata only, never a secret."""
    out: list[tuple[str, str]] = []
    stop = api.stop_file(config)
    out.append(("gap" if stop.exists() else "ok", f"kill switch {stop} {'is ON' if stop.exists() else 'off'}"))
    login_known = True
    for acct in plan.accounts:
        svc, items = api.account_items(config, acct)
        in_file = str(((config.get("accounts") or {}).get(acct) or {}).get("login") or "")
        for what, item in items.items():
            if what == "login" and in_file:
                continue
            has = bool(svc) and api.keychain_has(svc, item)
            if what == "login" and not has:
                login_known = False
            # A TOTP item is optional: an account without an authenticator signs in with a password.
            out.append(("ok" if has or what == "totp" else "gap",
                        f"account {acct}: Keychain {svc or '(no service named)'} / {item} "
                        f"{'present' if has else 'missing' + (' (fine if the account has no authenticator)' if what == 'totp' else '')}"))
    for name in sorted(set(plan.missing)):
        if not name.startswith("accounts."):
            out.append(("gap", f"object {name} not set (objects.{name} in the targets file)"))
    try:
        # The logins themselves are read here only to match them against the
        # protected shared accounts; neither is printed.
        logins = {a: {"login": str(((config.get("accounts") or {}).get(a) or {}).get("login") or "")
                      or (api.keychain_read(*_svc_item(config, a)) if login_known else "")} for a in plan.accounts}
        for line in api.check_accounts(config, plan, _protected(protected_file), logins):
            out.append(("ok", line))
    except Refused as e:
        out.append(("gap", str(e)))
    if routes:
        out.append(("ok", f"route snapshot: {routes.get('count')} operations ({routes.get('generated_at')})"))
    else:
        out.append(("gap", "no route snapshot (testplan api-check --refresh-routes ...)"))
    for cid in plan.unknown_routes:
        out.append(("gap", f"check {cid} names a route that is not in the snapshot (stale snapshot or wrong path)"))
    out.append(("ok" if shutil.which("node") else "gap", f"node {'found' if shutil.which('node') else 'missing'}"))
    out.append(("ok" if api.EXECUTOR.exists() else "gap", f"executor {api.EXECUTOR}"))
    if shutil.which("node"):
        found = api.playwright_found(api.runner_env())
        out.append(("ok" if found else "gap", f"Playwright {'loads' if found else 'not found (set UAT_PLAYWRIGHT in qa-runner.env)'}"))
    return out


def _svc_item(config: dict, acct: str) -> tuple[str, str]:
    svc, items = api.account_items(config, acct)
    return svc, items["login"]


def api_check(
    product: Annotated[Optional[str], typer.Option("--product", help="The API: ~/.config/jira-testplan-bot/api_checks/<product>.yaml.")] = None,
    targets_file: Annotated[Optional[str], typer.Option("--targets-file", help="Default: API_CHECK_TARGETS_FILE or the --product file.")] = None,
    check: Annotated[Optional[list[str]], typer.Option("--check", help="Only this check id (repeatable).")] = None,
    changed_file: Annotated[Optional[list[str]], typer.Option("--changed-file", help="A file the change touched (repeatable): picks the check areas and the spec check's operations.")] = None,
    changed_files_from: Annotated[Optional[str], typer.Option("--changed-files-from", help="A file listing changed paths, one per line.")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print every planned request and the go token; send nothing.")] = False,
    preflight: Annotated[bool, typer.Option("--preflight", help="List what setup is missing; send nothing.")] = False,
    refresh: Annotated[bool, typer.Option("--refresh-routes", help="Rewrite the route snapshot from a spec or the service source; send nothing.")] = False,
    from_openapi: Annotated[Optional[str], typer.Option("--from-openapi", help="With --refresh-routes: a saved openapi.json.")] = None,
    from_source: Annotated[Optional[str], typer.Option("--from-source", help="With --refresh-routes: the service's src/ directory.")] = None,
    prefix: Annotated[Optional[str], typer.Option("--prefix", help="With --refresh-routes: the path prefix routes are mounted under (default: routes_prefix).")] = None,
    go: Annotated[Optional[str], typer.Option("--go", help="Ram's approval token for this exact request set, today (the dry run prints it).")] = None,
    run_id: Annotated[Optional[int], typer.Option("--run-id", help="Record the result on this UAT run (else a standalone report only).")] = None,
    protected_accounts_file: Annotated[Optional[str], typer.Option("--protected-accounts-file", help="Default: the n35 protected-accounts file from settings.")] = None,
):
    """
    Read-only and "must be refused" checks on a partner API, sent from inside
    a signed-in browser page (the token never leaves it). Nothing that could
    email or text a person is ever sent.

    Exit codes: 0 every check passed; 1 a finding (someone got data they must
    not: a private draft is written, never posted); 2 refused by a guardrail;
    3 stopped by the kill switch; 4 a failed or inconclusive check.

    Examples:
        testplan api-check --product partner-api --refresh-routes --from-source ~/src/service/src
        testplan api-check --product partner-api --preflight
        testplan api-check --product partner-api --dry-run --changed-file src/routes/v1/things/list-things.ts
        testplan api-check --product partner-api --go go-api-1a2b3c4d5e-14q-20261222
    """
    started = datetime.now(timezone.utc)
    secrets: list[str] = []
    live = bool(go) and not (dry_run or preflight or refresh)   # an attempted live run
    config: Optional[dict] = None
    plan: Optional[api.Plan] = None

    def say(line: str = "") -> None:
        typer.echo(ac.scrub(line, secrets))

    def refused(e: Refused, pre: list[str], results: Optional[list[dict]] = None) -> None:
        """A live run that stops before or during the checks still leaves a
        private record (report.md + summary.json, 0600 in a 0700 folder)."""
        say(f"REFUSED: {e}")
        if not live or config is None:
            raise typer.Exit(EXIT_REFUSED)
        summary = api.refused_summary(plan, str(e), config=config, started=started, ended=datetime.now(timezone.utc),
                                      approval=go, preflight=pre, results=results)
        try:
            paths = api.write_outputs(summary, api.evidence_dir(config) / started.strftime("%Y%m%dT%H%M%SZ"), secrets)
            say(f"Report: {paths['report']}")
        except OSError as err:
            say(f"Could not write the refused-run record ({err.__class__.__name__}).")
        raise typer.Exit(EXIT_REFUSED)

    try:
        config = api.load_targets(api.targets_path(product, targets_file))
        if refresh:
            path, snap = refresh_routes(config, from_openapi=from_openapi, from_source=from_source, prefix=prefix)
            say(f"Route snapshot: {snap['count']} operations from {snap['source']} -> {path}")
            raise typer.Exit(EXIT_PASS)
        routes = api.load_routes(config)
        changed = _changed(changed_file, changed_files_from)
        plan = api.build_plan(config, changed=changed, only=check, preview=dry_run or preflight, routes=routes)
    except Refused as e:
        refused(e, [])
    today = ac.pt_today(started)
    stop = api.stop_file(config)

    if preflight:
        items = preflight_lines(config, plan, protected_accounts_file, routes)
        for status, text in items:
            say(f"  [{status}] {text}")
        raise typer.Exit(EXIT_REFUSED if any(s == "gap" for s, _ in items) else EXIT_PASS)
    if dry_run:
        try:
            lines = api.dry_run_lines(config, plan, today, stop, routes)
        except Refused as e:
            refused(e, [])
        for line in lines:
            say(line)
        return

    pre: list[str] = []
    try:
        if stop.exists():
            raise Refused(f"kill switch is on ({stop} exists); remove it to allow runs")
        pre.append(f"kill switch off ({stop} absent)")
        if go != plan.go_token(today):
            raise Refused(f"--go must be Ram's approval token for this request set today: {plan.go_token(today)}")
        pre.append(f"approved: {go}")
        logins = api.resolve_logins(config, plan)
        secrets.extend(v for l in logins.values() for k, v in l.items() if k != "login" and v)
        pre += api.check_accounts(config, plan, _protected(protected_accounts_file), logins)
        if run_id is not None and not asyncio.run(_run_exists(run_id)):
            raise Refused(f"UAT run {run_id} does not exist")
        blocked: list[str] = []
        notes: list[str] = []
        try:
            results = api.run_executor(api.executor_payload(config, plan, stop), logins, blocked=blocked, notes=notes)
        finally:
            logins.clear()
            pre += notes + [f"network guard blocked: {b}" for b in blocked]
    except Refused as e:
        refused(e, pre, getattr(e, "results", None))
    verdicts = api.judge(plan, results)
    summary = api.summarize(plan, verdicts, started=started, ended=datetime.now(timezone.utc), approval=go,
                            preflight=pre)
    run_dir = api.evidence_dir(config) / started.strftime("%Y%m%dT%H%M%SZ")
    paths = api.write_outputs(summary, run_dir, secrets)
    say(f"Outcome: {summary['outcome']}")
    for v in summary["checks"]:
        say(f"  {v['check']}: {v['outcome']} ({v.get('status') or v.get('error') or '-'}"
            f"{' ' + v['code'] if v.get('code') else ''})")
    say(f"Report: {paths['report']}")
    for d in paths["drafts"]:
        say(f"Private finding draft for Ram (not filed, not posted): {d}")
    if run_id is not None:
        ok = asyncio.run(_record(run_id, api.run_record(summary, paths)))
        say(f"Recorded on UAT run {run_id}." if ok else f"Could not record on UAT run {run_id}; the report stands.")
    code = {"pass": EXIT_PASS, "finding": EXIT_FINDING, "stopped": EXIT_STOPPED}.get(summary["outcome"], EXIT_UNSURE)
    raise typer.Exit(code)


async def _run_exists(run_id: int) -> bool:
    from ...app.db.mongo import get_db

    return await get_db()["uat_runs"].count_documents({"_id": run_id}, limit=1) > 0


async def _record(run_id: int, record: dict) -> bool:
    from ...app.db.mongo import get_db

    return await ac.record_on_run(get_db(), run_id, record)
