"""Which branch line the build on integ comes from, and whether QA should test on it (n30).

A long-lived feature branch (``feature/forms-reskin-climb``) auto-deploys to
shared integ and replaces the dev build of files-ui. That cost SK-2435 14–20 h
and SK-3325 at least 2.4 h of QA time, and cut Swarm pilot #1 short (h4
report, 2026-12-11). Image tags name their line: ``dev-1a9251f`` is a dev
build, ``featureforms-reskin-climb-c78477f`` is the reskin branch (the slash
is dropped from the branch name).

``check(copy, ticket_branches)`` answers for one integ copy:

* ``expected``: the line is one of ``INTEG_EXPECTED_BUILD_LINES`` (default
  ``dev,develop,main,master,release*,hotfix*``: a release build carries dev's
  work, and SK-3031's cherry-picked fix on one reads as deployed), or a branch of the ticket's own PRs (a ticket
  built on a feature branch is tested on that branch's build);
* ``other``: the tag names another line. A read shows it, so it is a warning:
  "integ files-ui is on <tag> from <line>, not a dev build; results may not
  reflect the fix";
* ``unknown``: no tag was read, or the tag does not end in a commit, so the
  line cannot be told. Said as "couldn't confirm", never as a wrong build
  (memory ``transient-failure-stated-as-fact``).

Only the integ family is checked: staging and prod run release and hotfix
lines by design.
"""

from __future__ import annotations

import fnmatch
import re
from typing import Iterable

from .config import settings

_SHA_SUFFIX_RE = re.compile(r"[-_.]([0-9a-f]{7,40})$")


def expected_lines() -> list[str]:
    raw = getattr(settings, "integ_expected_build_lines", None) or "dev,develop,main,master,release*,hotfix*"
    return [p.strip() for p in str(raw).split(",") if p.strip()]


def line_of(tag: str | None) -> str | None:
    """``featureforms-reskin-climb`` for ``featureforms-reskin-climb-c78477f``;
    None when the tag is missing or does not end in a commit."""
    m = _SHA_SUFFIX_RE.search(str(tag or "").strip())
    if not m:
        return None
    line = str(tag).strip()[: m.start()]
    return line or None


def _key(text: str | None) -> str:
    """Branch names lose their slash in a tag: compare letters and digits only."""
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def _matches(line: str, patterns: Iterable[str]) -> bool:
    lk = _key(line)
    for p in patterns:
        if not p:
            continue
        if any(ch in p for ch in "*?[") and fnmatch.fnmatch(line.lower(), p.lower()):
            return True
        if lk and lk == _key(p):
            return True
    return False


def ticket_branches(target: dict) -> list[str]:
    """The source and destination branches of the PRs that gate ``target``."""
    g = target.get("gate") or {}
    prs = [p for p in (g.get("prs") if g.get("prs") is not None else [g.get("pr")]) if p]
    prs += [p for p in g.get("later") or [] if p]
    out: list[str] = []
    for p in prs:
        for b in (p.get("source_branch"), p.get("destination_branch")):
            if b and b not in out:
                out.append(b)
    return out


def _short(repo: str | None) -> str:
    return str(repo or "").rsplit("/", 1)[-1]


def check(copy: dict, *, repo: str | None = None, family: str = "integ",
          branches: Iterable[str] = ()) -> dict:
    """``{"state", "tag", "line", "env", "text"}`` for one deployed copy."""
    tag = copy.get("tag")
    env = copy.get("env")
    name = _short(repo or copy.get("repo"))
    out = {"state": "unknown", "tag": tag, "line": None, "env": env, "text": None}
    if not tag:
        why = copy.get("error") or "no image tag was read"
        return {**out, "text": f"couldn't confirm which build {family} {name} is on: {why}"}
    line = line_of(tag)
    if line is None:
        return {**out, "text": f"couldn't confirm which branch {family} {name} {tag} was built from: "
                               "the tag does not end in a commit"}
    out["line"] = line
    if _matches(line, expected_lines()) or _matches(line, branches):
        return {**out, "state": "expected"}
    return {**out, "state": "other",
            "text": f"{family} {name} is on {tag} from {line}, not a dev build; "
                    "results may not reflect the fix"}


def for_target(target: dict, copies: list[dict], family: str = "integ") -> list[dict]:
    """``check`` for each copy of ``target`` in ``family`` (others are skipped)."""
    from .deploy_check import env_family

    branches = ticket_branches(target)
    return [check(d, repo=target.get("repo"), family=family, branches=branches)
            for d in copies if env_family(d.get("env")) == family]


def wrong(checks: list[dict]) -> list[str]:
    """The warning texts of the copies on another line, once each."""
    out: list[str] = []
    for c in checks:
        if c["state"] == "other" and c["text"] not in out:
            out.append(c["text"])
    return out
