"""Whether the mobile app a runner leg tests holds the ticket's fix (n47).

A repo can ship more than one thing. agent-calculator is a monorepo: its web
apps deploy to integ as container images, and its Expo app reaches the runner's
simulator as a separate build. ``uat_runs._build_for`` answers per repo, from
the repo's deploy state, so on SK-3274 (UAT run 247) every mobile case read
"included" from the *web* deploy (03e2983 contains fix f4bb917) while the app
on the simulator had been built at 3327c45, 171 commits before the fix. Seven
cases failed for a change that was never in the app.

This module answers the question for the mobile surface from the mobile
delivery itself, one leg at a time, from the runner profile's
``mobile_build``::

    "mobile_build": {
        "repo": "acme/monorepo",           # default: the profile's first repo
        "app_dir": "apps/expo",            # where the app lives in the repo
        "kind": "simulator_app",           # the app installed on the leg's simulator
        "bundle_id": "com.acme.app",
        "simulator_udid": "...",           # default: context.simulator_udid
        "commit_key": "GitCommit",         # optional Info.plist key with the commit
        "commit_pattern": "...",           # optional; default reads PilotDev-<sha>-release.app
        "rebuild_hint": "..."              # optional; one command that rebuilds + installs a stale app
    }

or ``"kind": "local_checkout", "path": "/abs/checkout"`` for a dev client fed
by Metro from a checkout (``path`` defaults to the profile's ``cwd``).

Fail-closed: anything but a commit that is read and shown to contain every
merged fix commit is not "included", and ``route_cases`` turns it into Not Run
``wrong_build`` before any runner starts. A web deploy is never the answer for
a mobile case on a repo whose change touches its app. Native app repos
(platform ios/android) keep their own build answer; this check is for repos
whose build answer comes from something other than the app.
"""

from __future__ import annotations

import asyncio
import glob
import logging
import os
import plistlib
import posixpath
import re
import sqlite3
from pathlib import Path
from typing import Awaitable, Callable

logger = logging.getLogger(__name__)

APP_PLATFORMS = ("ios", "android")

#: Directory names that mark a mobile app inside a repo whose build answer is
#: not an app build (used only when the profile has no ``mobile_build``).
_MOBILE_DIRS = frozenset({"expo", "mobile", "react-native", "ios", "android"})

#: ``PilotDev-3327c45-release.app``, ``PilotDev-070ed22.app``: the QA build
#: folder's naming (``~/.agents/scripts/ios-sim-build.sh`` recipe).
DEFAULT_COMMIT_PATTERN = r"-([0-9a-f]{7,40})(?:-[^/]*)?\.app$"

#: expo-updates ``UpdateStatus``: 1 Ready (a downloaded update that launches
#: instead of the embedded bundle), 6 Development (a dev-server bundle).
_OTA_STATUSES = (1, 6)

DEVICES_ROOT = "~/Library/Developer/CoreSimulator/Devices"

Compare = Callable[[str, str, str], Awaitable[dict | None]]


# ---------------------------------------------------------------------------
# Which cases and repos need it
# ---------------------------------------------------------------------------


def config_for(profile: dict | None, repo: str) -> dict | None:
    """The profile's ``mobile_build`` for `repo`, or None."""
    cfg = (profile or {}).get("mobile_build")
    entries = cfg if isinstance(cfg, list) else [cfg] if isinstance(cfg, dict) else []
    default_repo = ((profile or {}).get("repos") or [None])[0]
    for e in entries:
        if isinstance(e, dict) and (e.get("repo") or default_repo) == repo:
            return e
    return None


def _under(path: str, app_dir: str) -> bool:
    d = app_dir.strip("/")
    p = path.removeprefix("./")
    return p == d or p.startswith(d + "/") or ("/" + d + "/") in ("/" + p)


def _mobile_path(path: str) -> bool:
    return any(part in _MOBILE_DIRS for part in posixpath.dirname(path).split("/"))


def touches_app(paths: list[str], cfg: dict | None) -> bool:
    if cfg and cfg.get("app_dir"):
        return any(_under(p, cfg["app_dir"]) for p in paths)
    return any(_mobile_path(p) for p in paths)


def needs_check(target: dict, cfg: dict | None) -> bool:
    """Whether a mobile case on `target` needs its build answer from the app.

    Not for native app repos: their build answer already is the app's. Always
    when the leg names a mobile build for the repo. Otherwise when the change
    touches a mobile app directory, so a monorepo with no ``mobile_build`` is
    held (wrong_build: no source) rather than read from its web deploy.
    """
    if target.get("platform") in APP_PLATFORMS:
        return False
    if cfg:
        return True
    return touches_app(list(target.get("changed") or []), None)


def is_mobile_case(case: dict, cfg: dict | None) -> bool:
    """A case that runs on the app: surface ``mobile``, or no surface (a bare
    regression item) citing a file of the app."""
    surface = case.get("surface") or ""
    if surface == "mobile":
        return True
    if surface:
        return False
    from .build_targets import _case_paths, cited_paths

    # A bare regression item is all title: "At risk via apps/expo/src/...".
    if touches_app(_case_paths(case) + cited_paths(case.get("title") or ""), cfg):
        return True
    # Expo Router folders like ``(dashboard)`` cut a path short in
    # ``cited_paths`` (SK-3274's title-rep item): look for the directory itself.
    text = " ".join(str(case.get(k) or "") for k in ("title", "expected", "preconditions", "trigger"))
    text += " " + " ".join(s for s in case.get("steps") or [] if isinstance(s, str))
    if cfg and cfg.get("app_dir"):
        d = re.escape(cfg["app_dir"].strip("/"))
        return bool(re.search(rf"(?<![\w/-]){d}/", text))
    return bool(re.search(r"(?<![\w-])(?:expo|mobile|react-native)/[\w(]", text))


# ---------------------------------------------------------------------------
# Which part of a change is a mobile app (sign-off deploy check)
# ---------------------------------------------------------------------------
#
# SK-3488: agent-coach is a monorepo. Its Expo app lives in ``apps/agent-coach``
# beside the API and web apps that deploy to integ as containers. The change
# touched only the Expo app, but its ``.tsx`` files made the repo read as
# ``web`` and ``apps/agent-coach`` is no ``_MOBILE_DIRS`` name, so the deploy
# check compared it with the API and admin-ui deploys and asked for a
# "proceed anyway". The app's own files say what it is: an Expo/React Native
# project has ``eas.json``, ``app.config.*`` or ``metro.config.*`` in its root.

_APP_MARKER = re.compile(r"^(eas\.json|app\.config\.[cm]?[jt]s|metro\.config\.[cm]?[jt]s)$")
_CODE_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".json")


def app_dirs_from_tree(tree: list[str]) -> list[str]:
    """Root directories of the Expo/React Native apps in a repo tree.

    The repo root (``""``) counts only when no nested app is found: a
    monorepo's root ``eas.json`` configures its apps, it is not one.
    """
    dirs = set()
    for p in tree or []:
        if "node_modules/" in p or not _APP_MARKER.match(posixpath.basename(p)):
            continue
        dirs.add(posixpath.dirname(p))
    nested = sorted(d for d in dirs if d)
    return nested or ([""] if "" in dirs else [])


def app_dirs_from_paths(paths: list[str]) -> list[str]:
    """The fallback when the tree cannot be read: each changed path's prefix up
    to its first ``_MOBILE_DIRS`` directory (``apps/expo``, ``mobile``)."""
    dirs = []
    for p in paths or []:
        parts = posixpath.dirname(p).split("/")
        for i, part in enumerate(parts):
            if part in _MOBILE_DIRS:
                d = "/".join(parts[:i + 1])
                if d not in dirs:
                    dirs.append(d)
                break
    return dirs


def _in_dir(path: str, d: str) -> bool:
    return d == "" or path == d or path.startswith(d.rstrip("/") + "/")


def classify_change(changed: list[str], dirs: list[str]) -> dict:
    """Which of a repo's changed files are in a mobile app.

    ``only`` is true when every file that ships is in one: then no deploy of
    the repo carries the change. Files that ship in nothing (``.github/``,
    docs, tests outside the app) are left out of both sides, so a CI workflow
    beside an app change does not make it mixed. A file of any other part of
    the repo makes it mixed, and that part's deploy is still checked.
    """
    from .build_targets import _NON_SHIPPING, is_test_or_doc_path

    shipping = [f for f in changed or [] if f and not _NON_SHIPPING.search(f)]
    mobile = [f for f in shipping if any(_in_dir(f, d) for d in dirs)]
    other = [f for f in shipping if f not in mobile and not is_test_or_doc_path(f)]
    hit = [d for d in dirs if any(_in_dir(f, d) for f in mobile)]
    return {"dirs": hit, "changed": mobile, "other": other, "only": bool(mobile) and not other}


async def _read_app_tree(repo: str, ref: str) -> list[str] | None:
    """The repo tree at `ref`, or None when it could not be read. One place,
    so tests keep it off GitHub (``tests/conftest.py``)."""
    from .github_client import GitHubClient

    return await GitHubClient().list_tree(repo, ref)


async def annotate_mobile_apps(targets: list[dict]) -> None:
    """Set ``target["mobile_app"]`` (``classify_change`` plus ``source``) on
    every non-native target whose change could be in a JS/TS mobile app.

    ``source`` is ``tree`` when the app roots came from the repo tree, else
    ``paths`` (the tree could not be read; only ``_MOBILE_DIRS`` names count,
    so an unread tree never makes a change read as mobile-only by guess).
    Never raises.
    """
    for t in targets or []:
        changed = list(t.get("changed") or [])
        if t.get("platform") in APP_PLATFORMS or not any(f.endswith(_CODE_EXTS) for f in changed):
            continue
        tree = None
        try:
            tree = await _read_app_tree(t.get("repo") or "", t.get("commit") or "HEAD")
        except Exception as e:  # a failed read falls back to path names
            logger.warning("app tree read failed for %s: %s", t.get("repo"), e)
        dirs = app_dirs_from_tree(tree) if tree else app_dirs_from_paths(changed)
        t["mobile_app"] = {**classify_change(changed, dirs), "source": "tree" if tree else "paths"}


def fix_commits(target: dict) -> list[str]:
    """Every merged commit of the ticket's change in this repo."""
    gate = (target.get("gate") or {}).get("prs") or []
    shas = [p["sha"] for p in gate if p and p.get("merged") and p.get("sha")]
    if not shas and target.get("commit"):
        shas = [target["commit"]]
    return list(dict.fromkeys(shas))


# ---------------------------------------------------------------------------
# What the app was built from
# ---------------------------------------------------------------------------


def _read_plist(path: Path) -> dict:
    with open(path, "rb") as f:
        data = plistlib.load(f)
    return data if isinstance(data, dict) else {}


def _sim_root(cfg: dict, profile: dict) -> tuple[str | None, Path]:
    udid = cfg.get("simulator_udid") or ((profile or {}).get("context") or {}).get("simulator_udid")
    root = Path(os.path.expanduser(cfg.get("devices_root") or DEVICES_ROOT))
    return udid, root / str(udid or "") / "data"


def _ota_state(data: Path, bundle_id: str) -> str | None:
    """Why the app may not be running its embedded bundle, or None.

    Reads the app's expo-updates database read-only. No database: the app
    never stored an update, so it runs what was built into it.
    """
    for meta in glob.glob(str(data / "Containers/Data/Application/*/.com.apple.mobile_container_manager.metadata.plist")):
        try:
            if _read_plist(Path(meta)).get("MCMMetadataIdentifier") != bundle_id:
                continue
        except Exception:
            continue
        for db in glob.glob(str(Path(meta).parent / "Library/Application Support/.expo-internal/expo-v*.db")):
            try:
                con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
                try:
                    rows = con.execute("SELECT status FROM updates").fetchall()
                finally:
                    con.close()
            except sqlite3.Error as e:
                return f"its expo-updates database could not be read ({e})"
            if any(r[0] in _OTA_STATUSES for r in rows):
                return ("an EAS Update or dev-server bundle is stored on the device, "
                        "so the code it runs may not be the build's")
    return None


def read_simulator_app(cfg: dict, profile: dict) -> dict:
    """``{"commit", "where", "error"}`` for the app installed on the leg's simulator."""
    bundle_id = cfg.get("bundle_id")
    udid, data = _sim_root(cfg, profile)
    where = f"simulator {str(udid)[:8]} app {bundle_id}"
    if not udid or not bundle_id:
        return {"commit": None, "where": where,
                "error": "mobile_build needs bundle_id and a simulator_udid"}
    apps = []
    for app in glob.glob(str(data / "Containers/Bundle/Application/*/*.app")):
        try:
            info = _read_plist(Path(app) / "Info.plist")
        except Exception:
            continue
        if info.get("CFBundleIdentifier") == bundle_id:
            apps.append((Path(app), info))
    if not apps:
        return {"commit": None, "where": where, "error": f"{bundle_id} is not installed on simulator {udid}"}
    if len(apps) > 1:
        return {"commit": None, "where": where,
                "error": f"{len(apps)} copies of {bundle_id} are installed; cannot tell which one runs"}
    app, info = apps[0]
    where = f"simulator {str(udid)[:8]} app {app.name}"
    commit = None
    if cfg.get("commit_key"):
        commit = str(info.get(cfg["commit_key"]) or "").strip() or None
    if not commit:
        m = re.search(cfg.get("commit_pattern") or DEFAULT_COMMIT_PATTERN, app.name)
        commit = m.group(1) if m else None
    if not commit:
        return {"commit": None, "where": where,
                "error": f"the installed app ({app.name}) does not say which commit it was built from"}
    ota = _ota_state(data, bundle_id)
    if ota:
        return {"commit": commit, "where": where, "error": f"built from {commit[:9]}, but {ota}"}
    return {"commit": commit, "where": where, "error": None}


async def _git(path: str, *args: str) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        "git", "-C", path, *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await proc.communicate()
    return proc.returncode or 0, (out or err).decode(errors="replace").strip()


async def read_local_checkout(cfg: dict, profile: dict) -> dict:
    """``{"commit", "where", "error", "path"}`` for a checkout Metro serves from."""
    path = os.path.expanduser(cfg.get("path") or (profile or {}).get("cwd") or "")
    where = f"checkout {path}"
    if not path or not os.path.isdir(path):
        return {"commit": None, "where": where, "error": f"no checkout at {path or '(unset)'}", "path": None}
    try:
        rc, head = await _git(path, "rev-parse", "HEAD")
    except OSError as e:
        return {"commit": None, "where": where, "error": f"git could not run: {e}", "path": None}
    if rc != 0:
        return {"commit": None, "where": where, "error": f"git rev-parse failed: {head[:200]}", "path": None}
    _, branch = await _git(path, "rev-parse", "--abbrev-ref", "HEAD")
    _, dirty = await _git(path, "status", "--porcelain", "--untracked-files=no")
    where = f"checkout {path} ({branch or 'detached'} at {head[:9]}{', uncommitted changes' if dirty else ''})"
    return {"commit": head, "where": where, "error": None, "path": path}


async def _contains_local(path: str, fix: str, head: str) -> tuple[bool | None, str | None]:
    rc, _ = await _git(path, "merge-base", "--is-ancestor", fix, head)
    if rc == 0:
        return True, None
    if rc == 1:
        return False, None
    _, shallow = await _git(path, "rev-parse", "--is-shallow-repository")
    if shallow == "true":
        return None, f"{fix[:9]} is not in the shallow checkout"
    # Every ancestor of HEAD is in a full clone: an unknown commit is not one.
    return False, f"{fix[:9]} is not in the checkout at all (not fetched)"


async def _contains_remote(compare: Compare | None, repo: str, fix: str,
                           head: str) -> tuple[bool | None, str | None]:
    if compare is None:
        return None, "no GitHub access to compare commits"
    cmp = await compare(repo, fix, head)
    if cmp is None:
        return None, "GitHub compare failed"
    if cmp.get("status") in ("identical", "ahead"):
        return True, None
    if cmp.get("status") == "behind":
        return False, f"{head[:9]} is {cmp.get('behind_by')} commit(s) behind {fix[:9]}"
    return False, f"{head[:9]} and {fix[:9]} have diverged"


# ---------------------------------------------------------------------------
# The verdict
# ---------------------------------------------------------------------------


def _hint(cfg: dict | None, repo: str, fixes: list[str], where: str, kind: str | None) -> str:
    want = ", ".join(f[:9] for f in fixes) or "the fix"
    if cfg and cfg.get("rebuild_hint"):
        return f"{cfg['rebuild_hint']} (needs {want})"
    if kind == "local_checkout":
        path = os.path.expanduser((cfg or {}).get("path") or "")
        return (f"on a clean checkout: git -C {path} fetch origin && git -C {path} checkout main "
                f"&& git -C {path} merge --ff-only origin/main, then restart Metro (needs {want})")
    if kind == "simulator_app":
        return f"install a build of {repo} made from a commit containing {want} on the leg's simulator"
    return (f"add a mobile_build source for {repo} to the runner profile, "
            f"and give the leg an app build containing {want}")


def verdict(repo: str, leg: str, target: dict, *, status: str, source: str, where: str | None,
            commit: str | None, detail: str | None, cfg: dict | None = None) -> dict:
    from .db.base import utcnow

    fixes = fix_commits(target)
    out = {"repo": repo, "leg": leg, "platform": "mobile", "surface": "mobile",
           "merge_commit": target.get("commit"),
           "pr_numbers": [p.get("number") for p in (target.get("gate") or {}).get("prs") or []
                          if p and p.get("number")],
           "status": status, "source": source, "env": where, "deployed_commit": commit,
           "detail": detail, "checked_at": utcnow().isoformat()}
    if status != "included":
        out["fix"] = _hint(cfg, repo, fixes, where or "", (cfg or {}).get("kind") if cfg else None)
    return out


async def check(leg: str, profile: dict, target: dict, *, compare: Compare | None = None) -> dict:
    """The mobile build answer for `target` on `leg`. Never raises."""
    repo = target["repo"]
    cfg = config_for(profile, repo)
    fixes = fix_commits(target)
    if cfg is None:
        return verdict(repo, leg, target, status="unverified", source="unconfigured", where=None,
                       commit=None, cfg=None,
                       detail=(f"runner profile {leg} has no mobile_build for {repo}, and {repo}'s only "
                               f"build answer is its {target.get('platform') or 'non-app'} deploy, "
                               "which is not the app on the device"))
    kind = cfg.get("kind") or "simulator_app"
    try:
        if kind == "simulator_app":
            got = await asyncio.to_thread(read_simulator_app, cfg, profile)
        elif kind == "local_checkout":
            got = await read_local_checkout(cfg, profile)
        else:
            got = {"commit": None, "where": None, "error": f"unknown mobile_build kind {kind!r}"}
    except Exception as e:  # fail-closed, never break routing
        logger.warning("mobile build read failed for %s/%s: %s", leg, repo, e)
        got = {"commit": None, "where": None, "error": f"{type(e).__name__}: {e}"}
    where, commit = got.get("where"), got.get("commit")
    if got.get("error"):
        return verdict(repo, leg, target, status="unverified", source=kind, where=where,
                       commit=commit, cfg=cfg, detail=got["error"])
    if not fixes:
        return verdict(repo, leg, target, status="unverified", source=kind, where=where, commit=commit,
                       cfg=cfg, detail=f"{repo} has no merged commit to look for in the app")
    missing, unknown = [], []
    for fix in fixes:
        try:
            if got.get("path"):
                ok, why = await _contains_local(got["path"], fix, commit)
            else:
                ok, why = await _contains_remote(compare, repo, fix, commit)
        except Exception as e:
            ok, why = None, f"{type(e).__name__}: {e}"
        if ok is False:
            missing.append(why or f"{commit[:9]} does not contain {fix[:9]}")
        elif ok is None:
            unknown.append(why or f"could not tell whether {commit[:9]} contains {fix[:9]}")
    if missing:
        return verdict(repo, leg, target, status="not_included", source=kind, where=where, commit=commit,
                       cfg=cfg, detail=f"the app was built from {commit[:9]}, which lacks the fix: "
                                       + "; ".join(missing))
    if unknown:
        return verdict(repo, leg, target, status="unverified", source=kind, where=where, commit=commit,
                       cfg=cfg, detail="; ".join(unknown))
    return verdict(repo, leg, target, status="included", source=kind, where=where, commit=commit,
                   cfg=cfg, detail=f"built from {commit[:9]}, which contains "
                                   + ", ".join(f[:9] for f in fixes))


def pairs(profiles: dict[str, dict], targets: list[dict]) -> list[tuple[str, dict]]:
    """``(leg, target)`` for every leg that runs mobile cases on a target needing the check."""
    out = []
    for name, prof in profiles.items():
        if "mobile" not in (prof.get("surfaces") or []):
            continue
        for t in targets:
            if t.get("repo") in (prof.get("repos") or []) and needs_check(t, config_for(prof, t["repo"])):
                out.append((name, t))
    return out


async def check_profiles(profiles: dict[str, dict], targets: list[dict], *,
                         compare: Compare | None = None) -> dict[tuple[str, str], dict]:
    """``{(leg, repo): verdict}`` for every pair ``pairs`` finds."""
    todo = pairs(profiles, targets)
    if not todo:
        return {}
    if compare is None:
        try:
            from .github_client import GitHubClient

            compare = GitHubClient().compare_commits
        except Exception as e:
            logger.warning("no GitHub client for the mobile build check: %s", e)
    got = await asyncio.gather(*(check(n, profiles[n], t, compare=compare) for n, t in todo))
    return {(n, t["repo"]): v for (n, t), v in zip(todo, got)}


def unchecked(leg: str, target: dict) -> dict:
    """What routing uses when nobody ran ``check``: fail-closed."""
    return verdict(target["repo"], leg, target, status="unverified", source="not_checked", where=None,
                   commit=None, cfg=None, detail="the mobile build was not checked for this run")


def not_run_for(v: dict) -> dict | None:
    """The Not Run a mobile case gets from verdict `v`, or None to run it."""
    if v.get("status") == "included":
        return None
    what = f" ({v['env']})" if v.get("env") else ""
    detail = f"{v['repo']} mobile build{what} {v.get('status')}: {v.get('detail')}"
    if v.get("fix"):
        detail += f". Fix: {v['fix']}"
    return {"code": "wrong_build", "detail": detail}
