"""uat-preflight — the checks a UAT leg runs before its runner starts, with no
run and no runner (n35).

For one runner profile: its config, the protected-accounts file, its device
(simulator boot + idb, unless --no-device), each login's session, and a
read-only snapshot of the shared accounts the leg would be signed in as. A
problem here is the reason the dispatcher would close the leg
blocked_environment instead of failing its cases.

By default a login whose session is gone is only reported: --sign-in lets it
make the one automatic sign-in the dispatcher would (same hourly Okta guard).
Android profiles: an android login is checked on the profile's own emulator
(booted here and shut down again unless it was already running); --sign-in
makes the dispatcher's fresh Okta sign-in on the installed build.
`testplan uat-android-check <profile>` also installs the build and runs the
health probe.

    testplan uat-preflight files
    testplan uat-preflight ios-client --udid <your own simulator>
    testplan uat-preflight files --sign-in
"""

from __future__ import annotations

from typing import Optional

import typer
from rich.console import Console
from rich.markup import escape
from typing_extensions import Annotated

from ...app import account_guard
from ...app.services.uat_runs import RunRefused, load_profiles
from . import uat_run_cmd as leg

console = Console()


def _step(ok: bool | None, what: str, detail: str = "") -> None:
    mark = {True: "[green]✓[/green]", False: "[red]✗[/red]", None: "[yellow]–[/yellow]"}[ok]
    console.print(f"{mark} {escape(what)}" + (f": {escape(detail)}" if detail else ""))


def _android_logins(profile: dict, droid: dict, logins: list[dict], sign_in: bool) -> str | None:
    """Boot the profile's own emulator (never another AVD), probe or sign in
    each android login on the installed build, and stop the emulator again
    unless it was already running. A problem, or None."""
    from pathlib import Path
    import time

    from ...app.config import settings
    from ...uat_mcp import android

    out_dir = (Path(settings.uat_evidence_root).expanduser() / "android-preflight"
               / time.strftime("%Y%m%d-%H%M%S"))
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        booted = android.boot(droid["avd"], droid["port"], log=out_dir / "android-emulator.log")
    except (android.AndroidError, OSError) as e:
        return f"emulator {droid['avd']}: {e}"
    try:
        for login in logins:
            who = f"{login['label']} (android)"
            if sign_in:
                problem = leg._sign_in_once(profile, login, evidence=out_dir)
                if problem:
                    return problem
                continue
            code, line = leg._run_signin(leg._signin_cmd(profile, login, probe=True), timeout=180)
            if code != 0:
                reason = leg.SIGNIN_REASON.get(code, f"exit {code}")
                said = line if line.startswith(reason) else f"{reason}: {line}"
                return f"needs sign-in as {who}: {said} (re-run with --sign-in to sign in once)"
        return None
    finally:
        if booted["booted_here"]:
            problem = android.stop(droid["avd"], droid["port"])
            if problem:
                console.print(f"[yellow]emulator not stopped: {escape(problem)}[/yellow]")


def uat_preflight(
    profile_name: Annotated[str, typer.Argument(help="Runner profile name")],
    sign_in: Annotated[bool, typer.Option("--sign-in", help="Sign a lapsed login in once, as the dispatcher would")] = False,
    device: Annotated[bool, typer.Option("--device/--no-device", help="Boot and probe the profile's simulator")] = True,
    udid: Annotated[Optional[str], typer.Option("--udid", help="Use this simulator instead of the profile's")] = None,
    accounts: Annotated[bool, typer.Option("--accounts/--no-accounts", help="Snapshot the guarded shared accounts")] = True,
):
    """Run a leg's preflight for one profile, without a run. Exit 0 ready, 2 not."""
    try:
        profiles = load_profiles()
    except RunRefused as e:
        console.print(f"[red]✗[/red] {e.message}")
        raise typer.Exit(1)
    profile = profiles.get(profile_name)
    if not profile:
        console.print(f"[red]✗[/red] no profile {profile_name!r} (have: {', '.join(profiles) or 'none'})")
        raise typer.Exit(1)
    if udid:
        profile = {**profile, "context": {**(profile.get("context") or {}), "simulator_udid": udid}}
    problems: list[str] = []
    close_code = "blocked_environment"

    def check(what: str, problem: str | None) -> None:
        _step(problem is None, what, problem or "")
        if problem:
            problems.append(problem)

    check("profile", leg._check_profile(profile_name, profile) or leg._check_logins(profile_name, profile))
    protected, guard_problem = leg.guard_accounts()
    check(f"protected accounts ({len(protected)} configured)", guard_problem)

    droid = leg._leg_android(profile)
    if droid:
        _step(None, "android", f"run `testplan uat-android-check {profile_name}` for the build and app health; "
                               "logins are checked below on the profile's own emulator")
    elif leg._leg_udid(profile):
        if device:
            check(f"simulator {leg._leg_udid(profile)}", leg._preflight_device(profile))
        else:
            _step(None, "simulator", "skipped (--no-device)")
    else:
        _step(None, "device", "none (web/backend profile)")

    logins = leg._logins(profile)
    android_logins = [x for x in logins if x["surface"] == "android"]
    logins = [x for x in logins if x["surface"] != "android"]
    if android_logins and not problems:
        vault = leg.vault_problem(profile)
        check("vault token", vault and vault["detail"])
        if vault:
            close_code = vault["code"]
    if android_logins and not problems:
        if device:
            check(f"android logins {', '.join(x['label'] for x in android_logins)}",
                  _android_logins(profile, droid, android_logins, sign_in))
        else:
            _step(None, "android logins", "skipped (--no-device)")
    if not logins:
        if not android_logins:
            _step(None, "logins", "the profile names none")
    elif problems:
        _step(None, "logins", "not checked: fix the problems above first")
    elif sign_in:
        check(f"logins {', '.join(x['label'] + ' (' + x['surface'] + ')' for x in logins)}",
              leg._preflight_login(profile))
    else:
        for login in logins:
            who = f"{login['label']} ({login['surface']})"
            code, line = leg._run_signin(leg._signin_cmd(profile, login, probe=True), timeout=180)
            reason = leg.SIGNIN_REASON.get(code, f"exit {code}")
            said = line if line.startswith(reason) else f"{reason}: {line}"
            check(f"login {who}", None if code == 0 else
                  f"needs sign-in as {who}: {said} (re-run with --sign-in to sign in once)")

    guarded = leg.guarded_accounts(profile, protected)
    if accounts and guarded and not problems:
        snap = leg.guard_snapshot(guarded)
        for alias, row in account_guard.public(snap).items():
            if row.get("error"):
                _step(False, f"account {alias} snapshot", f"unreadable: {row['error']} (the leg would run, "
                                                          "but this account would not be checked after it)")
            else:
                fps = ", ".join(f"{f} unset" if v == "unset" else f"{f} set [{v}]"
                                for f, v in row["fingerprints"].items())
                _step(True, f"account {alias} snapshot", fps)
    elif accounts and guarded:
        _step(None, "account snapshot", "not taken: fix the problems above first")
    elif protected:
        _step(None, "account snapshot", "no protected account is signed in on this profile with a read path; "
                                        "the prompt rule still lists them all")
    others = [a["alias"] for a in protected if a not in guarded]
    if others:
        _step(None, "prompt-only accounts", ", ".join(others))

    if problems:
        console.print(f"\n[bold red]Not ready.[/bold red] A leg would close {close_code}: preflight: {problems[0]}")
        raise typer.Exit(2)
    console.print("\n[bold green]Ready.[/bold green]")
