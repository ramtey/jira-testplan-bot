"""The APK an Android UAT leg installs (n33): the newest CI build that contains
the ticket's change, pulled without a person.

Sources, from the leg profile's ``context.apk_source``::

    {"kind": "bitrise", "app_slug": "<Bitrise app slug>", "workflow": "integ",
     "branch": "develop"}
    {"kind": "file", "path": "/abs/path/app.apk"}   # a fixed build; unverified

Bitrise keeps each build's APK as an artifact (forms-android since SK-3462,
skyslope/forms-android#58: every push to develop builds integ). Its API needs a
personal access token, read from BITRISE_API_TOKEN or the Keychain item
``tpb-ci:bitrise`` and never written anywhere. Without one the pull answers
``needs_login`` and says how to add it.

Which build: the newest successful build of the workflow on the branch. It is
the build to test when it contains the ticket's merge commit (GitHub compare,
or the same commit). When it does not, the change is not built yet: the leg
waits for a build like a deploy. When GitHub cannot answer, that is said; it is
never read as "not built".
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

BITRISE_API = "https://api.bitrise.io/v0.1"
KEYCHAIN_ITEM = "tpb-ci:bitrise"
TOKEN_HELP = (f"add a Bitrise personal access token once with `security add-generic-password -s {KEYCHAIN_ITEM} "
              "-a bitrise -w` (it prompts for the token), or set BITRISE_API_TOKEN")
CACHE_DIR = "~/Library/Caches/jira-testplan-bot/apk"
MIN_APK_BYTES = 1_000_000


class ApkUnavailable(Exception):
    """No APK for the leg. ``code`` is a Not Run code: blocked_environment
    (``needs_login`` is said in the detail) or waiting_for_build."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


@dataclass
class Apk:
    path: Path
    source: str
    build: str
    commit: str | None = None
    contains: str = "unverified"  # yes | unverified
    meta: dict[str, Any] = field(default_factory=dict)

    def describe(self) -> str:
        where = f"{self.source} {self.build}" + (f" at {self.commit[:10]}" if self.commit else "")
        return where + ("" if self.contains == "yes" else " (whether it contains the change is unverified)")


def bitrise_token(run=subprocess.run) -> str | None:
    tok = os.environ.get("BITRISE_API_TOKEN", "").strip()
    if tok:
        return tok
    try:
        r = run(["security", "find-generic-password", "-s", KEYCHAIN_ITEM, "-w"],
                capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() or None if r.returncode == 0 else None


async def pull(source: dict, *, repo: str | None, merge_commit: str | None, package: str | None,
               client: httpx.AsyncClient | None = None, github=None, token: str | None = None,
               cache_dir: str | Path = CACHE_DIR) -> Apk:
    kind = (source or {}).get("kind")
    if kind == "file":
        p = Path(os.path.expanduser(str(source.get("path") or "")))
        _check_apk(p)
        return Apk(path=p, source="file", build=p.name)
    if kind != "bitrise":
        raise ApkUnavailable("blocked_environment", f"apk_source kind {kind!r} is not one of bitrise, file")
    for key in ("app_slug", "workflow", "branch"):
        if not source.get(key):
            raise ApkUnavailable("blocked_environment", f"apk_source has no {key}")
    token = token or bitrise_token()
    if not token:
        raise ApkUnavailable("blocked_environment", f"needs login: no Bitrise API token; {TOKEN_HELP}")
    own = client is None
    client = client or httpx.AsyncClient(timeout=60, follow_redirects=True)
    try:
        return await _pull_bitrise(client, source, token, repo=repo, merge_commit=merge_commit,
                                   package=package, github=github, cache_dir=Path(os.path.expanduser(str(cache_dir))))
    finally:
        if own:
            await client.aclose()


async def _bitrise_get(client: httpx.AsyncClient, token: str, path: str, **params) -> dict:
    try:
        r = await client.get(f"{BITRISE_API}{path}", params=params or None, headers={"Authorization": token})
    except httpx.HTTPError as e:
        raise ApkUnavailable("blocked_environment", f"Bitrise did not answer ({type(e).__name__})")
    if r.status_code in (401, 403):
        raise ApkUnavailable("blocked_environment",
                             f"needs login: Bitrise refused the API token (HTTP {r.status_code}); {TOKEN_HELP}")
    if r.status_code != 200:
        raise ApkUnavailable("blocked_environment", f"Bitrise {path} answered HTTP {r.status_code}")
    try:
        return r.json()
    except ValueError:
        raise ApkUnavailable("blocked_environment", f"Bitrise {path} answered with no JSON")


async def _pull_bitrise(client, source, token, *, repo, merge_commit, package, github, cache_dir) -> Apk:
    app, workflow, branch = source["app_slug"], source["workflow"], source["branch"]
    data = await _bitrise_get(client, token, f"/apps/{app}/builds", branch=branch, workflow=workflow,
                              status=1, limit=10)
    builds = [b for b in data.get("data") or [] if isinstance(b, dict)
              and b.get("status") == 1 and b.get("triggered_workflow", workflow) == workflow]
    if not builds:
        raise ApkUnavailable("blocked_environment",
                             f"Bitrise has no successful {workflow} build on {branch}")
    build = max(builds, key=lambda b: int(b.get("build_number") or 0))
    number, commit = build.get("build_number"), build.get("commit_hash")
    label = f"#{number} ({workflow} on {branch})"
    contains = "unverified"
    if merge_commit and commit:
        if commit.startswith(merge_commit) or merge_commit.startswith(commit):
            contains = "yes"
        else:
            cmp = await github.compare_commits(repo, merge_commit, commit) if (github and repo) else None
            if cmp is None:
                raise ApkUnavailable("blocked_environment",
                                     f"could not confirm Bitrise build {label} at {commit[:10]} contains "
                                     f"{merge_commit[:10]}: GitHub did not answer the compare")
            if cmp.get("status") in ("ahead", "identical"):
                contains = "yes"
            else:
                raise ApkUnavailable("waiting_for_build",
                                     f"{repo}: the newest Bitrise {workflow} build {label} is at {commit[:10]}, "
                                     f"which does not contain {merge_commit[:10]} yet")
    arts = await _bitrise_get(client, token, f"/apps/{app}/builds/{build['slug']}/artifacts")
    art = choose_artifact(arts.get("data") or [], package)
    if not art:
        raise ApkUnavailable("blocked_environment", f"Bitrise build {label} kept no APK artifact")
    dest = cache_dir / f"{app}-{build['slug']}-{_safe(art.get('title') or art['slug'])}"
    if not (dest.exists() and dest.stat().st_size >= MIN_APK_BYTES):
        one = await _bitrise_get(client, token, f"/apps/{app}/builds/{build['slug']}/artifacts/{art['slug']}")
        url = (one.get("data") or {}).get("expiring_download_url")
        if not url:
            raise ApkUnavailable("blocked_environment", f"Bitrise gave no download link for {art.get('title')}")
        await _download(client, url, dest)
    _check_apk(dest)
    info = ((art.get("artifact_meta") or {}).get("app_info") or {})
    return Apk(path=dest, source="Bitrise", build=label, commit=commit, contains=contains,
               meta={"artifact": art.get("title"), "version_name": info.get("version_name"),
                     "version_code": info.get("version_code"), "build_slug": build.get("slug")})


def choose_artifact(arts: list[dict], package: str | None) -> dict | None:
    apks = [a for a in arts if isinstance(a, dict) and a.get("slug")
            and (a.get("artifact_type") == "android-apk" or str(a.get("title") or "").endswith(".apk"))
            and not re.search(r"androidTest|unsigned|-test\.apk$", str(a.get("title") or ""))]
    if package:
        named = [a for a in apks if ((a.get("artifact_meta") or {}).get("app_info") or {}).get("package_name") == package]
        apks = named or apks
    return apks[0] if apks else None


async def _download(client: httpx.AsyncClient, url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(dest.name + ".part")
    try:
        # A presigned storage link: no Authorization header.
        async with client.stream("GET", url) as r:
            if r.status_code != 200:
                raise ApkUnavailable("blocked_environment", f"the APK download answered HTTP {r.status_code}")
            with part.open("wb") as f:
                async for chunk in r.aiter_bytes(1 << 20):
                    f.write(chunk)
    except httpx.HTTPError as e:
        part.unlink(missing_ok=True)
        raise ApkUnavailable("blocked_environment", f"the APK download failed ({type(e).__name__})")
    part.replace(dest)


def _check_apk(p: Path) -> None:
    if not p.is_file():
        raise ApkUnavailable("blocked_environment", f"APK {p} does not exist")
    with p.open("rb") as f:
        magic = f.read(4)
    if magic != b"PK\x03\x04" or p.stat().st_size < MIN_APK_BYTES:
        raise ApkUnavailable("blocked_environment", f"{p.name} is not an APK (bad header or too small)")


def _safe(name: str) -> str:
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-.") or "app"
    return name if name.endswith(".apk") else name + ".apk"
