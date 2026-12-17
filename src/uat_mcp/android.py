"""The Android emulator of an Android UAT leg (n33): booting it, installing the
build, and the tools the runner drives it with.

The runner's allowlist has no adb. It drives the app through the testplan-uat
server's ``android_*`` tools, which act on the leg's own emulator only: the
serial comes from UAT_ANDROID_SERIAL, which the dispatcher sets from the leg's
profile, never from a tool argument. Other emulators on the machine (a QA
thread's, a developer's) are never listed, read or touched: every adb call
here passes ``-s <serial>``, and the dispatcher boots, checks and stops only
the emulator on the profile's own console port, after confirming by name that
it is the profile's AVD.

Network (n46): android_settings network offline turns airplane mode on, on
that same serial. It is always undone: by the runner (the tool spec asks it to
turn the network back right after the offline step), by the MCP server when it
exits (restore_on_exit: normal exit, exception, SIGTERM/SIGHUP, atexit), and by
the dispatcher's reset_settings at leg start and leg end, which covers a
process killed outright. Every toggle and restore is a line in
<evidence>/android-network.log.

Profile context keys (``UAT_RUNNER_PROFILES_FILE``)::

    "android_avd": "tpb_runner_android",      # the leg's own AVD (required)
    "android_port": 5584,                      # its console port; serial emulator-5584
    "android_package": "com.example.app.integ",  # the app under test
    "apk_source": {...}                        # where its build comes from (android_apk)
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

ENV_SERIAL = "UAT_ANDROID_SERIAL"
ENV_PACKAGE = "UAT_ANDROID_PACKAGE"
ENV_ADB = "UAT_ADB"
DEFAULT_PORT = 5584
SDK_DEFAULTS = ("/opt/homebrew/share/android-commandlinetools", "~/Library/Android/sdk")
# Android's own defaults: every leg starts and ends at these.
DEFAULTS = {"font_scale": "1.0", "dark_mode": "no", "network": "online"}
FONT_SCALES = ("0.85", "1.0", "1.15", "1.3", "1.5", "1.8", "2.0")
# offline = airplane mode on. On the API 36 image it drops every network
# (no default network, DNS, TCP and ping all fail); online is back within ~2 s.
NETWORKS = ("online", "offline")
NETWORK_SETTLE_S = 20
NETWORK_LOG = "android-network.log"
KEYS = {"back": "KEYCODE_BACK", "home": "KEYCODE_HOME", "enter": "KEYCODE_ENTER",
        "tab": "KEYCODE_TAB", "delete": "KEYCODE_DEL", "app_switch": "KEYCODE_APP_SWITCH",
        "escape": "KEYCODE_ESCAPE", "search": "KEYCODE_SEARCH"}
ELEMENT_LIMIT = 200

Runner = Callable[..., subprocess.CompletedProcess]
# Resolved at call time, so tests keep every call off real devices.
RUN: Runner = subprocess.run
POPEN = subprocess.Popen


class AndroidError(Exception):
    """A step on the leg's emulator failed; the message says which and why."""


class SignInScreen(AndroidError):
    """A browser or sign-in page is in front. It is never read or captured:
    Android Chrome puts typed passwords, in plain text, into the accessibility
    tree, and a screenshot or recording would show the page as typed."""


# ---------------------------------------------------------------- tools on disk


def sdk_root() -> Path | None:
    for raw in (os.environ.get("ANDROID_HOME"), os.environ.get("ANDROID_SDK_ROOT"), *SDK_DEFAULTS):
        if raw and Path(os.path.expanduser(raw)).is_dir():
            return Path(os.path.expanduser(raw))
    return None


def tool_path(name: str) -> str | None:
    """adb or emulator: UAT_ADB (adb only), then the SDK, then PATH. The SDK
    comes first because Homebrew's `emulator` shim and the SDK's can differ."""
    if name == "adb" and os.environ.get(ENV_ADB):
        return os.environ[ENV_ADB]
    root = sdk_root()
    sub = {"adb": "platform-tools", "emulator": "emulator"}[name]
    if root and (root / sub / name).exists():
        return str(root / sub / name)
    return shutil.which(name)


def serial_for(port: int) -> str:
    return f"emulator-{int(port)}"


def leg_serial() -> str:
    return os.environ.get(ENV_SERIAL, "").strip()


def leg_package() -> str:
    return os.environ.get(ENV_PACKAGE, "").strip()


def adb(serial: str, *args: str, timeout: int = 60, run: Runner | None = None,
        text: bool = True) -> subprocess.CompletedProcess:
    """One adb call, always on `serial`. There is no form of this without -s."""
    if not serial:
        raise AndroidError("no emulator serial for this leg")
    exe = tool_path("adb")
    if not exe:
        raise AndroidError("adb is not installed (Android SDK platform-tools)")
    return (run or RUN)([exe, "-s", serial, *args], capture_output=True, text=text, timeout=timeout)


# ---------------------------------------------------------------- what is in front
#
# Read from the activity manager (package/activity names only), never from the
# UI tree: the tree of a Chrome Custom Tab carries the values typed into it.

# Browsers a sign-in page (Okta, any OAuth/OIDC flow) opens in, as Custom Tabs.
BROWSER_PACKAGE = re.compile(
    r"^(com\.android\.chrome|com\.chrome\.[\w.]+|com\.google\.android\.apps\.chrome|org\.chromium\.[\w.]+|"
    r"org\.mozilla\.[\w.]+|com\.sec\.android\.app\.sbrowser|com\.microsoft\.emmx|com\.brave\.browser|"
    r"com\.opera\.[\w.]+|com\.duckduckgo\.mobile\.android|com\.android\.browser|com\.vivaldi\.browser)$")
# Sign-in trampolines and redirect receivers inside an app (Okta's web
# authentication UI, AppAuth), and Custom Tab activities under any package.
SIGN_IN_ACTIVITY = re.compile(r"(customtab|webauthenticationui|\.okta\.|authorizationmanagement|"
                              r"redirecturireceiver)", re.I)
_RESUMED = re.compile(r"(?:topResumedActivity|mResumedActivity|ResumedActivity)[:=]\s*ActivityRecord\{[^}]*?\s"
                      r"([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)")
_FOCUS = re.compile(r"mCurrentFocus=Window\{[^}]*?\s([A-Za-z0-9_.]+)/([A-Za-z0-9_.$]+)\}")


def _component(pkg: str, act: str) -> str:
    return f"{pkg}/{pkg + act if act.startswith('.') else act}"


def top_activity(serial: str, run: Runner | None = None) -> str:
    """'package/fully.qualified.Activity' of the resumed activity, or '' when
    the activity manager does not say (then nothing is read: see guard_screen)."""
    r = adb(serial, "shell", "dumpsys", "activity", "activities", timeout=30, run=run)
    m = _RESUMED.search(r.stdout or "")
    if not m:
        r = adb(serial, "shell", "dumpsys", "window", "windows", timeout=30, run=run)
        m = _FOCUS.search(r.stdout or "")
    return _component(*m.groups()) if m else ""


def sign_in_surface(component: str) -> str | None:
    """Why `component` must not be read or captured, or None when it may be."""
    if not component:
        return "the activity manager did not say what is in front"
    pkg, _, act = component.partition("/")
    if BROWSER_PACKAGE.match(pkg):
        return f"a browser is in front ({component})"
    if SIGN_IN_ACTIVITY.search(act):
        return f"a sign-in page is in front ({component})"
    return None


def guard_screen(serial: str, run: Runner | None = None) -> str:
    """Raise SignInScreen unless what is in front may be read; return it."""
    component = top_activity(serial, run)
    why = sign_in_surface(component)
    if why:
        raise SignInScreen(f"{why}: not read or captured, because a sign-in page's screen and "
                           "accessibility tree show what was typed into it")
    return component


# ---------------------------------------------------------------- dispatcher side


def avd_name(serial: str, run: Runner | None = None) -> str | None:
    """The AVD the emulator at `serial` runs, or None when none answers there."""
    try:
        r = adb(serial, "emu", "avd", "name", timeout=15, run=run)
    except (subprocess.TimeoutExpired, AndroidError):
        return None
    lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip() and ln.strip() != "OK"]
    return lines[0] if r.returncode == 0 and lines else None


def list_avds(run: Runner | None = None) -> list[str]:
    exe = tool_path("emulator")
    if not exe:
        return []
    try:
        r = (run or RUN)([exe, "-list-avds"], capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return []
    return [ln.strip() for ln in (r.stdout or "").splitlines()
            if ln.strip() and not ln.startswith(("INFO", "WARNING", "ERROR"))]


def boot(avd: str, port: int, *, log: Path, timeout_s: int = 300, run: Runner | None = None,
         popen=None, sleep: Callable[[float], None] = time.sleep) -> dict:
    """Start `avd` on `port` unless it already runs there, and wait for Android
    to finish booting. Returns {"serial", "booted_here"}; raises AndroidError.

    Refuses when another AVD holds the port: that emulator belongs to someone
    else and is never touched.
    """
    serial = serial_for(port)
    running = avd_name(serial, run)
    if running and running != avd:
        raise AndroidError(f"port {port} is held by AVD {running}, not {avd}; that emulator is not this "
                           "leg's and was left alone. Give the profile another android_port.")
    booted_here = False
    if not running:
        exe = tool_path("emulator")
        if not exe:
            raise AndroidError("the Android emulator is not installed (sdkmanager emulator)")
        if avd not in list_avds(run):
            raise AndroidError(f"AVD {avd} does not exist (avdmanager create avd -n {avd} ...)")
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as out, open(os.devnull) as devnull:
            # Its own session: it outlives this process until stop() kills it.
            (popen or POPEN)([exe, "-avd", avd, "-port", str(port), "-no-window", "-no-audio",
                              "-no-boot-anim", "-no-snapshot-save"],
                             stdin=devnull, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        booted_here = True
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            r = adb(serial, "shell", "getprop", "sys.boot_completed", timeout=15, run=run)
            if r.returncode == 0 and r.stdout.strip() == "1":
                break
        except subprocess.TimeoutExpired:
            pass
        if time.monotonic() > deadline:
            raise AndroidError(f"emulator {avd} on {serial} did not finish booting within {timeout_s // 60} min"
                               + (f" (log: {log})" if booted_here else ""))
        sleep(3)
    if avd_name(serial, run) != avd:
        raise AndroidError(f"{serial} answered but is not AVD {avd}; left alone")
    # Animations off: taps land on settled screens and screenshots match them.
    for key in ("window_animation_scale", "transition_animation_scale", "animator_duration_scale"):
        adb(serial, "shell", "settings", "put", "global", key, "0", timeout=15, run=run)
    return {"serial": serial, "booted_here": booted_here}


def stop(avd: str, port: int, run: Runner | None = None,
         sleep: Callable[[float], None] = time.sleep) -> str | None:
    """Kill the emulator on `port` if, and only if, it is `avd`. A problem, or None."""
    serial = serial_for(port)
    running = avd_name(serial, run)
    if running is None:
        return None
    if running != avd:
        return f"{serial} runs {running}, not {avd}: left running"
    try:
        adb(serial, "emu", "kill", timeout=30, run=run)
    except subprocess.TimeoutExpired:
        return f"{serial} did not answer emu kill within 30 s"
    # emu kill returns before the emulator exits; the next leg's boot must not
    # find it half gone.
    for _ in range(30):
        if avd_name(serial, run) is None:
            return None
        sleep(1)
    return f"{serial} still answers 30 s after emu kill"


def package_version(serial: str, package: str, run: Runner | None = None) -> dict:
    r = adb(serial, "shell", "dumpsys", "package", package, timeout=30, run=run)
    name = re.search(r"versionName=(\S+)", r.stdout or "")
    code = re.search(r"versionCode=(\d+)", r.stdout or "")
    return {"version_name": name.group(1) if name else None, "version_code": code.group(1) if code else None}


def install(serial: str, apk: Path, package: str | None, run: Runner | None = None) -> dict:
    """Install `apk`, replacing whatever build is there. A build signed with
    another key cannot replace it (SK-3462 moved integ from the debug key to the
    upload key), so that one is uninstalled first: on the leg's own emulator,
    never anyone else's. Returns the installed version; raises AndroidError."""
    r = adb(serial, "install", "-r", "-d", str(apk), timeout=600, run=run)
    out = f"{r.stdout or ''}{r.stderr or ''}"
    if r.returncode != 0 and "INSTALL_FAILED_UPDATE_INCOMPATIBLE" in out and package:
        adb(serial, "uninstall", package, timeout=120, run=run)
        r = adb(serial, "install", "-r", "-d", str(apk), timeout=600, run=run)
        out = f"{r.stdout or ''}{r.stderr or ''}"
    if r.returncode != 0 or "Success" not in out:
        tail = " ".join(out.split())[-300:]
        raise AndroidError(f"adb install of {apk.name} failed: {tail}")
    return package_version(serial, package, run) if package else {}


def reset_settings(serial: str, run: Runner | None = None, *, log_dir: str | Path | None = None,
                   source: str = "reset") -> dict:
    """Every setting back to DEFAULTS, the network included. When the network
    was not online (a case turned it off and never back, or a crash left it
    so), the answer carries network_restored and the evidence log says so."""
    before = read_network(serial, run).get("network")
    out = apply_settings(serial, dict(DEFAULTS), run)
    if before != "online":
        now = (out.get("current") or {}).get("network")
        out["network_restored"] = {"was": before, "now": now}
        note_network(log_dir, serial, f"{source}: restored online (was {before}, now {now})")
    return out


# ---------------------------------------------------------------- network
#
# Serials this process turned offline and has not turned back. The MCP server
# restores them when it exits however it exits (restore_on_exit); the
# dispatcher's reset_settings at leg start and end covers a process that died
# without running any of that.
_OFFLINE: set[str] = set()


def note_network(log_dir: str | Path | None, serial: str, line: str) -> None:
    """One line in <evidence>/android-network.log. Never raises."""
    if not log_dir:
        return
    try:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with (Path(log_dir) / NETWORK_LOG).open("a") as f:
            f.write(f"{stamp} {serial} {line}\n")
    except OSError:
        pass


def read_network(serial: str, run: Runner | None = None) -> dict:
    """{network: online|offline|changing, airplane_mode, default_network}.
    offline means airplane mode is on AND Android has no default network."""
    r = adb(serial, "shell", "cmd", "connectivity", "airplane-mode", timeout=15, run=run)
    if r.returncode != 0:
        raise AndroidError(f"cannot read airplane mode on {serial}: "
                           f"{(r.stderr or r.stdout or '').strip()[-200:] or f'exit {r.returncode}'}")
    am = (r.stdout or "").strip()
    dump = adb(serial, "shell", "dumpsys", "connectivity", timeout=30, run=run).stdout or ""
    m = re.search(r"Active default network:\s*(\S+)", dump)
    default = m.group(1) if m else "unknown"
    if am == "enabled" and default == "none":
        state = "offline"
    elif am == "disabled" and default.isdigit():
        state = "online"
    else:
        state = "changing"
    return {"network": state, "airplane_mode": am or "unknown", "default_network": default}


def set_network(serial: str, value: str, run: Runner | None = None, *,
                settle_s: float | None = None, sleep: Callable[[float], None] | None = None
                ) -> tuple[str | None, dict]:
    """Airplane mode on (offline) or off (online), then wait until Android
    agrees. (error or None, what it reads back)."""
    if value == "offline":
        _OFFLINE.add(serial)  # before the call: a crash mid-way still restores
    r = adb(serial, "shell", "cmd", "connectivity", "airplane-mode",
            "enable" if value == "offline" else "disable", timeout=15, run=run)
    if r.returncode != 0:
        return (r.stderr or r.stdout or "").strip()[-200:] or f"exit {r.returncode}", read_network(serial, run)
    deadline = time.monotonic() + (NETWORK_SETTLE_S if settle_s is None else settle_s)
    while True:
        now = read_network(serial, run)
        if now["network"] == value or time.monotonic() >= deadline:
            break
        (sleep or time.sleep)(1)
    if value == "online" and now["network"] == "online":
        _OFFLINE.discard(serial)
    return None, now


def restore_on_exit(log_dir: str | Path | None = None, run: Runner | None = None) -> list[str]:
    """Turn every serial this process left offline back online. For the MCP
    server's exit paths; never raises. The serials it restored."""
    done = []
    for serial in sorted(_OFFLINE):
        try:
            err, now = set_network(serial, "online", run)
        except (AndroidError, subprocess.TimeoutExpired, OSError) as e:
            err, now = f"{type(e).__name__}: {e}", {}
        line = (f"server exit: restored online (now {now.get('network')})" if not err
                else f"server exit: restore online FAILED: {err}")
        note_network(log_dir, serial, line)
        if not err:
            done.append(serial)
    _OFFLINE.difference_update(done)
    return done


# ---------------------------------------------------------------- runner tools


def apply_settings(serial: str, changes: dict, run: Runner | None = None) -> dict:
    errors = {}
    for key, value in changes.items():
        if key == "network":
            err, _ = set_network(serial, value, run)
            if err:
                errors[key] = err
            continue
        if key == "font_scale":
            r = adb(serial, "shell", "settings", "put", "system", "font_scale", value, timeout=15, run=run)
        else:
            r = adb(serial, "shell", "cmd", "uimode", "night", value, timeout=15, run=run)
        if r.returncode != 0:
            errors[key] = (r.stderr or r.stdout or "").strip()[-200:] or f"exit {r.returncode}"
    current = read_settings(serial, run)
    mismatched = {k: v for k, v in changes.items() if k not in errors and current.get(k) != v}
    out = {"requested": changes, "current": current}
    if errors or mismatched:
        out["error"] = "not_applied"
        out["failed"] = {**errors, **{k: f"reads back {current.get(k)!r}" for k in mismatched}}
    return out


def read_settings(serial: str, run: Runner | None = None) -> dict:
    fs = adb(serial, "shell", "settings", "get", "system", "font_scale", timeout=15, run=run).stdout.strip()
    night = adb(serial, "shell", "cmd", "uimode", "night", timeout=15, run=run).stdout.strip()
    try:
        fs = str(float(fs)) if fs not in ("", "null") else "1.0"
    except ValueError:
        fs = "unknown"
    m = re.search(r"Night mode:\s*(\w+)", night)
    net = read_network(serial, run)
    return {"font_scale": fs, "dark_mode": m.group(1) if m else "unknown", "network": net["network"],
            "airplane_mode": net["airplane_mode"]}


_BOUNDS = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")


def parse_ui(xml_text: str) -> list[dict]:
    """The on-screen elements worth acting on: anything with text, a content
    description or a resource id, or that is clickable, with its centre."""
    start = xml_text.find("<?xml")
    start = start if start >= 0 else xml_text.find("<hierarchy")
    end = xml_text.rfind("</hierarchy>")
    if start < 0 or end < 0:
        raise AndroidError("the UI dump was empty (the screen may be changing; try again)")
    root = ET.fromstring(xml_text[start:end + len("</hierarchy>")])
    out = []
    for node in root.iter("node"):
        a = node.attrib
        text, desc, rid = a.get("text", ""), a.get("content-desc", ""), a.get("resource-id", "")
        clickable = a.get("clickable") == "true"
        if not (text or desc or rid or clickable):
            continue
        m = _BOUNDS.match(a.get("bounds", ""))
        if not m:
            continue
        x1, y1, x2, y2 = map(int, m.groups())
        if x2 <= x1 or y2 <= y1:
            continue
        el = {"text": text, "desc": desc, "id": rid.split(":id/", 1)[-1] if rid else "",
              "class": a.get("class", "").rsplit(".", 1)[-1], "x": (x1 + x2) // 2, "y": (y1 + y2) // 2,
              "bounds": [x1, y1, x2, y2]}
        for flag in ("clickable", "checked", "selected", "focused"):
            if a.get(flag) == "true":
                el[flag] = True
        if a.get("enabled") == "false":
            el["enabled"] = False
        if a.get("password") == "true":
            el["password"] = True
            el["text"] = ""
        out.append({k: v for k, v in el.items() if v != ""})
    for i, el in enumerate(out):
        el["i"] = i
    return out


def describe(serial: str, run: Runner | None = None) -> list[dict]:
    guard_screen(serial, run)
    last = ""
    for _ in range(3):
        r = adb(serial, "exec-out", "uiautomator", "dump", "/dev/tty", timeout=30, run=run)
        last = (r.stdout or "") + (r.stderr or "")
        if "</hierarchy>" in last:
            return parse_ui(last)
        time.sleep(1)
    raise AndroidError(f"uiautomator dump failed: {' '.join(last.split())[-200:]}")


def find(elements: list[dict], *, text: str | None = None, desc: str | None = None,
         resource_id: str | None = None) -> list[dict]:
    """Exact matches first; a case-insensitive substring only when none is exact."""
    def value(el, key):
        return str(el.get(key) or "")
    want = [(k, v) for k, v in (("text", text), ("desc", desc), ("id", resource_id)) if v]
    if not want:
        return []
    exact = [el for el in elements if all(value(el, k) == v for k, v in want)]
    if exact:
        return exact
    return [el for el in elements if all(v.lower() in value(el, k).lower() for k, v in want)]


def escape_text(text: str) -> str:
    """`adb shell input text` goes through the device shell: spaces become %s
    and shell metacharacters are escaped."""
    out = []
    for ch in text:
        if ch == " ":
            out.append("%s")
        elif ch in "\\'\"`$&|;<>()*~!?#[]{}%":
            out.append("\\" + ch)
        else:
            out.append(ch)
    return "".join(out)


def _safe_label(label: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", label or "").strip("-.")[:80] or "screen"


def screenshot(serial: str, evidence: Path, label: str, run: Runner | None = None) -> dict:
    guard_screen(serial, run)
    r = adb(serial, "exec-out", "screencap", "-p", timeout=30, run=run, text=False)
    data = r.stdout or b""
    if r.returncode != 0 or not data.startswith(b"\x89PNG"):
        raise AndroidError("screencap returned no image")
    path = _unique(evidence / f"{_safe_label(label)}.png")
    path.write_bytes(data)
    out = {"path": str(path), "bytes": len(data)}
    # A smaller JPEG for the runner to look at; the PNG is the evidence.
    preview = path.with_suffix(".preview.jpg")
    sips = shutil.which("sips")
    if sips:
        try:
            p = (run or RUN)([sips, "-s", "format", "jpeg", "-s", "formatOptions", "70", "-Z", "1000",
                              str(path), "--out", str(preview)], capture_output=True, timeout=30)
            if p.returncode == 0 and preview.exists():
                out["preview"] = str(preview)
        except (OSError, subprocess.TimeoutExpired):
            pass
    return out


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    n = 2
    while (cand := path.with_name(f"{path.stem}-{n}{path.suffix}")).exists():
        n += 1
    return cand


class Recorder:
    """The emulator's own screen recorder (console `screenrecord`), which writes
    a WebM on this machine and has no three-minute cap like the device's.
    One recording at a time per leg."""

    def __init__(self) -> None:
        self.path: Path | None = None

    def start(self, serial: str, evidence: Path, label: str, run: Runner | None = None) -> dict:
        if self.path:
            return {"error": "already_recording", "path": str(self.path)}
        try:
            guard_screen(serial, run)
        except SignInScreen as e:
            return {"error": "sign_in_screen", "message": str(e)}
        path = _unique(evidence / f"{_safe_label(label)}.webm")
        r = adb(serial, "emu", "screenrecord", "start", "--time-limit", "1800", str(path), timeout=30, run=run)
        if r.returncode != 0 or "KO" in (r.stdout or ""):
            return {"error": "not_started", "message": " ".join(((r.stdout or "") + (r.stderr or "")).split())[-200:]}
        self.path = path
        return {"recording": str(path)}

    def stop(self, serial: str, run: Runner | None = None) -> dict:
        if not self.path:
            return {"error": "not_recording"}
        path, self.path = self.path, None
        adb(serial, "emu", "screenrecord", "stop", timeout=60, run=run)
        for _ in range(20):
            if path.exists() and path.stat().st_size > 0:
                break
            time.sleep(0.5)
        if not path.exists() or not path.stat().st_size:
            return {"error": "empty", "message": f"{path} was not written"}
        return {"path": str(path), "bytes": path.stat().st_size,
                "next": "normalize it to MP4 with video-tools.sh normalize <path> <evidence_dir>/NN-walkthrough-<leg>.mp4 portrait"}


RECORDER = Recorder()


def tool_call(name: str, args: dict, evidence: str, run: Runner | None = None) -> dict:
    """One android_* tool call, on this leg's emulator only."""
    serial = leg_serial()
    if not serial:
        return {"error": "no_emulator",
                "message": "This leg has no Android emulator. Record the case as not_run blocked_environment."}
    unknown = sorted(set(args) - set(TOOL_ARGS.get(name, ())))
    if unknown:
        return {"error": "bad_arguments",
                "message": f"unknown argument(s): {', '.join(unknown)} (the emulator is always this leg's own)"}
    ev = Path(evidence)
    try:
        if name == "android_describe":
            els = describe(serial, run)
            return {"elements": els[:ELEMENT_LIMIT], "count": len(els),
                    **({"truncated": True} if len(els) > ELEMENT_LIMIT else {})}
        if name == "android_screenshot":
            return screenshot(serial, ev, args.get("label") or "screen", run)
        if name == "android_tap":
            return _tap(serial, args, run)
        if name == "android_type":
            text = args.get("text")
            if not isinstance(text, str) or not text:
                return {"error": "bad_arguments", "message": "text is required"}
            r = adb(serial, "shell", "input", "text", escape_text(text), timeout=60, run=run)
            if r.returncode != 0:
                return {"error": "not_typed", "message": (r.stderr or r.stdout).strip()[-200:]}
            if args.get("submit"):
                adb(serial, "shell", "input", "keyevent", KEYS["enter"], timeout=15, run=run)
            return {"typed": len(text), "submitted": bool(args.get("submit"))}
        if name == "android_swipe":
            return _swipe(serial, args, run)
        if name == "android_key":
            key = KEYS.get(str(args.get("key") or ""))
            if not key:
                return {"error": "bad_arguments", "message": f"key must be one of: {', '.join(KEYS)}"}
            adb(serial, "shell", "input", "keyevent", key, timeout=15, run=run)
            return {"pressed": args["key"]}
        if name == "android_app":
            return _app(serial, str(args.get("action") or ""), run)
        if name == "android_settings":
            out = _settings(serial, args, run)
            if args.get("network") or args.get("reset"):
                note_network(evidence, serial, f"android_settings {_arg_line(args)}: network now "
                                               f"{(out.get('current') or {}).get('network')}"
                                               + (f" ({out['error']})" if out.get("error") else ""))
            return out
        if name == "android_record":
            action = args.get("action")
            if action == "start":
                return RECORDER.start(serial, ev, args.get("label") or "walkthrough", run)
            if action == "stop":
                return RECORDER.stop(serial, run)
            return {"error": "bad_arguments", "message": "action must be start or stop"}
    except SignInScreen as e:
        return {"error": "sign_in_screen",
                "message": f"{e}. Never type credentials: record the case not_run blocked_environment "
                           "'needs sign-in on Android'."}
    except AndroidError as e:
        return {"error": "android_failed", "message": str(e)}
    except subprocess.TimeoutExpired as e:
        return {"error": "timeout", "message": f"the emulator did not answer within {e.timeout} s"}
    return {"error": "unknown_tool", "message": name}


def _tap(serial: str, args: dict, run: Runner | None) -> dict:
    if args.get("x") is not None and args.get("y") is not None:
        x, y = int(args["x"]), int(args["y"])
        target = {"x": x, "y": y}
    else:
        if not (args.get("text") or args.get("desc") or args.get("resource_id")):
            return {"error": "bad_arguments", "message": "pass x and y, or text, desc or resource_id"}
        matches = find(describe(serial, run), text=args.get("text"), desc=args.get("desc"),
                       resource_id=args.get("resource_id"))
        if not matches:
            return {"error": "not_found", "message": "no element on screen matches; call android_describe"}
        idx = int(args.get("index") or 0)
        if len(matches) > 1 and args.get("index") is None:
            return {"error": "ambiguous", "message": f"{len(matches)} elements match; pass index",
                    "matches": matches[:10]}
        if idx >= len(matches):
            return {"error": "bad_arguments", "message": f"index {idx} but only {len(matches)} match"}
        target = matches[idx]
        x, y = target["x"], target["y"]
    if args.get("long_press"):
        adb(serial, "shell", "input", "swipe", str(x), str(y), str(x), str(y), "800", timeout=15, run=run)
    else:
        adb(serial, "shell", "input", "tap", str(x), str(y), timeout=15, run=run)
    time.sleep(0.4)
    return {"tapped": target, "long_press": bool(args.get("long_press"))}


def _swipe(serial: str, args: dict, run: Runner | None) -> dict:
    direction = args.get("direction")
    if direction:
        size = adb(serial, "shell", "wm", "size", timeout=15, run=run).stdout
        m = re.findall(r"(\d+)x(\d+)", size or "")
        w, h = map(int, m[-1]) if m else (1080, 2400)
        cx, cy = w // 2, h // 2
        dx, dy = {"up": (0, -h // 3), "down": (0, h // 3), "left": (-w // 3, 0), "right": (w // 3, 0)}.get(
            direction, (None, None))
        if dx is None:
            return {"error": "bad_arguments", "message": "direction must be up, down, left or right "
                                                         "(up scrolls the content further down the page)"}
        x1, y1, x2, y2 = cx - dx // 2, cy - dy // 2, cx + dx // 2, cy + dy // 2
    elif all(args.get(k) is not None for k in ("x1", "y1", "x2", "y2")):
        x1, y1, x2, y2 = (int(args[k]) for k in ("x1", "y1", "x2", "y2"))
    else:
        return {"error": "bad_arguments", "message": "pass direction, or x1, y1, x2, y2"}
    ms = str(int(args.get("duration_ms") or 300))
    adb(serial, "shell", "input", "swipe", str(x1), str(y1), str(x2), str(y2), ms, timeout=15, run=run)
    time.sleep(0.4)
    return {"swiped": [x1, y1, x2, y2]}


def _app(serial: str, action: str, run: Runner | None) -> dict:
    package = leg_package()
    if not package:
        return {"error": "no_package", "message": "this leg names no app package"}
    if action not in ("launch", "stop", "restart"):
        return {"error": "bad_arguments", "message": "action must be launch, stop or restart"}
    if action in ("stop", "restart"):
        adb(serial, "shell", "am", "force-stop", package, timeout=15, run=run)
    if action in ("launch", "restart"):
        r = adb(serial, "shell", "monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1",
                timeout=30, run=run)
        if r.returncode != 0 or "No activities found" in (r.stdout or ""):
            return {"error": "not_launched", "message": " ".join((r.stdout or r.stderr or "").split())[-200:]}
        time.sleep(2)
    return {"package": package, "action": action, **package_version(serial, package, run)}


def _settings(serial: str, args: dict, run: Runner | None) -> dict:
    if args.get("reset"):
        if any(args.get(k) is not None for k in DEFAULTS):
            return {"error": "bad_arguments", "message": "reset cannot be combined with other settings"}
        return reset_settings(serial, run)
    changes = {}
    if args.get("font_scale") is not None:
        if str(args["font_scale"]) not in FONT_SCALES:
            return {"error": "bad_arguments", "message": f"font_scale must be one of {', '.join(FONT_SCALES)}"}
        changes["font_scale"] = str(args["font_scale"])
    if args.get("dark_mode") is not None:
        if args["dark_mode"] not in ("yes", "no"):
            return {"error": "bad_arguments", "message": "dark_mode must be yes or no"}
        changes["dark_mode"] = args["dark_mode"]
    if args.get("network") is not None:
        if args["network"] not in NETWORKS:
            return {"error": "bad_arguments", "message": "network must be online or offline"}
        changes["network"] = args["network"]
    if not changes:
        return {"error": "bad_arguments", "message": "pass font_scale, dark_mode, network, or reset: true"}
    return apply_settings(serial, changes, run)


def _arg_line(args: dict) -> str:
    return " ".join(f"{k}={args[k]}" for k in sorted(args))


TOOL_ARGS = {
    "android_describe": (),
    "android_screenshot": ("label",),
    "android_tap": ("x", "y", "text", "desc", "resource_id", "index", "long_press"),
    "android_type": ("text", "submit"),
    "android_swipe": ("direction", "x1", "y1", "x2", "y2", "duration_ms"),
    "android_key": ("key",),
    "android_app": ("action",),
    "android_settings": ("font_scale", "dark_mode", "network", "reset"),
    "android_record": ("action", "label"),
}

TOOL_SPECS = {
    "android_describe": ("The on-screen elements of this leg's Android emulator (text, content description, "
                         "resource id, class, centre x/y, flags). Use it to find what to tap and to assert on "
                         "exact strings; it is cheaper than a screenshot.",
                         {}),
    "android_screenshot": ("Save a PNG of the emulator screen under the evidence directory (`path`: use it as "
                           "screenshot evidence) plus a smaller `preview` JPEG you can Read to look at it.",
                           {"label": {"type": "string", "description": "File name, e.g. happy_path-2-saved"}}),
    "android_tap": ("Tap an element by text, desc or resource_id (exact match first, then substring; "
                    "`ambiguous` lists the matches: pass index), or at x/y. long_press holds for 0.8 s.",
                    {"x": {"type": "integer"}, "y": {"type": "integer"}, "text": {"type": "string"},
                     "desc": {"type": "string"}, "resource_id": {"type": "string"},
                     "index": {"type": "integer"}, "long_press": {"type": "boolean"}}),
    "android_type": ("Type text into the focused field (tap it first). submit: true presses Enter after.",
                     {"text": {"type": "string"}, "submit": {"type": "boolean"}}),
    "android_swipe": ("Swipe by direction (up scrolls further down the content) or from x1,y1 to x2,y2.",
                      {"direction": {"type": "string", "enum": ["up", "down", "left", "right"]},
                       "x1": {"type": "integer"}, "y1": {"type": "integer"}, "x2": {"type": "integer"},
                       "y2": {"type": "integer"}, "duration_ms": {"type": "integer"}}),
    "android_key": ("Press a system key.", {"key": {"type": "string", "enum": list(KEYS)}}),
    "android_app": ("Launch, stop or restart the app under test (the leg's package only). Answers with the "
                    "installed versionName/versionCode: report it as observed_build.",
                    {"action": {"type": "string", "enum": ["launch", "stop", "restart"]}}),
    "android_settings": ("Settings on this leg's emulator, read back in `current` (assert on those): "
                         "font_scale and dark_mode for accessibility cases; network offline (airplane mode: "
                         "no Wi-Fi, no mobile data, no default network) or online for offline/no-connection "
                         "cases. Turn network back online right after the offline step of the case, before "
                         "the next case. reset: true restores 1.0 / no / online after the last case that "
                         "changed one. The dispatcher also restores online when the leg ends.",
                         {"font_scale": {"type": "string", "enum": list(FONT_SCALES)},
                          "dark_mode": {"type": "string", "enum": ["yes", "no"]},
                          "network": {"type": "string", "enum": list(NETWORKS)},
                          "reset": {"type": "boolean"}}),
    "android_record": ("Start or stop recording the emulator screen (WebM under the evidence directory). "
                       "Stop answers with the file; normalize it to MP4 with video-tools.sh.",
                       {"action": {"type": "string", "enum": ["start", "stop"]},
                        "label": {"type": "string", "description": "File name for start, e.g. 01-walkthrough-forms-android"}}),
}
