"""Simulator accessibility settings for a mobile UAT leg (n32).

Accessibility cases need Dynamic Type, Increase Contrast or light/dark changed
on the simulator. The leg's allowlist has no Bash `xcrun simctl ui`, so those
cases were all Not Run permission_denied (SK-3268 run 235: six denials). The
testplan-uat server exposes this instead, bound to the leg's own simulator: the
UDID comes from UAT_SIMULATOR_UDID, which the dispatcher sets from the leg's
profile, and never from a tool argument.

The dispatcher restores DEFAULTS before and after each mobile leg, so a run
that ends at accessibility-extra-extra-extra-large does not leak into the next.
"""

from __future__ import annotations

import os
import subprocess
from typing import Callable

CONTENT_SIZES = (
    "extra-small", "small", "medium", "large", "extra-large", "extra-extra-large", "extra-extra-extra-large",
    "accessibility-medium", "accessibility-large", "accessibility-extra-large",
    "accessibility-extra-extra-large", "accessibility-extra-extra-extra-large",
)
VALUES = {
    "content_size": CONTENT_SIZES + ("increment", "decrement"),
    "increase_contrast": ("enabled", "disabled"),
    "appearance": ("light", "dark"),
}
# iOS's own defaults: the state every leg starts and ends in.
DEFAULTS = {"content_size": "large", "increase_contrast": "disabled", "appearance": "light"}
ENV_UDID = "UAT_SIMULATOR_UDID"

Runner = Callable[..., subprocess.CompletedProcess]
# Resolved at call time, so the test suite can keep every call off real
# simulators (tests/conftest.py): run_leg tests name the runner's UDID.
RUN: Runner = subprocess.run


def leg_udid() -> str:
    return os.environ.get(ENV_UDID, "").strip()


def validate(args: dict) -> tuple[dict, str | None]:
    """The settings to apply, in a fixed order, or an error. `reset` means DEFAULTS."""
    unknown = sorted(set(args) - set(VALUES) - {"reset"})
    if unknown:
        return {}, f"unknown argument(s): {', '.join(unknown)} (the simulator is always this leg's own)"
    if args.get("reset"):
        if any(args.get(k) is not None for k in VALUES):
            return {}, "reset cannot be combined with other settings"
        return dict(DEFAULTS), None
    changes = {}
    for key, allowed in VALUES.items():
        value = args.get(key)
        if value is None:
            continue
        if value not in allowed:
            return {}, f"{key} must be one of: {', '.join(allowed)} (got {value!r})"
        changes[key] = value
    if not changes:
        return {}, "pass at least one of content_size, increase_contrast, appearance, or reset: true"
    return changes, None


def _simctl(udid: str, option: str, value: str | None, run: Runner | None) -> subprocess.CompletedProcess:
    cmd = ["xcrun", "simctl", "ui", udid, option] + ([value] if value else [])
    return (run or RUN)(cmd, capture_output=True, text=True, timeout=30)


def read(udid: str, run: Runner | None = None) -> dict:
    out = {}
    for option in VALUES:
        r = _simctl(udid, option, None, run)
        out[option] = r.stdout.strip() if r.returncode == 0 else "unknown"
    return out


def apply(udid: str, changes: dict, run: Runner | None = None) -> dict:
    """Set each change, then read every setting back. The read-back is the
    answer: a runner asserts on what the simulator reports, not what it asked."""
    errors = {}
    for option, value in changes.items():
        try:
            r = _simctl(udid, option, value, run)
        except subprocess.TimeoutExpired:
            errors[option] = "simctl did not answer within 30 s"
            continue
        if r.returncode != 0:
            errors[option] = (r.stderr or r.stdout).strip()[-200:] or f"exit {r.returncode}"
    try:
        current = read(udid, run)
    except subprocess.TimeoutExpired:
        current = {}
    # increment/decrement have no fixed target: the read-back is the answer.
    mismatched = {k: v for k, v in changes.items()
                  if k not in errors and v not in ("increment", "decrement") and current.get(k) != v}
    out = {"udid": udid, "requested": changes, "current": current}
    if errors or mismatched:
        out["error"] = "not_applied"
        out["failed"] = {**errors, **{k: f"reads back {current.get(k)!r}" for k in mismatched}}
    return out


def reset(udid: str, run: Runner | None = None) -> dict:
    return apply(udid, dict(DEFAULTS), run)


def tool_call(args: dict, run: Runner | None = None) -> dict:
    """The sim_settings tool: validated, bound to this leg's simulator."""
    udid = leg_udid()
    if not udid:
        return {"error": "no_simulator",
                "message": "This leg has no simulator. Record the case as not_run blocked_environment."}
    changes, problem = validate(args)
    if problem:
        return {"error": "bad_arguments", "message": problem + ". Nothing was changed."}
    return apply(udid, changes, run)
