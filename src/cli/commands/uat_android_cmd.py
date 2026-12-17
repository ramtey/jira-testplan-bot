"""uat-android-check — prove an Android runner profile works end to end, with
no run and no runner: boot the profile's own emulator, pull and install its
build, launch the app, save a screenshot, and shut the emulator down.

The same steps the dispatcher takes before an Android leg (n33), so a failure
here is the reason a leg would be closed blocked_environment.
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path

import typer
from rich.console import Console
from typing_extensions import Annotated

from ...app import android_apk
from ...app.config import settings
from ...app.services.uat_runs import RunRefused, load_profiles
from ...uat_mcp import android
from .uat_run_cmd import (_android_login, _check_logins, _check_profile, _leg_android, _sign_in_once,
                          _stop_android, android_health)

console = Console()


def uat_android_check(
    profile_name: Annotated[str, typer.Argument(help="Runner profile with context.android_avd")],
    apk: Annotated[Path | None, typer.Option("--apk", help="Install this APK instead of pulling the profile's build")] = None,
    commit: Annotated[str | None, typer.Option("--commit", help="Require the pulled build to contain this commit")] = None,
    out: Annotated[Path | None, typer.Option("--out", help="Where the screenshot goes")] = None,
    keep: Annotated[bool, typer.Option("--keep", help="Leave the emulator running")] = False,
    sign_in: Annotated[bool, typer.Option("--sign-in", help="Make the leg's fresh Okta sign-in (the profile's android login) before the health probe")] = False,
):
    """
    Boot an Android profile's emulator, install its build, launch it, screenshot, stop.

    Examples:
        testplan uat-android-check forms-android
        testplan uat-android-check forms-android --apk ~/Downloads/app.apk --keep
        testplan uat-android-check forms-android --apk ~/Downloads/app.apk --sign-in
    """
    try:
        profiles = load_profiles()
    except RunRefused as e:
        console.print(f"[red]✗[/red] {e.message}")
        raise typer.Exit(1)
    profile = profiles.get(profile_name)
    if not profile:
        console.print(f"[red]✗[/red] no profile {profile_name!r} (have: {', '.join(profiles) or 'none'})")
        raise typer.Exit(1)
    droid = _leg_android(profile)
    problem = None if droid else f"profile {profile_name} names no context.android_avd"
    problem = problem or _check_profile(profile_name, profile)
    login = _android_login(profile)
    if sign_in and not problem:
        problem = _check_logins(profile_name, profile) or (
            None if login else f"profile {profile_name} names no android login (logins: surface android)")
    if problem:
        console.print(f"[red]✗[/red] {problem}")
        raise typer.Exit(1)
    source = {"kind": "file", "path": str(apk)} if apk else profile["context"]["apk_source"]
    repos = profile.get("repos") or []
    from ...app.github_client import GitHubClient
    try:
        got = asyncio.run(android_apk.pull(source, repo=repos[0] if repos else None, merge_commit=commit,
                                           package=droid["package"],
                                           github=GitHubClient() if settings.github_token else None))
    except android_apk.ApkUnavailable as e:
        console.print(f"[red]✗ APK:[/red] {e.code}: {e.detail}")
        raise typer.Exit(2)
    console.print(f"APK: {got.path} — {got.describe()}")
    out_dir = Path(out or Path(settings.uat_evidence_root).expanduser() / "android-check"
                   / time.strftime("%Y%m%d-%H%M%S")).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    try:
        t = time.monotonic()
        booted = android.boot(droid["avd"], droid["port"], log=out_dir / "android-emulator.log")
        console.print(f"emulator: {booted['serial']} ({droid['avd']}) "
                      f"{'booted' if booted['booted_here'] else 'already running'} in {time.monotonic() - t:.0f}s")
        reset = android.reset_settings(booted["serial"], log_dir=out_dir, source="android-check start")
        if reset.get("network_restored"):
            console.print(f"network: was {reset['network_restored']['was']}, restored online")
        version = android.install(booted["serial"], got.path, droid["package"])
        console.print(f"installed: {droid['package']} {version.get('version_name')} ({version.get('version_code')})")
        if sign_in:
            problem = _sign_in_once(profile, login, evidence=out_dir)
            if problem:
                raise android.AndroidError(problem)
            console.print(f"signed in: {login['label']} (android), fresh (app and browser data cleared first)")
        unhealthy = android_health(booted["serial"], droid["package"], profile)
        if unhealthy:
            raise android.AndroidError(f"health: {unhealthy} (a leg would close blocked_environment)")
        console.print("health: app launched, screen readable, not on a sign-in screen"
                      + (" or page" if sign_in else ""))
        os.environ[android.ENV_SERIAL] = booted["serial"]
        os.environ[android.ENV_PACKAGE] = droid["package"]
        launched = android.tool_call("android_app", {"action": "launch"}, str(out_dir))
        if launched.get("error"):
            raise android.AndroidError(f"launch: {launched.get('message')}")
        time.sleep(5)
        shot = android.tool_call("android_screenshot", {"label": "launched"}, str(out_dir))
        if shot.get("error"):
            raise android.AndroidError(f"screenshot: {shot.get('message')}")
        els = android.tool_call("android_describe", {}, str(out_dir))
        texts = [e.get("text") or e.get("desc") for e in els.get("elements") or [] if e.get("text") or e.get("desc")]
        console.print(f"screenshot: {shot['path']}")
        console.print(f"on screen: {'; '.join(t.replace(chr(10), ' ') for t in texts[:8]) or '(no text)'}")
    except (android.AndroidError, OSError) as e:
        console.print(f"[red]✗[/red] {e}")
        if not keep:
            _stop_android(profile, str(out_dir))
        raise typer.Exit(3)
    if keep:
        console.print(f"[dim]--keep: {droid['serial']} left running[/dim]")
    else:
        _stop_android(profile, str(out_dir))
        console.print(f"emulator {droid['serial']} stopped")
