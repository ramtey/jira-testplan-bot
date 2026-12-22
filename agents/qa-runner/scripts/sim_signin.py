"""Fixed iOS sign-in driver for sim-signin.sh. Never edited or run by the runner.

    python3.13 -I sim_signin.py signin <udid> <bundle_id> <account>   (password on stdin)
    python3.13 -I sim_signin.py probe  <udid> <bundle_id>

Types into the identifier-first web sign-in sheet (Okta-style) the app opens
(Login -> system alert Continue -> username -> Next -> password -> Verify) and
waits for the signed-in home. It never boots, erases or installs anything. It
terminates the app and launches it fresh, so a screen the previous leg left
behind (a file's checklist, say) cannot hide home or Login: a plain launch
resumes where the app was (p3, runs 286-291).

App-specific screen markers come from the environment (sim-signin.sh loads
them from qa-runner.env):
  QA_RUNNER_IOS_HOME_MARKERS   comma-separated accessibility ids or labels, any
                               one of which means "signed-in home" (required)
  QA_RUNNER_IOS_LOGIN_ANCHOR   label of the button just before an UNLABELED
                               Login button, for apps that ship one (optional)
  QA_RUNNER_IOS_LAUNCH_WAIT    seconds to wait for home or Login after each
                               launch (optional, default 30)

Screen reads and taps use the idb CLI (nothing secret in them). The password is
typed through idb's Python client inside this process, so it is never in any
process's argv, env, a file or this script's output.

Prints one line. Exit: 0 ok (signed in, or already was), 2 challenge (MFA or
extra factor), 3 rejected, 4 unreachable / unknown screen, 5 needs sign-in
(probe), 1 usage, 6 idb missing.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import time

HOME_MARKERS = tuple(m.strip() for m in os.environ.get("QA_RUNNER_IOS_HOME_MARKERS", "").split(",") if m.strip())
LOGIN_ANCHOR = os.environ.get("QA_RUNNER_IOS_LOGIN_ANCHOR", "").strip()
CHALLENGE = re.compile(r"(verify with|okta verify|enter (the )?code|security question|"
                       r"select an authenticator|send (me )?(a )?(code|push)|set up (multifactor|security methods))", re.I)
REJECTED = re.compile(r"(password is incorrect|unable to sign in|incorrect username or password|"
                      r"user is not assigned|account is locked|locked out)", re.I)
DISMISS = ("Not Now", "Don't Allow", "Later", "Skip")
LAUNCH_ATTEMPTS = 2


def _launch_wait() -> float:
    try:
        return max(1.0, float(os.environ.get("QA_RUNNER_IOS_LAUNCH_WAIT", "30")))
    except ValueError:
        return 30.0

SECRET = ""


def out(code: int, line: str) -> None:
    if SECRET:
        line = line.replace(SECRET, "***")
    print(line, flush=True)
    sys.exit(code)


def idb(udid: str, *args: str, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["idb", *args, "--udid", udid], capture_output=True, text=True, timeout=timeout)


def screen(udid: str) -> list[dict]:
    r = idb(udid, "ui", "describe-all")
    if r.returncode != 0:
        out(4, f"unreachable: idb could not read the screen ({(r.stderr or r.stdout).strip()[-160:]})")
    try:
        doc = json.loads(r.stdout)
    except ValueError:
        out(4, "unreachable: idb returned a screen this script cannot parse")
    if isinstance(doc, dict):  # newer formats wrap the element list
        doc = doc.get("elements") or doc.get("children") or []
    els = [e for e in doc if isinstance(e, dict)]
    if len(els) <= 1:
        # describe-all stops at the app: the ASWebAuthenticationSession (Okta)
        # sheet is out of process. describe-point still reaches into it, so scan
        # a column of points down the screen and keep each element once.
        els += scan_points(udid)
    return els


def scan_points(udid: str) -> list[dict]:
    seen, found = set(), []
    for y in range(80, 860, 16):
        r = idb(udid, "ui", "describe-point", "201", str(y), timeout=15)
        if r.returncode != 0:
            continue
        try:
            e = json.loads(r.stdout)
        except ValueError:
            continue
        if not isinstance(e, dict) or e.get("type") in (None, "Application", "Other", "Group"):
            continue
        key = (e.get("type"), json.dumps(e.get("frame"), sort_keys=True))
        if key not in seen:
            seen.add(key)
            found.append(e)
    return found


def label(e: dict) -> str:
    return str(e.get("AXLabel") or e.get("label") or "")


def ident(e: dict) -> str:
    return str(e.get("AXUniqueId") or e.get("identifier") or "")


def kind(e: dict) -> str:
    return str(e.get("type") or e.get("role_description") or "")


def find(els: list[dict], *, text: str | None = None, of_kind: str | None = None, uid: str | None = None) -> dict | None:
    for e in els:
        if uid and ident(e) != uid:
            continue
        if text and label(e).strip().lower() != text.lower():
            continue
        if of_kind and of_kind.lower() not in kind(e).lower():
            continue
        return e
    return None


def at_home(els: list[dict]) -> dict | None:
    """The signed-in home: any configured marker, as an accessibility id or a label."""
    for m in HOME_MARKERS:
        hit = find(els, uid=m) or find(els, text=m)
        if hit:
            return hit
    return None


def login_button(els: list[dict]) -> dict | None:
    """The Login button. Some welcome screens ship it with no accessibility
    label, so with QA_RUNNER_IOS_LOGIN_ANCHOR set, fall back to the first
    unlabeled button right after the anchor button (e.g. Create Account, Login)."""
    hit = find(els, text="Login") or find(els, text="Log In")
    if hit or not LOGIN_ANCHOR:
        return hit
    for i, e in enumerate(els):
        if label(e).strip().lower() == LOGIN_ANCHOR.lower() and "button" in kind(e).lower():
            for nxt in els[i + 1:i + 3]:
                if "button" in kind(nxt).lower() and not label(nxt).strip():
                    return nxt
    return None


def page_text(els: list[dict]) -> str:
    # Secure fields only ever carry bullets; skip them anyway.
    return " | ".join(label(e) for e in els if "secure" not in kind(e).lower() and label(e))


def tap(udid: str, e: dict) -> None:
    f = e.get("frame") or {}
    x = float(f.get("x", 0)) + float(f.get("width", 0)) / 2
    y = float(f.get("y", 0)) + float(f.get("height", 0)) / 2
    r = idb(udid, "ui", "tap", str(round(x)), str(round(y)))
    if r.returncode != 0:
        out(4, f"unreachable: tap on '{label(e) or kind(e)}' failed")


def wait_for(udid: str, pred, seconds: float, step: float = 1.0) -> tuple[list[dict], object]:
    end = time.monotonic() + seconds
    els: list[dict] = []
    while True:
        els = screen(udid)
        hit = pred(els)
        if hit or time.monotonic() >= end:
            return els, hit
        time.sleep(step)


def verdict(els: list[dict]) -> None:
    t = page_text(els)
    m = REJECTED.search(t)
    if m:
        out(3, f"rejected: {m.group(0)}")
    m = CHALLENGE.search(t)
    if m:
        out(2, f"challenge: {m.group(0)}")


async def type_secret(udid: str, text: str) -> None:
    from idb.grpc.management import ClientManager
    mgr = ClientManager(companion_path=shutil.which("idb_companion"))
    async with mgr.from_udid(udid) as client:
        await client.text(text)


def relaunch(udid: str, bundle: str) -> None:
    """Terminate, then launch: always a cold start. terminate fails when the app
    is not running, which is fine; a failed launch is not."""
    subprocess.run(["xcrun", "simctl", "terminate", udid, bundle], capture_output=True, text=True, timeout=60)
    time.sleep(1)  # let the old process go before launching a new one
    r = subprocess.run(["xcrun", "simctl", "launch", udid, bundle], capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        out(4, f"unreachable: simctl could not launch {bundle} ({(r.stderr or r.stdout).strip()[-160:]})")


def main() -> None:
    global SECRET
    args = sys.argv[1:]
    if not args or args[0] not in ("signin", "probe"):
        out(1, "usage: sim_signin.py signin|probe <udid> <bundle_id> [account]")
    mode = args[0]
    if (mode == "signin" and len(args) != 4) or (mode == "probe" and len(args) != 3):
        out(1, "usage: sim_signin.py signin|probe <udid> <bundle_id> [account]")
    udid, bundle = args[1], args[2]
    if not HOME_MARKERS:
        out(1, "usage: set QA_RUNNER_IOS_HOME_MARKERS (qa-runner.env) to the signed-in home's id or label")
    if not shutil.which("idb"):
        out(6, "idb is not on PATH")
    if mode == "signin":
        SECRET = sys.stdin.read().removesuffix("\n")
        if not SECRET:
            out(1, "usage: no password on stdin")

    booted = subprocess.run(["xcrun", "simctl", "list", "devices", "booted"], capture_output=True, text=True)
    if udid not in booted.stdout:
        out(4, f"unreachable: simulator {udid} is not booted (this script never boots one)")

    def home_or_login(els):
        if at_home(els):
            return "home"
        if login_button(els):
            return "login"
        d = next((find(els, text=t, of_kind="Button") for t in DISMISS if find(els, text=t, of_kind="Button")), None)
        if d:
            tap(udid, d)
        return None

    # A screen that is neither home nor Login stays "unreachable": it is never
    # read as signed in. One more cold start before giving up, and the line
    # names what each attempt saw.
    seen: list[str] = []
    state = None
    for _ in range(LAUNCH_ATTEMPTS):
        relaunch(udid, bundle)
        els, state = wait_for(udid, home_or_login, _launch_wait())
        if state:
            break
        seen.append(page_text(els)[:200])
    if state == "home":
        out(0, "ok: already signed in")
    if state == "login" and mode == "probe":
        out(5, "needs sign-in: the app shows Login")
    if state != "login":
        what = "unknown screen" if mode == "probe" else "no Login button"
        tries = " / then: ".join(f"({t})" for t in seen)
        out(4, f"unreachable: {what} after {LAUNCH_ATTEMPTS} cold launches {tries}")

    tap(udid, login_button(els))
    # ASWebAuthenticationSession asks "wants to use <domain> to sign in".
    els, cont = wait_for(udid, lambda e: find(e, text="Continue", of_kind="Button") or find(e, of_kind="TextField"), 20)
    if cont and "button" in kind(cont).lower():
        tap(udid, cont)

    els, field = wait_for(udid, lambda e: (verdict(e), find(e, of_kind="TextField"))[1], 30)
    if not field:
        out(4, f"unreachable: the Okta sheet never showed a username field ({page_text(els)[:200]})")
    tap(udid, field)
    time.sleep(1.5)  # the web sheet drops keystrokes sent before focus settles
    r = idb(udid, "ui", "text", sys.argv[4])  # the email: not a secret
    if r.returncode != 0:
        out(4, "unreachable: typing the username failed")
    # Submit with Return: once the keyboard is up, its toolbar covers Next.
    if idb(udid, "ui", "key", "40").returncode != 0:
        out(4, "unreachable: pressing Return on the username step failed")

    def secure_field(e):
        # Inside the Okta web sheet the field reports type TextField, subrole AXSecureTextField.
        return find(e, of_kind="SecureTextField") or next(
            (x for x in e if str(x.get("subrole") or "").endswith("SecureTextField")), None)

    els, pw = wait_for(udid, lambda e: (verdict(e), secure_field(e))[1], 30)
    if not pw:
        out(4, f"unreachable: no password field after Next ({page_text(els)[:200]})")
    tap(udid, pw)
    time.sleep(1.5)
    try:
        asyncio.run(type_secret(udid, SECRET))
    except Exception as e:  # noqa: BLE001 - idb errors name sockets, never typed text
        out(4, f"unreachable: typing the password failed ({type(e).__name__})")
    if idb(udid, "ui", "key", "40").returncode != 0:  # Return submits; Verify sits under the keyboard
        out(4, "unreachable: pressing Return on the password step failed")

    def landed(e):
        verdict(e)
        d = next((find(e, text=t, of_kind="Button") for t in DISMISS if find(e, text=t, of_kind="Button")), None)
        if d:
            tap(udid, d)
            return None
        return at_home(e)

    els, home = wait_for(udid, landed, 60, step=2)
    if not home:
        out(4, f"unreachable: not on the home screen 60s after Verify ({page_text(els)[:200]})")
    out(0, "ok: signed in")


if __name__ == "__main__":
    main()
