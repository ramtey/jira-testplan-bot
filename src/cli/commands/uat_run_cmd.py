"""uat-run command — run a ticket's live plan with the headless UAT runner.

Starts a run through the backend (which pins the plan, checks each repo's
build and routes every case to a runner profile), then runs each leg's agent
headless with its allowlist and this repo's results server, and closes the
leg. Nothing is posted to the tracker: the run ends awaiting review.

The backend must be running: it is the one producer of runs and results.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import time
from collections import Counter
from pathlib import Path
from typing import Any

import httpx
import typer
from rich.console import Console
from typing_extensions import Annotated

from ...app import account_guard
from ...app.config import settings
from ...app.services.swarm_autosend import headless_env
from ...app.services.uat_runs import RunRefused, load_profiles, profile_env_problem, profile_for_env
from ...uat_mcp import server as uat_mcp
from ...uat_mcp import android, sim_settings

console = Console()

MCP_NAME = "testplan-uat"
HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})


def _api() -> str:
    return os.environ.get("TESTPLAN_API_URL", "http://localhost:8000").rstrip("/")


def _fail(message: str) -> None:
    console.print(f"[bold red]✗[/bold red] {message}")
    raise typer.Exit(1)


def _post(path: str, payload: dict, timeout: float = 30) -> dict:
    try:
        r = httpx.post(f"{_api()}{path}", json=payload, timeout=timeout)
    except httpx.HTTPError as e:
        _fail(f"backend at {_api()} unreachable ({type(e).__name__}). Start it, then retry.")
    return _answer(path, r)


def _get(path: str, timeout: float = 30) -> dict:
    try:
        r = httpx.get(f"{_api()}{path}", timeout=timeout)
    except httpx.HTTPError as e:
        _fail(f"backend at {_api()} unreachable ({type(e).__name__}). Start it, then retry.")
    return _answer(path, r)


def _answer(path: str, r: httpx.Response) -> dict:
    try:
        body = r.json()
    except ValueError:
        body = {"detail": r.text[:300]}
    if r.status_code == 404 and body.get("detail") == "Not Found":
        _fail("the backend predates the UAT routes; restart it, then retry.")
    if r.status_code >= 400:
        detail = body.get("detail")
        msg = detail.get("message") if isinstance(detail, dict) else detail
        _fail(f"{path}: {r.status_code} {msg}")
    return body


def _mcp_command() -> str:
    found = shutil.which("testplan-uat-mcp")
    if found:
        return found
    local = Path(__file__).resolve().parents[3] / ".venv" / "bin" / "testplan-uat-mcp"
    if local.exists():
        return str(local)
    _fail("testplan-uat-mcp is not installed (run `uv sync`).")


def build_prompt(run: dict, leg: str, profile: dict) -> str:
    """The run prompt. Short on purpose: the run itself comes from get_uat_run."""
    lines = [
        f"Run the UAT cases for {run['ticket_key']} (run {run['run_id']}, leg {leg}).",
        "",
        "mode: headless",
        f"dry_run: {str(run.get('dry_run', False)).lower()}",
        f"evidence_dir: {run['evidence_dir']}",
    ]
    if run.get("test_env"):
        lines.append(f"test_env: {run['test_env']} (this run tests that environment, not the usual one: "
                     "use only the hosts and accounts this prompt names)")
    for k, v in (profile.get("context") or {}).items():
        if k in PROMPT_SKIP_CONTEXT:
            continue
        lines.append(f"{k}: {v}")
    if profile.get("http_allowed_methods"):
        methods = ", ".join(m.upper() for m in profile["http_allowed_methods"])
        lines.append(f"http_allowed_methods: {methods} (read-only leg: a case that needs any other "
                     "method is not_run permission_denied, and nothing else may write to the environment)")
    if profile.get("http_send_guard") or profile.get("http_refused_paths"):
        lines.append("send_guard: on. http_request refuses (send_guard_refused) any request that could email or "
                     "text a real person: send, resend, remind, notify, sign-now, in-person, signing sessions, "
                     "verification codes, cancel/correct, recipient and share changes. Never work around it with "
                     "another tool, host or method; a case that needs one is not_run permission_denied.")
    droid = _leg_android(profile)
    if droid:
        lines.append(f"android: this leg drives an Android emulator through the {MCP_NAME} android_* tools "
                     "(android_describe, android_tap, android_type, android_swipe, android_key, android_app, "
                     "android_screenshot, android_settings, android_record). There is no iOS simulator and no "
                     "adb: never Bash adb, never ios-simulator tools. "
                     f"The app under test is {droid['package']}; use android_app launch/restart, and report the "
                     "versionName/versionCode it answers as observed_build. Screenshots: android_screenshot's "
                     "`path` is the evidence. Accessibility cases: android_settings (font_scale, dark_mode), "
                     "reset: true after the last one. Offline / no-connection cases: android_settings network: "
                     "offline (airplane mode), assert on the app's offline behaviour, then network: online "
                     "right after that step, before the next case. Walkthrough: android_record start/stop, then "
                     "video-tools.sh normalize the WebM it answers with to NN-walkthrough-<leg>.mp4 portrait. "
                     "Landing on the app's Login screen mid-run is not_run blocked_environment 'needs sign-in "
                     "on Android'; never type credentials the plan does not give.")
        if droid.get("build"):
            lines.append(f"android_build: {droid['build']} (installed by the dispatcher; do not reinstall)")
    if _leg_udid(profile):
        lines.append(f"sim_settings: use the {MCP_NAME} sim_settings tool for Dynamic Type, Increase Contrast "
                     "and light/dark (never Bash `xcrun simctl ui`); assert on the values it reads back, and "
                     "call it with reset: true after the last case that changed one.")
    logs, _, logs_why = backend_logs(profile)
    if logs:
        lines.append(f"backend_logs: {logs} (non-production Loki, read-only). For a case whose get_case has "
                     f"backend_check, run it, then query_loki_logs with the hint's logql and liveness_logql "
                     f"over the window you ran it in, and call record_backend_check. Never pass such a case "
                     f"without a confirmed check.")
    else:
        lines.append(f"backend_logs: none ({logs_why}). A case whose get_case has backend_check is not_run "
                     f"backend_unchecked with that reason (call record_backend_check with error), never passed.")
    for login in _logins(profile):
        account = login_account(login["label"]) or "account unknown"
        if login["surface"] == "web":
            lines.append(f"web_login: {login['label']} ({account}). Use the {UAT_BROWSER} Playwright tools: "
                         "they start signed in. The shared playwright profile is off for this leg. "
                         "Landing on the sign-in page mid-run is not_run blocked_environment "
                         f"'needs sign-in as {login['label']}'; never type credentials.")
        else:
            lines.append(f"ios_login: {login['label']} ({account}) is signed in on the simulator. "
                         "Never sign out. Landing on Login mid-run is not_run blocked_environment "
                         f"'needs sign-in as {login['label']}'; never type credentials.")
    accounts, _ = guard_accounts()
    lines += account_guard.prompt_lines(accounts)
    lines += [
        "",
        f"Your run, cases and build answers come from the {MCP_NAME} tools, not from the tracker:",
        "1. get_uat_run first. Run only the cases it lists; skip any that already have a result.",
        "   Each case carries the builds of the repos it exercises; do not check the build yourself.",
        "2. should_continue before each case; stop when it says so.",
        "3. record_case_result as soon as each case is known (evidence for passed/failed,",
        "   a not_run code and detail otherwise). For a failure, describe what actually happened",
        "   in the evidence text and report the observed environment and build when known.",
        "   Reuse the same failure_group label only for cases that reproduce the same bug.",
        "   A refusal means nothing was recorded: fix and resend.",
        "4. Record the happy-path walkthrough during the run using get_uat_run.video_walkthrough.chapters.",
        "   Film the chapters assigned to this leg only. Use the existing recording wrappers.",
        "   Save finished MP4 parts directly in evidence_dir as NN-walkthrough-<leg>.mp4,",
        "   with NN the zero-padded plan chapter order. Keep defect reproductions separate.",
        "   Show the flow at a pace a reviewer can follow and note where setup changes.",
        "   When no chapter can run, record the reason in the run evidence.",
        "5. finish_run at the end; record every case it lists as missing, then call it again.",
        "Do not mark progress any other way and do not write to the tracker.",
    ]
    return "\n".join(lines)


def _read_stream(stream: Path) -> tuple[dict, dict, list[str]]:
    """(init event, final result event, last non-JSON lines) of a stream-json
    transcript. stderr goes to the same file, so a crash's own words land in
    the non-JSON lines."""
    init, last, other = {}, {}, []
    if not stream.exists():
        return init, last, other
    for line in stream.read_text(errors="replace").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            if line.strip():
                other.append(line.strip())
            continue
        if not isinstance(ev, dict):
            continue
        if ev.get("type") == "system" and ev.get("subtype") == "init" and not init:
            init = ev
        elif ev.get("type") == "result":
            last = ev
    return init, last, other[-5:]


def _last_result(stream: Path) -> dict:
    """The final `result` event of a stream-json transcript, or {}."""
    return _read_stream(stream)[1]


# Claude Code's result subtypes, in words a reviewer reads.
RESULT_SUBTYPES = {"error_max_turns": "it hit its turn limit",
                   "error_max_budget_usd": "it hit its budget limit",
                   "error_during_execution": "it errored during execution"}


def _clip(text: Any, n: int = 300) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[:n - 1] + "…"


def explain_leg(stream: Path, returncode: int | None) -> dict:
    """Why a leg's runner may have left cases without a result, from its
    transcript: `detail` names a problem the transcript shows, and
    `missing_detail` is what each case it never recorded is filled with.

    Reports what was observed (a server's status, an exit code, the runner's
    own last words), never a guessed cause: with nothing to go on it says the
    reason could not be confirmed.
    """
    init, final, tail = _read_stream(stream)
    problems = []
    status = {s.get("name"): s.get("status") for s in init.get("mcp_servers") or [] if isinstance(s, dict)}
    if status.get(MCP_NAME) not in (None, "connected"):
        problems.append(f"its {MCP_NAME} tool server did not connect at session start "
                        f"(status {status[MCP_NAME]}), so it could not load or record cases")
    if returncode is not None and returncode < 0:
        try:
            problems.append(f"the runner was stopped by {signal.Signals(-returncode).name}")
        except ValueError:
            problems.append(f"the runner was stopped by signal {-returncode}")
    if not final:
        problems.append("the runner produced no result event")
    elif final.get("is_error"):
        sub = final.get("subtype") or "error"
        words = RESULT_SUBTYPES.get(sub, "it reported an error")
        problems.append(f"the runner ended with {sub} ({words}): {_clip(final.get('result'))}")
    out: dict[str, str | None] = {"detail": "; ".join(problems) or None, "missing_detail": None}
    if final and not final.get("is_error"):
        said = _clip(final.get("result"))
        out["missing_detail"] = ("the runner ended without recording this case"
                                 + (f"; its last message: {said}" if said else ""))
    elif not final:
        exit_words = f"exit {returncode}" if returncode is not None else "exit code unknown"
        out["missing_detail"] = (f"no result for this case ({exit_words}); "
                                 + (f"last output: {_clip(' | '.join(tail))}" if tail
                                    else "the transcript has no output to say why, so the cause is unconfirmed"))
    return out


def _check_profile(name: str, profile: dict) -> str | None:
    for key in ("agent", "cwd", "settings"):
        if not profile.get(key):
            return f"profile {name} has no {key}"
    if not Path(os.path.expanduser(profile["cwd"])).is_dir():
        return f"profile {name}: cwd {profile['cwd']} does not exist"
    if not Path(os.path.expanduser(profile["settings"])).is_file():
        return f"profile {name}: settings {profile['settings']} does not exist"
    droid = _leg_android(profile)
    if droid:
        if _leg_udid(profile):
            return f"profile {name} names both a simulator and an Android AVD; a leg drives one device"
        if not droid["package"]:
            return f"profile {name}: android_avd needs context.android_package (the app under test)"
        if not (5554 <= droid["port"] <= 5682 and droid["port"] % 2 == 0):
            return f"profile {name}: android_port must be an even port from 5554 to 5682"
        if not isinstance((profile.get("context") or {}).get("apk_source"), dict):
            return f"profile {name}: android_avd needs context.apk_source (where its build comes from)"
    methods = profile.get("http_allowed_methods")
    if methods is not None:
        bad = [m for m in methods if not isinstance(m, str) or m.upper() not in HTTP_METHODS]
        if bad or not methods:
            # An empty list would mean "any method" downstream: the opposite of
            # what someone writing the key meant.
            return f"profile {name}: http_allowed_methods must list methods from {', '.join(sorted(HTTP_METHODS))}"
    guard = profile.get("http_send_guard")
    if guard is not None and not isinstance(guard, bool):
        return f"profile {name}: http_send_guard must be true or false"
    refused = profile.get("http_refused_paths")
    if refused is not None:
        if not isinstance(refused, list) or not all(isinstance(p, str) and p for p in refused):
            return f"profile {name}: http_refused_paths must be a list of path regexes"
        for pattern in refused:
            try:
                re.compile(pattern)
            except re.error as e:
                return f"profile {name}: http_refused_paths entry {pattern!r} is not a valid regex ({e})"
    return None


# ---------------------------------------------------------------- runner logins
#
# A profile may name the logins its runner needs:
#   "logins": [{"label": "forms-integ", "surface": "ios"},
#              {"label": "forms-integ", "surface": "web"}]
# Each ios/web label is a Keychain item "tpb-uat:<label>" (keychain-load.sh). Before a
# leg, the dispatcher probes each session and, when one is gone, runs the fixed
# sign-in script (sim-signin.sh / web-signin.sh in the profile's scripts_dir),
# which reads the password inside its own process. The runner never can: its
# settings must deny `security` and the Keychain files (KEYCHAIN_DENY), and the
# sign-in scripts are not on its allowlist. A leg whose sign-in fails is closed
# blocked_environment with the reason, never left as a silent not-run.
#
# An android login (n45) reads its credentials from Vault instead:
#   {"label": "forms-integ", "surface": "android",
#    "vault": {"env": "npe", "mount": "...", "path": "...", "user_key": "...", "password_key": "..."}}
# It needs the emulator up and the build installed, so it runs in
# _preflight_android, always as a fresh sign-in (app and browser data cleared
# first) through android-signin.sh; the runner's settings must deny Vault too.

LOGIN_SURFACES = ("ios", "web", "android")
KEYCHAIN_DENY = ("Bash(security:*)", "Bash(/usr/bin/security:*)", "Read(~/Library/Keychains/**)")
VAULT_DENY = ("Bash(vault:*)", "Read(~/.vault-token)")
# Allow rules that would let the runner run `security` (or anything) itself.
_BROAD_BASH = re.compile(r"^Bash(\((\*|:\*|[^)]*\bsecurity\b[^)]*)\))?$")
SIGNIN_REASON = {1: "usage error", 2: "challenge (Okta asked for MFA or another factor)",
                 3: "rejected (bad username or password, or the account is locked)",
                 4: "unreachable", 5: "needs sign-in",
                 6: "credentials unavailable (Keychain item missing or locked, or Vault not logged in)"}
# Okta locks an account after repeated failures: one automatic attempt per
# login and surface per hour after a failed one. Exit 6 never reached Okta (no
# password was read, so none was submitted): it is not held for the hour, so
# a re-run right after the Keychain or Vault is fixed signs in.
SIGNIN_RETRY_S = 3600
SIGNIN_NO_OKTA = frozenset({6})


# ------------------------------------------------------------- vault token
#
# A leg whose login reads Vault (android) checks the Vault token before the
# emulator boots or the build is pulled. An expired or missing login is its own
# Not Run code, vault_expired, which says what to do; Vault being unreachable
# (VPN down) stays blocked_environment. Neither is ever "sign-in unreachable".
# The check is `vault-safe.sh <env> check` (QA_RUNNER_VAULT_SAFE, the same path
# android-signin.sh uses), else `vault token lookup -format=json` with the
# caller's VAULT_ADDR. Only the TTL is read; the token is never printed.

VAULT_SAFE_DEFAULT = "~/.agents/skills/vault-secrets/vault-safe.sh"
VAULT_CHECK_TIMEOUT_S = 30
VAULT_MIN_TTL_S = 300


def _vault_safe() -> Path:
    return Path(os.path.expanduser(os.environ.get("QA_RUNNER_VAULT_SAFE") or VAULT_SAFE_DEFAULT))


def _vault_lookup_check() -> tuple[int, str]:
    """`vault token lookup` when vault-safe.sh is not installed: vault-safe's
    exit codes (0 ok, 3 no valid token, 4 unreachable, 5 TTL too low)."""
    vault = shutil.which("vault")
    if not vault:
        return 1, "the vault CLI is not installed"
    env = {k: v for k, v in os.environ.items() if k != "VAULT_TOKEN"}
    try:
        r = subprocess.run([vault, "token", "lookup", "-format=json"], capture_output=True, text=True,
                           timeout=VAULT_CHECK_TIMEOUT_S, stdin=subprocess.DEVNULL, env=env)
    except subprocess.TimeoutExpired:
        return 4, f"token lookup timed out after {VAULT_CHECK_TIMEOUT_S}s (VPN down or Vault unreachable)"
    if r.returncode != 0:
        err = r.stderr.lower()
        if any(s in err for s in ("dial tcp", "no such host", "connection refused", "timeout", "deadline exceeded")):
            return 4, "Vault unreachable (VPN down?)"
        return 3, "no valid token (expired or not logged in)"
    try:
        ttl = int((json.loads(r.stdout).get("data") or {}).get("ttl"))
    except (ValueError, TypeError, AttributeError):
        return 3, "token lookup returned no TTL"
    if ttl == 0:
        return 0, "ok, token has no expiry"
    if ttl <= VAULT_MIN_TTL_S:
        return 5, f"token TTL {ttl}s is not above {VAULT_MIN_TTL_S // 60}m"
    return 0, f"ok, ttl {ttl}s"


def _vault_check(env: str) -> tuple[int, str]:
    safe = _vault_safe()
    if not (safe.is_file() and os.access(safe, os.X_OK)):
        return _vault_lookup_check()
    try:
        r = subprocess.run([str(safe), env, "check"], capture_output=True, text=True,
                           timeout=VAULT_CHECK_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return 4, f"vault-safe.sh check timed out after {VAULT_CHECK_TIMEOUT_S}s"
    except OSError as e:
        return 1, f"vault-safe.sh could not run ({type(e).__name__})"
    line = (r.stdout.strip().splitlines() or r.stderr.strip().splitlines() or [""])[-1]
    return r.returncode, line[:300]


def vault_problem(profile: dict) -> dict | None:
    """{"code", "detail"} when a Vault login the leg needs is not usable, else None."""
    envs = sorted({str((x.get("vault") or {}).get("env")) for x in _logins(profile)
                   if isinstance(x.get("vault"), dict) and (x["vault"].get("env"))})
    for env in envs:
        code, line = _vault_check(env)
        if code == 0:
            continue
        if code in (3, 5):
            return {"code": "vault_expired",
                    "detail": f"Vault {env} login expired: run the Vault login (vault-safe.sh {env} login), "
                              f"then re-run. No sign-in was attempted ({line})"}
        if code == 4:
            return {"code": "blocked_environment",
                    "detail": f"Vault {env} unreachable (VPN down?), not a sign-in problem: {line}"}
        return {"code": "blocked_environment", "detail": f"Vault {env} token check failed (exit {code}): {line}"}
    return None


# A Vault-backed sign-in that ends "unreachable" (exit 4) asks Vault again
# before saying so: the token can expire between the pre-check above and the
# sign-in, and "sign-in unreachable" then sends someone after Okta or the
# emulator. Only vault-safe.sh's own answer counts: 3 or 5 is "expired" (still
# blocked_environment, so the counts do not move); 0 keeps the sign-in
# message; a missing script, a timeout or any other exit says the Vault state
# is unknown. Never "expired" unless the check said so.
VAULT_RECHECK_TIMEOUT_S = 15


def _vault_owner() -> str:
    return os.environ.get("UAT_VAULT_OWNER") or "Ram"


def _vault_recheck(env: str) -> tuple[int | None, str]:
    """(exit code, line) from `vault-safe.sh <env> check`; (None, why) when it
    could not give one. Non-interactive: stdin closed, short timeout."""
    safe = _vault_safe()
    if not (safe.is_file() and os.access(safe, os.X_OK)):
        return None, f"{safe.name} not installed at {safe}"
    timeout = float(os.environ.get("UAT_VAULT_RECHECK_TIMEOUT_S") or VAULT_RECHECK_TIMEOUT_S)
    try:
        r = subprocess.run([str(safe), env, "check"], capture_output=True, text=True,
                           timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None, f"{safe.name} {env} check timed out after {timeout:g}s"
    except OSError as e:
        return None, f"{safe.name} could not run ({type(e).__name__})"
    line = (r.stdout.strip().splitlines() or r.stderr.strip().splitlines() or [""])[-1]
    return r.returncode, line[:300]


def _vault_signin_failure(login: dict, message: str) -> str:
    """The sign-in failure message for a Vault-backed login, after asking Vault."""
    env = (login.get("vault") or {}).get("env") if isinstance(login.get("vault"), dict) else None
    if not env:
        return message
    code, line = _vault_recheck(str(env))
    if code == 0:
        return message
    who = f"{login['label']} ({login['surface']})"
    if code in (3, 5):
        return (f"needs sign-in as {who}: Vault {env} expired, {_vault_owner()} must log in "
                f"(vault-safe.sh {env} login), then re-run ({line})")
    why = f"exit {code}: {line}" if code is not None else line
    return f"{message} (Vault {env} state unknown: {why})"
UAT_BROWSER = "uat-browser"


def _sessions_dir() -> Path:
    return Path(os.path.expanduser(os.environ.get("UAT_SESSIONS_DIR")
                                   or "~/.config/jira-testplan-bot/sessions"))


def session_file(label: str) -> Path:
    return _sessions_dir() / f"{label}.json"


def _logins(profile: dict) -> list[dict]:
    return [x for x in (profile.get("logins") or []) if isinstance(x, dict)]


def _web_login(profile: dict) -> dict | None:
    return next((x for x in _logins(profile) if x.get("surface") == "web"), None)


def _android_login(profile: dict) -> dict | None:
    return next((x for x in _logins(profile) if x.get("surface") == "android"), None)


_VAULT_FIELDS = {"env": r"npe|prod", "mount": r"[A-Za-z0-9_.-]+", "path": r"[A-Za-z0-9_./-]+",
                 "user_key": r"[A-Za-z0-9_]+", "password_key": r"[A-Za-z0-9_]+"}


def _check_logins(name: str, profile: dict) -> str | None:
    """Config problems with a profile's logins, or None."""
    raw = profile.get("logins")
    if raw is None:
        return None
    if not isinstance(raw, list) or len(_logins(profile)) != len(raw):
        return f"profile {name}: logins must be a list of {{label, surface}} objects"
    ctx = profile.get("context") or {}
    for x in raw:
        label, surface = x.get("label"), x.get("surface")
        if not isinstance(label, str) or not re.fullmatch(r"[a-z0-9-]+", label):
            return f"profile {name}: login label {label!r} must be lowercase letters, digits and dashes"
        if surface not in LOGIN_SURFACES:
            return f"profile {name}: login {label} surface must be one of {', '.join(LOGIN_SURFACES)}"
        if surface == "ios" and not ctx.get("simulator_udid"):
            return f"profile {name}: ios login {label} needs context.simulator_udid"
        if surface == "web" and not ctx.get("web_base_url"):
            return f"profile {name}: web login {label} needs context.web_base_url"
        if surface == "android":
            if not ctx.get("android_avd") or not ctx.get("android_package"):
                return f"profile {name}: android login {label} needs context.android_avd and android_package"
            vault = x.get("vault") if isinstance(x.get("vault"), dict) else {}
            bad = [k for k, pat in _VAULT_FIELDS.items() if not re.fullmatch(pat, str(vault.get(k) or ""))]
            if bad:
                return (f"profile {name}: android login {label} needs vault {{env (npe|prod), mount, path, "
                        f"user_key, password_key}}; missing or invalid: {', '.join(bad)}")
    if not ctx.get("scripts_dir"):
        return f"profile {name}: logins need context.scripts_dir (where the sign-in scripts live)"
    return _check_secret_deny(name, profile)


def _check_secret_deny(name: str, profile: dict) -> str | None:
    """A profile with logins runs a runner beside Keychain items. Its settings
    must deny every way to read them, and must not allow Bash broadly."""
    path = Path(os.path.expanduser(profile["settings"]))
    try:
        perms = json.loads(path.read_text()).get("permissions") or {}
    except (OSError, ValueError) as e:
        return f"profile {name}: settings {path} unreadable ({type(e).__name__})"
    deny = set(perms.get("deny") or [])
    required = KEYCHAIN_DENY + (VAULT_DENY if _android_login(profile) else ())
    missing = [r for r in required if r not in deny]
    if missing:
        return (f"profile {name}: settings {path} must deny {', '.join(missing)} "
                "before a runner works beside stored logins")
    broad = [r for r in perms.get("allow") or [] if isinstance(r, str) and _BROAD_BASH.match(r)]
    signin = [r for r in perms.get("allow") or [] if isinstance(r, str)
              and re.search(r"(sim-signin|web-signin|sim_signin|keychain-load|android-signin|android_signin|"
                            r"vault-safe|\bvault\b)", r)]
    if broad or signin:
        return f"profile {name}: settings {path} allow {', '.join(broad + signin)}, which would let the runner read a stored password"
    return None


def login_account(label: str) -> str | None:
    """The login's email from the Keychain item's metadata (never its password)."""
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", f"tpb-uat:{label}"],
                           capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r'"acct"<blob>="([^"]*)"', r.stdout)
    return m.group(1) if r.returncode == 0 and m else None


def _signin_cmd(profile: dict, login: dict, *, probe: bool, evidence: Path | None = None) -> list[str]:
    ctx = profile.get("context") or {}
    scripts = os.path.expanduser(ctx["scripts_dir"])
    if login["surface"] == "android":
        droid = _leg_android(profile) or {}
        v = login["vault"]
        cmd = ["bash", f"{scripts}/android-signin.sh", login["label"],
               "--vault", f"{v['env']}:{v['mount']}:{v['path']}",
               "--user-key", v["user_key"], "--password-key", v["password_key"]]
        driver = ["--serial", droid["serial"], "--avd", droid["avd"], "--package", droid["package"]]
        for key, flag in (("android_main_activity", "--main-activity"), ("android_login_text", "--login-text"),
                          ("android_continue_text", "--continue-text")):
            if ctx.get(key):
                driver += [flag, str(ctx[key])]
        for key, flag in (("android_signed_out_markers", "--signed-out-markers"),
                          ("android_home_markers", "--home-markers")):
            if ctx.get(key):
                driver += [flag, ",".join(str(m) for m in ctx[key])]
        if evidence and not probe:
            driver += ["--evidence", str(evidence)]
        return cmd + (["--probe"] if probe else []) + ["--", *driver]
    if login["surface"] == "ios":
        cmd = ["bash", f"{scripts}/sim-signin.sh", ctx["simulator_udid"], login["label"]]
        if ctx.get("app_bundle_id"):
            cmd += ["--bundle-id", ctx["app_bundle_id"]]
    else:
        cmd = ["bash", f"{scripts}/web-signin.sh", login["label"], "--base-url", ctx["web_base_url"],
               "--state", str(session_file(login["label"]))]
    return cmd + (["--probe"] if probe else [])


def _run_signin(cmd: list[str], timeout: int) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return 4, f"timed out after {timeout}s"
    line = (r.stdout.strip().splitlines() or [""])[-1] or (r.stderr.strip().splitlines() or [""])[-1]
    return r.returncode, line[:300]


def _attempts_file() -> Path:
    return _sessions_dir() / "signin-attempts.json"


def _attempts() -> dict:
    try:
        data = json.loads(_attempts_file().read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _record_attempt(key: str, code: int, line: str) -> None:
    data = _attempts()
    data[key] = {"at": time.time(), "code": code, "line": line}
    f = _attempts_file()
    f.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    f.write_text(json.dumps(data, indent=1))


def _preflight_login(profile: dict) -> str | None:
    """Prove each ios/web login's session works; sign in once if it does not.
    A problem naming the login and the reason, or None. Android logins run in
    _preflight_android, once the emulator is up and the build installed."""
    for login in _logins(profile):
        if login["surface"] == "android":
            continue
        label, surface = login["label"], login["surface"]
        who = f"{label} ({surface})"
        code, line = _run_signin(_signin_cmd(profile, login, probe=True), timeout=180)
        if code == 0:
            continue
        if code != 5:
            return f"needs sign-in as {who}: the session check failed, {SIGNIN_REASON.get(code, f'exit {code}')}: {line}"
        console.print(f"  [dim]{who}: {line}; signing in[/dim]")
        problem = _sign_in_once(profile, login)
        if problem:
            return problem
    return None


def _sign_in_once(profile: dict, login: dict, evidence: Path | None = None) -> str | None:
    """One automatic sign-in, unless the last one for this login failed less
    than SIGNIN_RETRY_S ago (Okta locks an account after repeated failures).
    The sign-in script itself submits the password at most once."""
    label, surface = login["label"], login["surface"]
    who = f"{label} ({surface})"
    key = f"{surface}:{label}"
    last = _attempts().get(key) or {}
    age = time.time() - float(last.get("at") or 0)
    if last and last.get("code") not in (0, *SIGNIN_NO_OKTA) and age < SIGNIN_RETRY_S:
        nxt = time.strftime("%H:%M", time.localtime(float(last["at"]) + SIGNIN_RETRY_S))
        return (f"needs sign-in as {who}: the last automatic sign-in {int(age // 60)} min ago ended "
                f"{SIGNIN_REASON.get(last.get('code'), 'exit ' + str(last.get('code')))} "
                f"({last.get('line', '')}); next try after {nxt}, to stay clear of an Okta lockout")
    code, line = _run_signin(_signin_cmd(profile, login, probe=False, evidence=evidence), timeout=300)
    _record_attempt(key, code, line)
    if code != 0:
        message = f"needs sign-in as {who}: automatic sign-in {SIGNIN_REASON.get(code, f'exit {code}')}: {line}"
        return _vault_signin_failure(login, message) if code == 4 else message
    console.print(f"  [dim]{who}: {line}[/dim]")
    return None


# The runner starts with --strict-mcp-config: only the servers below load.
# Without it every session also started all of the machine's other MCP servers
# (~55: plugins, claude.ai connectors, user servers), and under that load the
# run's own server missed Claude Code's 30 s connect timeout. The runner then
# had no case list and no way to record, and ended cleanly with nothing
# recorded: 156 cases across 16 runs between 2026-11-30 and 2026-12-10, every
# one of them with "testplan-uat ... failed" in the transcript's init event.
#
# Tool servers a leg's surfaces use, copied from where Claude Code itself
# would find them for the profile's cwd (local, then the repo's .mcp.json,
# then user), so the runner gets the same server it got before.
INHERITED_SERVERS = {"ios-simulator": "mobile", "playwright": "web_ui"}
# Connect timeout for the servers that do load (ms). npx-started servers
# can take longer than the 30 s default on a cold cache.
MCP_TIMEOUT_MS = "120000"


def _claude_json() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(base) / ".claude.json" if base else Path.home() / ".claude.json"


BOT_ROOT = Path(__file__).resolve().parents[3]


def _inherited_server(name: str, cwd: str) -> dict | None:
    """`name`'s MCP config as Claude Code would resolve it for `cwd`, or None."""
    def servers(path: Path, *keys: str) -> dict:
        try:
            node = json.loads(path.read_text())
            for k in keys:
                node = node.get(k) or {}
            return node.get("mcpServers") or {} if isinstance(node, dict) else {}
        except (OSError, ValueError, AttributeError):
            return {}
    # Last: this bot's own project scope. A product repo with no simulator
    # server of its own (agent-coach) used to get one from the full inherited
    # set; the strict config (n28) must not take it away.
    for found in (servers(_claude_json(), "projects", cwd), servers(Path(cwd) / ".mcp.json"),
                  servers(_claude_json()), servers(_claude_json(), "projects", str(BOT_ROOT))):
        if isinstance(found.get(name), dict):
            return found[name]
    return None


# Backend checks (src/app/backend_check.py): the runner reads non-production
# Loki logs through the user's Grafana MCP server, with these tools only.
BACKEND_LOG_TOOLS = ("query_loki_logs", "list_loki_label_values")


def _grafana_url(spec: dict) -> str:
    headers = spec.get("headers") or {}
    for k, v in headers.items():
        if str(k).lower() == "x-grafana-url":
            return str(v).rstrip("/").lower()
    env = spec.get("env") or {}
    return str(env.get("GRAFANA_URL") or "").rstrip("/").lower()


def backend_logs(profile: dict) -> tuple[str | None, dict | None, str]:
    """(server name, its config, why there is none) for the leg's log reads.

    Handed over only when UAT_BACKEND_LOGS_MCP names a server in the user's
    Claude config whose Grafana URL is UAT_BACKEND_LOGS_GRAFANA_URL, so a
    server pointing at production Grafana is never given to a runner. A
    profile may opt out with "backend_logs": false.
    """
    name = (settings.uat_backend_logs_mcp or "").strip()
    want = (settings.uat_backend_logs_grafana_url or "").strip().rstrip("/").lower()
    if profile.get("backend_logs") is False:
        return None, None, "this runner profile turns backend log checks off"
    if not name:
        return None, None, "UAT_BACKEND_LOGS_MCP is not set, so no leg has log access"
    if not want:
        return None, None, "UAT_BACKEND_LOGS_GRAFANA_URL is not set, so the log server cannot be confirmed non-production"
    if re.search(r"prod", name, re.I) and not re.search(r"npe|nonprod|non-prod", name, re.I):
        return None, None, f"{name} looks like a production server; backend checks read non-production logs only"
    spec = _inherited_server(name, os.path.expanduser(profile.get("cwd") or "")) or {}
    if not spec:
        return None, None, f"{name} is not in the Claude config"
    got = _grafana_url(spec)
    if got != want:
        return None, None, (f"{name} points at {got or 'an unknown Grafana'}, not {want}; "
                            "backend checks read non-production logs only")
    return name, spec, ""


def _mcp_servers(profile: dict, env_vars: dict) -> dict:
    """The leg's MCP config: this repo's results server, plus the tool servers
    its surfaces use. A profile with a web login gets its own isolated
    Playwright server on that login's session file: the shared persistent
    profile (Ram's) is never opened by a runner that has stored logins."""
    servers = {MCP_NAME: {"command": _mcp_command(), "args": [], "env": env_vars}}
    web = _web_login(profile)
    if web:
        servers[UAT_BROWSER] = {"command": "npx", "args": [
            "-y", "@playwright/mcp@latest", "--isolated",
            "--storage-state", str(session_file(web["label"])),
            "--viewport-size", "1440x900"], "env": {}}
    cwd = os.path.expanduser(profile.get("cwd") or "")
    surfaces = set(profile.get("surfaces") or [])
    for name, surface in INHERITED_SERVERS.items():
        if surface not in surfaces or (name == "playwright" and web) or not cwd:
            continue
        if name == "ios-simulator" and _leg_android(profile):
            # An Android leg's device is its emulator, driven through the
            # android_* tools. The iOS simulator server would reach every
            # simulator on the machine, runner-only ones included.
            continue
        spec = _inherited_server(name, cwd)
        if spec:
            servers[name] = spec
            if spec.get("command") and not shutil.which(spec["command"]):
                # It will fail to connect, and the runner records its cases
                # blocked; say why where the dispatcher's log shows it.
                console.print(f"  [yellow]{name}: {spec['command']} is not on PATH; "
                              f"the runner will not have {name}[/yellow]")
    logs, spec, _ = backend_logs(profile)
    if logs and spec:
        servers[logs] = spec
    return {"mcpServers": servers}


def _rotate(stream: Path) -> None:
    """Keep an earlier round's transcript: the retry round used to overwrite
    it, which hid why the first round recorded nothing."""
    if not stream.exists() or not stream.stat().st_size:
        return
    n = 1
    while (old := stream.with_name(f"{stream.stem}.{n}{stream.suffix}")).exists():
        n += 1
    stream.rename(old)


# Context keys the dispatcher uses that the runner has no use for.
PROMPT_SKIP_CONTEXT = frozenset({"apk_source", "android_port", "android_keep_running", "android_build",
                                 "android_signed_out_markers"})


def _leg_android(profile: dict) -> dict | None:
    """The leg's own Android emulator, when its profile names an AVD: avd,
    port, serial, package, and the build the dispatcher installed."""
    ctx = profile.get("context") or {}
    avd = str(ctx.get("android_avd") or "").strip()
    if not avd:
        return None
    try:
        port = int(ctx.get("android_port") or android.DEFAULT_PORT)
    except (TypeError, ValueError):
        port = android.DEFAULT_PORT
    return {"avd": avd, "port": port, "serial": android.serial_for(port),
            "package": str(ctx.get("android_package") or "").strip(), "build": ctx.get("android_build")}


def _leg_udid(profile: dict) -> str:
    """The leg's simulator: a mobile leg is one whose profile names one."""
    return str((profile.get("context") or {}).get("simulator_udid") or "").strip()


def tool_flags(profile: dict) -> list[str]:
    """The leg's --allowedTools/--disallowedTools. sim_settings is part of the
    results server, so only a mobile leg may call it."""
    allowed, denied = [f"mcp__{MCP_NAME}"], []
    if _web_login(profile):
        allowed.append(f"mcp__{UAT_BROWSER}")
        denied.append("mcp__playwright")
    if not _leg_udid(profile):
        denied.append(f"mcp__{MCP_NAME}__sim_settings")
    logs, _, _ = backend_logs(profile)
    if logs:
        # Two read tools, nothing else from that server (dontAsk denies the rest).
        allowed += [f"mcp__{logs}__{t}" for t in BACKEND_LOG_TOOLS]
    return ["--allowedTools", *allowed] + (["--disallowedTools", *denied] if denied else [])


def _reset_sim(udid: str, when: str) -> dict | None:
    """Restore the simulator's accessibility defaults. Never raises: a leg is
    not failed for this, but the dispatcher's log says so."""
    if not udid or not shutil.which("xcrun"):
        return None
    try:
        res = sim_settings.reset(udid)
    except (OSError, subprocess.SubprocessError) as e:
        res = {"error": "not_applied", "failed": {"reset": f"{type(e).__name__}: {e}"}}
    if res.get("error"):
        console.print(f"  [yellow]simulator settings not restored {when}: {res.get('failed')}[/yellow]")
    return res


def run_leg(run: dict, leg: str, profile: dict, *, wall_clock_min: int, budget_usd: float | None) -> dict:
    """Run one leg's agent to completion (or the wall-clock cap) and return
    what finalize needs. Never raises for a runner failure: it is reported."""
    evidence = Path(run["evidence_dir"])
    evidence.mkdir(parents=True, exist_ok=True)
    env_vars = {"TESTPLAN_API_URL": _api(), "UAT_RUN_ID": str(run["run_id"]), "UAT_LEG": leg,
                "UAT_ATTEMPT_ID": run.get("legs", {}).get(leg, {}).get("attempt_id", ""),
                "UAT_EVIDENCE_DIR": str(evidence),
                "UAT_HTTP_ALLOWED_HOSTS": ",".join(profile.get("http_allowed_hosts") or []),
                "UAT_HTTP_ALLOWED_METHODS": ",".join(m.upper() for m in profile.get("http_allowed_methods") or []),
                # The send guard (src/app/send_guard.py): http_request refuses
                # anything that could email or text a real person.
                "UAT_HTTP_SEND_GUARD": "1" if profile.get("http_send_guard") else "",
                "UAT_HTTP_REFUSED_PATHS": json.dumps(profile["http_refused_paths"])
                if profile.get("http_refused_paths") else ""}
    logs, _, logs_why = backend_logs(profile)
    env_vars["UAT_BACKEND_LOGS"] = logs or ""
    env_vars["UAT_BACKEND_LOGS_WHY"] = logs_why
    udid = _leg_udid(profile)
    if udid:
        env_vars[sim_settings.ENV_UDID] = udid
    droid = _leg_android(profile)
    if droid:
        env_vars[android.ENV_SERIAL] = droid["serial"]
        env_vars[android.ENV_PACKAGE] = droid["package"]
        if android.tool_path("adb"):
            env_vars[android.ENV_ADB] = android.tool_path("adb")
    mcp_config = evidence / f"mcp-{leg}.json"
    mcp_config.write_text(json.dumps(_mcp_servers(profile, env_vars), indent=1))
    stream = evidence / f"stream-{leg}.jsonl"
    _rotate(stream)
    cmd = ["claude", "-p", build_prompt(run, leg, profile),
           "--agent", profile["agent"],
           "--permission-mode", "dontAsk", "--permission-prompts", "none",
           "--settings", os.path.expanduser(profile["settings"]),
           "--mcp-config", str(mcp_config), "--strict-mcp-config",
           *tool_flags(profile),
           "--output-format", "stream-json", "--verbose"]
    proc_env = {**headless_env(), "MCP_TIMEOUT": os.environ.get("MCP_TIMEOUT") or MCP_TIMEOUT_MS}
    web = _web_login(profile)
    if web:
        # web-record.sh reads the same session for walkthrough videos.
        proc_env["UAT_WEB_STORAGE_STATE"] = str(session_file(web["label"]))
    if profile.get("model"):
        cmd += ["--model", profile["model"]]
    # A leg starts and ends at the defaults: an accessibility case that set
    # accessibility-extra-extra-extra-large must not carry into the next run.
    _reset_sim(udid, "before the leg")
    started = time.monotonic()
    with stream.open("w") as out, open(os.devnull) as devnull:
        proc = subprocess.Popen(cmd, cwd=os.path.expanduser(profile["cwd"]), stdin=devnull,
                                stdout=out, stderr=subprocess.STDOUT, env=proc_env)
        _post(f"/uat-runs/{run['run_id']}/legs/{leg}/start",
              {"attempt_id": env_vars["UAT_ATTEMPT_ID"], "pid": proc.pid, "host": socket.gethostname(), "model": profile.get("model")})
        console.print(f"  [dim]pid {proc.pid}, transcript {stream}[/dim]")
        capped = False
        try:
            proc.wait(timeout=wall_clock_min * 60)
        except subprocess.TimeoutExpired:
            capped = True
            console.print(f"  [yellow]wall-clock cap of {wall_clock_min} min reached: stopping[/yellow]")
            proc.send_signal(signal.SIGINT)  # first, so a recording can finalize
            try:
                proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=30)
    duration = round(time.monotonic() - started, 1)
    _reset_sim(udid, "after the leg")
    final = _last_result(stream)
    cost = float(final.get("total_cost_usd") or 0.0)
    info = {
        "exit_code": proc.returncode, "duration_s": duration, "cost_usd": cost,
        "session_id": final.get("session_id"),
        "permission_denials": final.get("permission_denials") or [],
        **explain_leg(stream, proc.returncode),
    }
    if capped:
        info["missing_code"] = "dropped_time_cap"
        info["detail"] = f"wall-clock cap of {wall_clock_min} min reached"
    if budget_usd is not None and cost > budget_usd:
        info["budget_alert"] = f"leg cost ${cost:.2f}, over the ${budget_usd:.2f} run budget"
    # Results the runner spooled while the backend was away go in before the
    # leg closes, so finalize does not fill their cases as aborted.
    replay_env = {"api": _api(), "run_id": str(run["run_id"]), "leg": leg, "evidence": str(evidence),
                  "hosts": set()}
    info["replayed"] = asyncio.run(uat_mcp.replay(replay_env))
    return info


def _preflight_device(profile: dict) -> str | None:
    """Boot the profile's simulator if it names one and prove the runner can
    drive it. A problem, or None."""
    udid = (profile.get("context") or {}).get("simulator_udid")
    if not udid:
        return None
    if not shutil.which("xcrun"):
        return "xcrun is not on PATH, so the simulator cannot be booted"
    try:
        # Fails harmlessly when already booted; bootstatus is the real check.
        subprocess.run(["xcrun", "simctl", "boot", udid], capture_output=True, timeout=120)
        r = subprocess.run(["xcrun", "simctl", "bootstatus", udid, "-b"],
                           capture_output=True, text=True, timeout=300)
    except subprocess.TimeoutExpired:
        return f"simulator {udid} did not finish booting within 5 min"
    if r.returncode != 0:
        return f"simulator {udid} did not boot: {(r.stderr or r.stdout).strip()[-200:]}"
    return _preflight_driver(udid)


# The runner drives the simulator through idb (the ios-simulator MCP shells out
# to it), so "booted" is not "usable". launchd ends each dispatcher tick by
# killing its process group, idb_companion included, while idb's own state file
# (/tmp/idb/state) keeps the dead companion's socket. The next runner's every
# ui call then fails with "Failed to connect to companion ... No such file",
# which cost 147 cases across 16 runs between 2026-11-20 and 2026-12-11, at
# ~$1.50 a leg, before this check existed.
IDB_PROBE = ["ui", "describe-all"]


def _idb(args: list[str], udid: str | None = None, timeout: int = 60) -> subprocess.CompletedProcess:
    cmd = ["idb", *args] + (["--udid", udid] if udid else [])
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def _preflight_driver(udid: str) -> str | None:
    """Make the call the runner will make. On failure, let idb prune companions
    it can no longer reach (`list-targets` does) and try once more: the next
    call then starts a fresh companion. A problem, or None."""
    if not shutil.which("idb"):
        return f"idb is not on PATH, so the runner cannot drive simulator {udid}"
    try:
        r = _idb(IDB_PROBE, udid)
        if r.returncode == 0:
            return None
        _idb(["list-targets"])
        r = _idb(IDB_PROBE, udid)
    except subprocess.TimeoutExpired:
        return f"simulator {udid} is booted but idb did not answer within a minute"
    if r.returncode == 0:
        console.print(f"  [dim]idb companion for {udid} was stale; restarted[/dim]")
        return None
    return (f"simulator {udid} is booted but idb cannot drive it: "
            f"{(r.stderr or r.stdout).strip()[-200:]}")


def _leg_build(run: dict, profile: dict) -> tuple[str | None, str | None]:
    """(repo, merge commit) of the run's build for the profile's repos."""
    repos = profile.get("repos") or []
    for b in run.get("builds") or []:
        if b.get("repo") in repos:
            return b.get("repo"), b.get("merge_commit")
    return (repos[0] if repos else None), None


def _android_log(run: dict) -> Path:
    return Path(run["evidence_dir"]) / "android-emulator.log"


def _preflight_android(run: dict, profile: dict) -> tuple[dict | None, dict | None]:
    """Boot the leg's own emulator, pull the build to test and install it.

    (problem, ready): problem is {"code", "detail"} for finalize (a Not Run
    code: waiting_for_build when the change is not built yet, otherwise
    blocked_environment); ready is the profile with the installed build in
    its context, for the leg. Never touches another emulator: boot and stop
    check the AVD on the profile's own port by name.
    """
    droid = _leg_android(profile)
    if not droid:
        return None, None
    from ...app import android_apk
    from ...app.github_client import GitHubClient

    repo, merge = _leg_build(run, profile)
    source = (profile.get("context") or {}).get("apk_source") or {}
    try:
        apk = asyncio.run(android_apk.pull(source, repo=repo, merge_commit=merge, package=droid["package"],
                                           github=GitHubClient() if settings.github_token else None))
    except android_apk.ApkUnavailable as e:
        # A wait names its repo first, as the run's waiting reason reads it.
        detail = e.detail if e.code == "waiting_for_build" else f"preflight: {e.detail}"
        return {"code": e.code, "detail": detail}, None
    try:
        booted = android.boot(droid["avd"], droid["port"], log=_android_log(run))
        # Network included: an earlier leg that died offline left airplane mode on.
        reset = android.reset_settings(booted["serial"], log_dir=run["evidence_dir"], source="leg start")
        if reset.get("network_restored"):
            console.print(f"  [yellow]{booted['serial']}: network was {reset['network_restored']['was']} "
                          "at leg start; restored online[/yellow]")
        version = android.install(booted["serial"], apk.path, droid["package"])
    except (android.AndroidError, subprocess.TimeoutExpired, OSError) as e:
        _stop_android(profile, run["evidence_dir"])
        return {"code": "blocked_environment", "detail": f"preflight: {e}"}, None
    login = _android_login(profile)
    if login:
        # Always fresh: the app's and the browser's data are cleared, then one sign-in.
        console.print(f"  [dim]{login['label']} (android): signing in[/dim]")
        problem = _sign_in_once(profile, login, evidence=Path(run["evidence_dir"]))
        if problem:
            _stop_android(profile, run["evidence_dir"])
            return {"code": "blocked_environment", "detail": f"preflight: {problem}"}, None
    unhealthy = android_health(booted["serial"], droid["package"], profile)
    if unhealthy:
        _stop_android(profile, run["evidence_dir"])
        return {"code": "blocked_environment", "detail": f"preflight: {unhealthy}"}, None
    shown = " ".join(x for x in (version.get("version_name"), f"({version['version_code']})"
                                 if version.get("version_code") else None) if x)
    build = f"{droid['package']} {shown or 'version unknown'} from {apk.describe()}"
    console.print(f"  [dim]{droid['serial']} ({droid['avd']}): installed {build}[/dim]")
    ctx = {**(profile.get("context") or {}), "android_build": build}
    return None, {**profile, "context": ctx}


def _stop_android(profile: dict, evidence_dir: str | None = None) -> str | None:
    """Reset the leg's own emulator (network back online included) and shut it
    down, unless the profile keeps it running. Never raises; the dispatcher's
    log says what happened. A line for the leg's detail when the network had
    to be restored, or the restore failed; otherwise None."""
    droid = _leg_android(profile)
    if not droid:
        return None
    note = None
    try:
        # Only the profile's own AVD, and only when it answers: a boot that
        # failed has nothing to reset, and the next leg start restores anyway.
        mine = android.avd_name(droid["serial"]) == droid["avd"]
        reset = android.reset_settings(droid["serial"], log_dir=evidence_dir, source="leg end") if mine else {}
        restored = reset.get("network_restored")
        if restored:
            note = (f"android network was {restored['was']} at leg end; restored {restored['now']}"
                    + (f" (reset: {reset['failed']})" if reset.get("failed") else ""))
    except (android.AndroidError, subprocess.TimeoutExpired, OSError) as e:
        note = f"android reset at leg end failed, network may still be offline: {type(e).__name__}: {e}"
        android.note_network(evidence_dir, droid["serial"], f"leg end: {note}")
    if note:
        console.print(f"  [yellow]{droid['serial']}: {note}[/yellow]")
    if (profile.get("context") or {}).get("android_keep_running"):
        return note
    try:
        problem = android.stop(droid["avd"], droid["port"])
    except (android.AndroidError, subprocess.TimeoutExpired, OSError) as e:
        problem = f"{type(e).__name__}: {e}"
    if problem:
        console.print(f"  [yellow]emulator not stopped: {problem}[/yellow]")
    return note


# Seconds the app gets to draw its first screen before the health probe reads it.
ANDROID_SETTLE_S = 6


def android_health(serial: str, package: str, profile: dict) -> str | None:
    """Prove the runner could drive the installed app: it launches, its screen
    can be read, and (when the profile names what its sign-in screen shows,
    context.android_signed_out_markers) it is not signed out. A problem, or None.
    A signed-out app would fail every case with 'needs sign-in'; this closes
    the leg once, as environment, before a runner is paid to find out."""
    try:
        r = android.adb(serial, "shell", "monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1",
                        timeout=30)
        if r.returncode != 0 or "No activities found" in (r.stdout or ""):
            return f"{package} did not launch on {serial}: {' '.join((r.stdout or r.stderr or '').split())[-160:]}"
        time.sleep(ANDROID_SETTLE_S)
        elements = android.describe(serial)
    except android.SignInScreen as e:
        return f"needs sign-in on Android: {package} opened a sign-in page ({e})"
    except (android.AndroidError, subprocess.TimeoutExpired, OSError) as e:
        return f"{serial}: the app's screen cannot be read ({e}), so the runner could not drive it"
    if not elements:
        return f"{serial}: {package} launched but its screen shows no elements"
    for marker in (profile.get("context") or {}).get("android_signed_out_markers") or []:
        if android.find(elements, text=str(marker)) or android.find(elements, desc=str(marker)):
            return f"needs sign-in on Android: {package} opened on its sign-in screen ({marker!r} on screen)"
    return None


# ------------------------------------------------------------ shared account guard


def guard_accounts() -> tuple[list[dict], str | None]:
    """(protected accounts, config problem)."""
    try:
        return account_guard.load_accounts(), None
    except account_guard.GuardConfigError as e:
        return [], f"protected accounts: {e}"


def guarded_accounts(profile: dict, accounts: list[dict]) -> list[dict]:
    """The protected accounts this leg's runner is signed in as and that have
    a read path: the ones it could change and we can check."""
    labels = {x["label"] for x in _logins(profile)}
    return [a for a in accounts if a.get("read") and a["read"]["login"] in labels]


def guard_snapshot(accounts: list[dict]) -> dict:
    if not accounts:
        return {}
    scripts = str(BOT_ROOT / "agents" / "qa-runner" / "scripts")
    return account_guard.snapshot(accounts, reader=lambda a: account_guard.run_reader(
        account_guard.read_command(a, scripts, session_file)))


def _guard_after(run: dict, leg: str, accounts: list[dict], before: dict, before_file: Path | None,
                 info: dict) -> None:
    """Read the accounts again, compare, and put the result on the leg."""
    after = guard_snapshot(accounts)
    account_guard.save_values(run["evidence_dir"], f"{leg}-after", after)
    result = account_guard.verify(before, after)
    info["account_guard"] = {**result, "before": account_guard.public(before),
                             "after": account_guard.public(after)}
    line = account_guard.summary_line(result, before_file)
    if line:
        console.print(f"  [bold red]{line}[/bold red]")
        info["detail"] = "; ".join(x for x in (info.get("detail"), line) if x)
    for u in result["unverified"]:
        console.print(f"  [yellow]account {u['alias']} not checked: {u['why']}[/yellow]")
    if result["checked"] and not result["changed"]:
        console.print(f"  [dim]accounts unchanged: {', '.join(result['checked'])}[/dim]")


def run_pending_legs(run: dict, profiles: dict, legs: list[str] | None = None) -> dict:
    """Run every pending leg of `run` (or just `legs`), close each, return the run.

    A leg whose profile or device is not ready is closed with every case it
    owes as blocked_environment, naming the problem. Exits (typer.Exit) only
    when results are still spooled and the backend is not taking them.
    """
    view = run
    for name in legs or list(run["legs"]):
        attempt = run["legs"][name].get("attempt_id")
        state = run["legs"][name].get("status")
        if state in ("finished", "failed"):
            continue
        if state in ("running", "finalizing"):
            # A runner already ran (or died) on this leg: its spooled results
            # go in and the leg closes. Its unfinished cases get the retry round.
            console.print(f"\n[bold]Leg {name}[/bold] (runner already started: replaying and closing)")
            rep = asyncio.run(uat_mcp.replay({"api": _api(), "run_id": str(run["run_id"]), "leg": name,
                                              "evidence": run["evidence_dir"], "hosts": set()}))
            if rep["still_spooled"]:
                _fail(f"{rep['still_spooled']} result(s) still spooled; the backend is not taking them.")
            seen = explain_leg(Path(run["evidence_dir"]) / f"stream-{name}.jsonl", None)
            view = _post(f"/uat-runs/{run['run_id']}/legs/{name}/finalize",
                         {"attempt_id": attempt, "exit_code": -1, "missing_detail": seen["missing_detail"],
                          "detail": "closed on resume after the runner exited"
                          + (f"; {seen['detail']}" if seen["detail"] else "")})
            continue
        raw = profiles.get(name) or {}
        # The leg runs as its profile reads in the run's environment (n43).
        profile = profile_for_env(raw, run.get("test_env"))
        console.print(f"\n[bold]Leg {name}[/bold]" + (f" on {run['test_env']}" if run.get("test_env") else ""))
        accounts, guard_problem = guard_accounts()
        problem = (profile_env_problem(name, raw, run.get("test_env"))
                   or _check_profile(name, profile) or _check_logins(name, profile) or guard_problem
                   or _preflight_device(profile) or _preflight_login(profile))
        if problem:
            console.print(f"  [red]{problem}[/red]")
            view = _post(f"/uat-runs/{run['run_id']}/legs/{name}/finalize",
                         {"attempt_id": attempt, "exit_code": -1, "missing_code": "blocked_environment",
                          "detail": f"preflight: {problem}"})
            continue
        # Before the emulator boots or the build is pulled: an expired Vault
        # login is vault_expired, never a sign-in "unreachable".
        vault = vault_problem(profile)
        droid_problem = vault and {**vault, "detail": f"preflight: {vault['detail']}"}
        ready = None
        if not droid_problem:
            droid_problem, ready = _preflight_android(run, profile)
        if droid_problem:
            console.print(f"  [red]{droid_problem['detail']}[/red]")
            view = _post(f"/uat-runs/{run['run_id']}/legs/{name}/finalize",
                         {"attempt_id": attempt, "exit_code": -1, "missing_code": droid_problem["code"],
                          "detail": droid_problem["detail"]})
            continue
        guarded = guarded_accounts(profile, accounts)
        before = guard_snapshot(guarded)
        before_file = account_guard.save_values(run["evidence_dir"], f"{name}-before", before) if guarded else None
        net_note = None
        try:
            info = run_leg(run, name, ready or profile, wall_clock_min=settings.uat_leg_wall_clock_min,
                           budget_usd=run.get("budget_usd") or settings.uat_run_budget_usd)
        finally:
            if ready:
                net_note = _stop_android(profile, run["evidence_dir"])
        if net_note:
            info["detail"] = "; ".join(x for x in (info.get("detail"), net_note) if x)
        if guarded:
            _guard_after(run, name, guarded, before, before_file, info)
        rep = info.pop("replayed")
        if rep["sent"] or rep["refused"] or rep["still_spooled"]:
            console.print(f"  spool replay: {rep['sent']} sent, {len(rep['refused'])} refused, "
                          f"{rep['still_spooled']} still spooled")
        if rep["still_spooled"]:
            _fail(f"{rep['still_spooled']} result(s) are still spooled in {run['evidence_dir']}/results.jsonl "
                  f"and the backend is unreachable. The leg was not closed; once the backend is back run "
                  f"`testplan uat-run {run['ticket_key']} --run {run['run_id']}` (spooled results are "
                  "replayed, nothing reruns).")
        view = _post(f"/uat-runs/{run['run_id']}/legs/{name}/finalize", {**info, "attempt_id": attempt})
    return view


def _summary(view: dict) -> None:
    c = view.get("counts") or {}
    console.print(f"\n[bold]Run {view['run_id']}[/bold] {view['ticket_key']} plan {view['plan_id']} "
                  f"v{view['plan_version']}: [bold]{view['status']}[/bold]"
                  + (f" — {view['status_reason']}" if view.get("status_reason") else ""))
    console.print(f"  passed {c.get('passed', 0)}, failed {c.get('failed', 0)}, not run {c.get('not_run', 0)}")
    reasons = Counter((x["result"].get("not_run") or {}).get("code") for x in view["cases"]
                      if x.get("result") and x["result"]["status"] == "not_run")
    for code, n in reasons.most_common():
        console.print(f"    not run {code}: {n}")
    for x in view["cases"]:
        if x.get("result") and x["result"]["status"] == "failed":
            console.print(f"  [red]FAIL[/red] {x['id']} {x['title']}")
    for name, leg in (view.get("legs") or {}).items():
        denials = leg.get("permission_denials") or []
        console.print(f"  leg {name}: {leg.get('status')}, ${float(leg.get('cost_usd') or 0):.2f}, "
                      f"{leg.get('duration_s') or 0}s, {len(denials)} permission denial(s)"
                      + (f" — {leg['detail']}" if leg.get("detail") else ""))
        if leg.get("budget_alert"):
            console.print(f"  [bold yellow]budget alert:[/bold yellow] {leg['budget_alert']}")
    console.print(f"  evidence: {view.get('evidence_dir')}")
    if view["status"] in ("queued", "waiting_for_build"):
        console.print("  [dim]The dispatcher picks it up next (`testplan uat-dispatch --once`, or its "
                      "launchd job).[/dim]")


def uat_run(
    ticket_key: Annotated[str, typer.Argument(help="Ticket whose live plan to run")],
    leg: Annotated[str | None, typer.Option("--leg", help="Run only this runner profile's leg")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Tell the runner it is a dry run")] = False,
    route_only: Annotated[bool, typer.Option("--route-only", help="Start the run and show routing; launch no runner")] = False,
    resume: Annotated[int | None, typer.Option("--run", help="Resume this run: replay spooled results, close legs a runner already ran, launch pending ones")] = None,
    repost: Annotated[int | None, typer.Option("--repost", help="Re-post this approved run: re-make its video and edit its Jira comment in place")] = None,
    env: Annotated[str | None, typer.Option("--env", help="Test this environment instead of UAT_TEST_ENV (e.g. staging): builds are read there and each leg uses its profile's envs override")] = None,
):
    """
    Run a ticket's live plan with the headless UAT runner, ending awaiting review.

    Examples:
        testplan uat-run PROJ-123
        testplan uat-run PROJ-123 --leg mobile
        testplan uat-run PROJ-123 --route-only
        testplan uat-run PROJ-123 --env staging
        testplan uat-run PROJ-123 --run 42
        testplan uat-run PROJ-123 --repost 42
    """
    if repost is not None:
        run = _get(f"/uat-runs/{repost}")
        if run["ticket_key"] != ticket_key.upper():
            _fail(f"run {repost} is for {run['ticket_key']}, not {ticket_key.upper()}")
        console.print(f"Re-posting run {repost} on {run['ticket_key']} (making the video can take a few minutes)…")
        view = _post(f"/uat-runs/{repost}/repost", {}, timeout=900)
        t = view.get("tracker") or {}
        v = t.get("video") or {}
        console.print(f"  outcome: {t.get('outcome')}" + (f" — {t.get('error')}" if t.get("error") else ""))
        if v:
            where = v.get("link") or (f"attached ({v.get('name')})" if v.get("attachment_id") else None)
            console.print(f"  video: {where or v.get('error') or ('too large: ' + str(v.get('bytes')))}"
                          + (f" [yellow](Drive failed, used Jira: {v['fallback_reason']})[/yellow]"
                             if v.get("fallback_reason") else ""))
        return
    try:
        profiles = load_profiles()
    except RunRefused as e:
        _fail(e.message)
    if resume is not None:
        run = _get(f"/uat-runs/{resume}")
        if run["ticket_key"] != ticket_key.upper():
            _fail(f"run {resume} is for {run['ticket_key']}, not {ticket_key.upper()}")
        if run["status"] != "running":
            _summary(run)
            return
    else:
        console.print(f"Starting a run for {ticket_key.upper()}" + (f" on {env}" if env else "")
                      + " (reading its PRs and builds)…")
        payload = {"ticket_key": ticket_key, "dry_run": dry_run, "budget_usd": settings.uat_run_budget_usd}
        if env:
            payload["test_env"] = env
        run = _post("/uat-runs", payload, timeout=180)
    for b in run["builds"]:
        console.print(f"  build {b['repo']}: {b['status']}" + (f" — {b['detail']}" if b.get("detail") else ""))
    for name, l in run["legs"].items():
        console.print(f"  leg {name}: {len(l['case_ids'])} case(s), agent {l.get('agent')}")
    routed_out = Counter((c.get("routed_not_run") or {}).get("code") for c in run["cases"] if c.get("routed_not_run"))
    for code, n in routed_out.most_common():
        console.print(f"  not runnable now — {code}: {n}")

    legs = [leg] if leg else list(run["legs"])
    if leg and leg not in run["legs"]:
        _fail(f"run {run['run_id']} has no leg {leg!r} (has: {', '.join(run['legs']) or 'none'})")
    if route_only or run["status"] != "running":
        if run["status"] == "running":
            console.print(f"\n[dim]--route-only: run {run['run_id']} left running; launch with "
                          f"`testplan uat-run {run['ticket_key']} --run {run['run_id']}`, or cancel with "
                          f"POST /uat-runs/{run['run_id']}/cancel[/dim]")
        _summary(run)
        return
    _summary(run_pending_legs(run, profiles, legs))

