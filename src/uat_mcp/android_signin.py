"""Fixed Okta sign-in driver for an Android UAT leg's own emulator (n45).
Run by android-signin.sh (dispatcher preflight, `testplan uat-preflight
<profile> --sign-in`, `testplan uat-android-check <profile> --sign-in`);
never on the runner's allowlist.

    python -m uat_mcp.android_signin signin --serial S --avd A --package P [...]
        (stdin: two lines, the username then the password)
    python -m uat_mcp.android_signin probe  --serial S --avd A --package P [...]

The app's Login opens Okta in a Chrome Custom Tab. Android Chrome exposes the
values typed into a page, in plain text, in the accessibility tree, so while a
browser or sign-in page is in front nothing here reads the UI tree, takes a
screenshot or records: the page is driven blind by key events (Okta's widget
focuses its first field on each step) and what is in front is read from the
activity manager (package/activity names only). The app's own screens, before
the tab opens and after it closes, are read normally (android.describe, whose
guard refuses a sign-in surface).

Secrets: the credentials arrive on stdin and leave this process only on the
stdin of `adb shell` (`input text` runs on the emulator), never on the host's
argv, env, a file, a log or this script's output, which is passed through
redact() with both values masked.

Fresh sign-in only: before signing in, the app's data and every browser's data
are cleared (no stale app session, no Okta browser cookie), and every browser's
data is cleared again afterwards (no Okta session or saved password left behind
for a later screen read). One password submission per run, never retried.

Prints one line. Exit: 0 ok · 1 usage · 3 rejected (back on the app's sign-in
screen after submitting) · 4 unreachable / unknown screen / could not tell ·
5 needs sign-in (probe) · 6 no credentials on stdin.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Callable

try:  # as part of the package (tests, the dispatcher) or as `-m uat_mcp.android_signin`
    from . import android
except ImportError:  # pragma: no cover
    import android  # type: ignore[no-redef]

CHROME_FLAGS_FILE = "/data/local/tmp/chrome-command-line"
# Chrome reads this on a debuggable build (emulator images are): no first-run
# screens, so the Custom Tab opens straight on the sign-in page.
CHROME_FLAGS = "_ --disable-fre --no-default-browser-check --no-first-run"
NOTIFICATIONS = "android.permission.POST_NOTIFICATIONS"
DEFAULTS = {"login_text": "Login", "continue_text": "Continue", "signed_out_markers": ("Login",),
            "page_load_s": 8.0, "step_s": 6.0, "return_s": 60.0}


class Secrets:
    """The credentials, and the one place that masks them."""

    def __init__(self, username: str = "", password: str = "") -> None:
        self.username, self.password = username, password

    def redact(self, text: str) -> str:
        for value, mask in ((self.password, "***"), (self.username, "<username>")):
            if value:
                text = text.replace(value, mask)
        return text


def read_secrets(stream) -> Secrets:
    lines = stream.read().split("\n")
    user = lines[0].strip() if lines else ""
    pw = lines[1].rstrip("\r") if len(lines) > 1 else ""
    return Secrets(user, pw)


def typeable(text: str) -> str | None:
    """Why `input text` cannot type `text` exactly, or None."""
    if not text:
        return "empty"
    if "%s" in text:
        return "contains %s, which input text turns into a space"
    if any(ord(c) < 0x20 or ord(c) > 0x7E for c in text):
        return "contains a character input text cannot type"
    return None


def type_on_device(serial: str, text: str, run: android.Runner | None = None) -> bool:
    """Type `text` into the focused field. It travels on the stdin of `adb
    shell` (the host argv is only `adb -s <serial> shell`); on the emulator it
    is single-quoted, spaces as %s. Output is never returned or logged."""
    exe = android.tool_path("adb")
    if not exe:
        raise android.AndroidError("adb is not installed (Android SDK platform-tools)")
    quoted = "'" + text.replace(" ", "%s").replace("'", "'\\''") + "'"
    r = (run or android.RUN)([exe, "-s", serial, "shell"], input=f"input text {quoted}\nexit\n",
                             capture_output=True, text=True, timeout=30)
    return r.returncode == 0


class Driver:
    def __init__(self, serial: str, avd: str, package: str, *, main_activity: str = "",
                 login_text: str = DEFAULTS["login_text"], continue_text: str = DEFAULTS["continue_text"],
                 signed_out_markers=DEFAULTS["signed_out_markers"], home_markers=(),
                 page_load_s: float = DEFAULTS["page_load_s"], step_s: float = DEFAULTS["step_s"],
                 return_s: float = DEFAULTS["return_s"], evidence: Path | None = None,
                 run: android.Runner | None = None, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.serial, self.avd, self.package = serial, avd, package
        self.main_activity = main_activity
        self.login_text, self.continue_text = login_text, continue_text
        self.signed_out = tuple(m for m in signed_out_markers if m)
        self.home = tuple(m for m in home_markers if m)
        self.page_load_s, self.step_s, self.return_s = page_load_s, step_s, return_s
        self.evidence = evidence
        self.run, self.sleep, self.clock = run, sleep, clock

    # ------------------------------------------------------------ device steps

    def adb(self, *args: str, timeout: int = 30):
        return android.adb(self.serial, *args, timeout=timeout, run=self.run)

    def own_emulator(self) -> str | None:
        running = android.avd_name(self.serial, self.run)
        if running != self.avd:
            return (f"{self.serial} runs {running or 'nothing'}, not {self.avd}: this script only signs in on "
                    "the leg's own emulator, and left it alone")
        return None

    def resolve_main(self) -> str:
        if self.main_activity:
            if self.main_activity.startswith("."):
                self.main_activity = self.package + self.main_activity
            return self.main_activity
        r = self.adb("shell", "cmd", "package", "resolve-activity", "--brief", "-c",
                     "android.intent.category.LAUNCHER", self.package)
        last = ([ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()] or [""])[-1]
        if "/" in last:
            pkg, _, act = last.partition("/")
            self.main_activity = pkg + act if act.startswith(".") else act
        return self.main_activity

    def in_front(self) -> str:
        return android.top_activity(self.serial, self.run)

    def in_app(self, component: str) -> bool:
        return component == f"{self.package}/{self.main_activity}"

    def browsers(self) -> list[str]:
        r = self.adb("shell", "pm", "list", "packages")
        pkgs = [ln.split(":", 1)[1].strip() for ln in (r.stdout or "").splitlines() if ln.startswith("package:")]
        return [p for p in pkgs if android.BROWSER_PACKAGE.match(p)]

    def clear_browsers(self) -> None:
        for pkg in self.browsers():
            self.adb("shell", "pm", "clear", pkg)

    def wait_front(self, pred, seconds: float, step: float = 1.0) -> str:
        end = self.clock() + seconds
        while True:
            comp = self.in_front()
            if pred(comp) or self.clock() >= end:
                return comp
            self.sleep(step)

    def describe(self) -> list[dict]:
        return android.describe(self.serial, self.run)

    def tap_text(self, text: str, seconds: float) -> bool:
        """Tap the app element showing `text` (exact), waiting up to `seconds`.
        Reads the tree only through android.describe, which refuses a sign-in page."""
        end = self.clock() + seconds
        while True:
            try:
                hits = [e for e in self.describe() if e.get("text") == text or e.get("desc") == text]
            except android.SignInScreen:
                return False
            except android.AndroidError:
                hits = []
            if hits:
                el = next((e for e in hits if e.get("clickable")), hits[-1])
                self.adb("shell", "input", "tap", str(el["x"]), str(el["y"]))
                return True
            if self.clock() >= end:
                return False
            self.sleep(1)

    def key(self, name: str) -> None:
        self.adb("shell", "input", "keyevent", android.KEYS[name])

    def launch(self) -> None:
        self.adb("shell", "monkey", "-p", self.package, "-c", "android.intent.category.LAUNCHER", "1")

    def markers(self, els: list[dict], wanted) -> str | None:
        for m in wanted:
            if android.find(els, text=m) or android.find(els, desc=m):
                return m
        return None

    # ------------------------------------------------------------ flows

    def preamble(self) -> tuple[int, str] | None:
        problem = self.own_emulator()
        if problem:
            return 4, f"unreachable: {problem}"
        r = self.adb("shell", "pm", "path", self.package)
        if r.returncode != 0 or "package:" not in (r.stdout or ""):
            return 4, f"unreachable: {self.package} is not installed on {self.serial}"
        if not self.resolve_main():
            return 4, f"unreachable: could not resolve {self.package}'s launcher activity"
        return None

    def probe(self) -> tuple[int, str]:
        pre = self.preamble()
        if pre:
            return pre
        self.launch()
        comp = self.wait_front(lambda c: self.in_app(c) or android.sign_in_surface(c) is not None, 30)
        if android.sign_in_surface(comp):
            return 5, "needs sign-in: a sign-in page is in front (not read)"
        if not self.in_app(comp):
            return 4, f"unreachable: {comp or 'nothing'} is in front after launch, not {self.main_activity}"
        self.sleep(3)
        try:
            els = self.describe()
        except android.SignInScreen:
            return 5, "needs sign-in: a sign-in page is in front (not read)"
        m = self.markers(els, self.signed_out)
        if m:
            return 5, f"needs sign-in: the app shows {m!r}"
        if self.home and not self.markers(els, self.home):
            return 4, "unreachable: neither the signed-in home nor the sign-in screen is showing"
        return 0, "ok: signed in"

    def sign_in(self, secrets: Secrets) -> tuple[int, str]:
        for what, value in (("username", secrets.username), ("password", secrets.password)):
            why = typeable(value)
            if why:
                return (6 if why == "empty" else 1), f"credentials: the {what} is {why}; no sign-in attempted"
        pre = self.preamble()
        if pre:
            return pre
        # Nothing captures the screen while the sign-in page is up.
        self.adb("emu", "screenrecord", "stop")
        try:
            return self._sign_in(secrets)
        finally:
            # No Okta browser session, cookie or saved password outlives the run.
            self.clear_browsers()

    def _sign_in(self, secrets: Secrets) -> tuple[int, str]:
        # Fresh: no app session and no Okta cookie to fall back on.
        self.adb("shell", "am", "force-stop", self.package)
        self.adb("shell", "pm", "clear", self.package)
        self.clear_browsers()
        self.adb("shell", f"echo '{CHROME_FLAGS}' > {CHROME_FLAGS_FILE}")
        self.adb("shell", "pm", "grant", self.package, NOTIFICATIONS)  # fails harmlessly below Android 13
        self.launch()
        comp = self.wait_front(self.in_app, 30)
        if not self.in_app(comp):
            return 4, f"unreachable: {comp or 'nothing'} is in front after launch, not {self.main_activity}"
        if not self.tap_text(self.login_text, 20):
            return 4, f"unreachable: no {self.login_text!r} on the app's first screen after clearing its data"
        if not self.tap_text(self.continue_text, 10):
            return 4, f"unreachable: no {self.continue_text!r} on the sign-in sheet"
        comp = self.wait_front(lambda c: android.sign_in_surface(c) is not None, 30)
        if not android.sign_in_surface(comp):
            return 4, f"unreachable: no sign-in page opened ({comp or 'nothing'} in front)"
        if "firstrun" in comp.lower():
            return 4, f"unreachable: the browser opened on its first-run screen ({comp}); no credentials typed"
        # Blind from here: Okta focuses the identifier field once the page has loaded.
        self.sleep(self.page_load_s)
        if not type_on_device(self.serial, secrets.username, self.run):
            return 4, "unreachable: typing the username failed"
        self.sleep(1)
        self.key("enter")
        self.sleep(self.step_s)
        comp = self.in_front()
        if not android.sign_in_surface(comp):
            return 4, f"unreachable: the sign-in page closed after the username step ({comp or 'nothing'} in front)"
        # The one password submission of this run.
        if not type_on_device(self.serial, secrets.password, self.run):
            return 4, "unreachable: typing the password failed"
        self.sleep(1)
        self.key("enter")
        comp = self.wait_front(self.in_app, self.return_s, step=2)
        if not self.in_app(comp):
            return 4, (f"unreachable: still on the sign-in page {int(self.return_s)} s after submitting the "
                       "password (rejected, MFA or a slow page; the page is never read, so check by hand)")
        end = self.clock() + 20
        while True:
            self.sleep(2)
            try:
                els = self.describe()
            except android.SignInScreen:
                return 4, "unreachable: the sign-in page came back after the app"
            if self.home and self.markers(els, self.home):
                break
            if not self.home and not self.markers(els, self.signed_out):
                break
            if self.clock() >= end:
                m = self.markers(els, self.signed_out)
                if m:
                    return 3, f"rejected: back on the app's sign-in screen ({m!r}) after submitting"
                return 4, "unreachable: back in the app but not on its signed-in home"
        shot = ""
        if self.evidence:
            try:
                saved = android.screenshot(self.serial, self.evidence, "android-signed-in", self.run)
                shot = f" (screenshot {saved['path']})"
            except android.AndroidError as e:
                shot = f" (no screenshot: {e})"
        return 0, f"ok: signed in{shot}"


def main(argv: list[str] | None = None, stdin=None) -> int:
    p = argparse.ArgumentParser(prog="android_signin", add_help=True)
    p.add_argument("mode", choices=("signin", "probe"))
    p.add_argument("--serial", required=True)
    p.add_argument("--avd", required=True)
    p.add_argument("--package", required=True)
    p.add_argument("--main-activity", default="")
    p.add_argument("--login-text", default=DEFAULTS["login_text"])
    p.add_argument("--continue-text", default=DEFAULTS["continue_text"])
    p.add_argument("--signed-out-markers", default=",".join(DEFAULTS["signed_out_markers"]))
    p.add_argument("--home-markers", default="")
    p.add_argument("--evidence", default="")
    try:
        a = p.parse_args(argv)
    except SystemExit:
        print("usage: android_signin signin|probe --serial S --avd A --package P [...]", flush=True)
        return 1
    secrets = Secrets()
    if a.mode == "signin":
        # Read before anything touches the device: no credentials, no attempt.
        secrets = read_secrets(stdin or sys.stdin)
        if not secrets.username or not secrets.password:
            print("credentials: none on stdin (Vault read failed?); no sign-in attempted", flush=True)
            return 6
    split = lambda v: tuple(x.strip() for x in v.split(",") if x.strip())  # noqa: E731
    d = Driver(a.serial, a.avd, a.package, main_activity=a.main_activity, login_text=a.login_text,
               continue_text=a.continue_text, signed_out_markers=split(a.signed_out_markers),
               home_markers=split(a.home_markers),
               evidence=Path(a.evidence).expanduser() if a.evidence else None)
    try:
        code, line = d.sign_in(secrets) if a.mode == "signin" else d.probe()
    except android.AndroidError as e:
        code, line = 4, f"unreachable: {e}"
    except Exception as e:  # noqa: BLE001 - the type only; a message could carry what was typed
        code, line = 4, f"unreachable: {type(e).__name__}"
    print(android_redact(secrets.redact(line)), flush=True)
    return code


def android_redact(text: str) -> str:
    try:
        from .redact import redact_text
    except ImportError:  # pragma: no cover
        from redact import redact_text  # type: ignore[no-redef]
    return redact_text(text)


if __name__ == "__main__":
    sys.exit(main())
