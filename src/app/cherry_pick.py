"""Is a merged fix in a build that does not contain its merge commit?

A fix cherry-picked onto a release branch is in the build under another
commit, so an ancestry compare alone reads it as missing (SK-3031 runs 88
and 95: Ram saw the fix working on integ while the bot said it was not
deployed). When the compare says the build and the fix ``diverged``, the
build's own commits since they split are read once, and the fix is looked
for by, strongest first:

1. a commit message naming the PR (``(#243)``) or a ``cherry picked from
   commit <sha>`` note naming the fix's merge or head commit;
2. a commit naming the ticket key or carrying the PR's title, confirmed as
   the same patch by ``git patch-id --stable``;
3. the same change: every line the fix adds is added in the build's version
   of the fix's files since the split.

Three answers, never collapsed: in the build, not in the build (the build's
commits were all read and none touches the fix's files, or the fix's lines
are absent), and couldn't confirm (any read failed, the list was cut short,
or the evidence is partial). The repo's recurring bug class is a failed
lookup stated as a fact (memory ``transient-failure-stated-as-fact``), so an
unknown is never "missing".
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

_KEY_RE = re.compile(r"\b[A-Z][A-Z0-9]+-\d+\b")
_PICKED_RE = re.compile(r"cherry[- ]picked from commit ([0-9a-f]{7,40})", re.IGNORECASE)
_TITLE_NUM_RE = re.compile(r"\s*\(#\d+\)\s*$")
_MAX_CANDIDATES = 3
_MIN_LINE = 4


def _sha7(s: str | None) -> str:
    return (s or "")[:7]


def pr_keys(pr: dict) -> set[str]:
    keys = {k.upper() for k in pr.get("ticket_keys") or [] if isinstance(k, str)}
    keys |= set(_KEY_RE.findall(pr.get("title") or ""))
    return keys


def pr_shas(pr: dict) -> set[str]:
    return {s for s in (pr.get("merge_commit_sha"), pr.get("head_sha")) if s}


def names_pr(message: str, pr: dict) -> str | None:
    """How ``message`` names this PR, or None: by number or by a
    cherry-pick note naming one of its commits."""
    n = pr.get("number")
    if n and re.search(rf"(?<![\w/])#{int(n)}\b", message or ""):
        return f"names #{n}"
    for m in _PICKED_RE.finditer(message or ""):
        if any(s.startswith(m.group(1)) or m.group(1).startswith(s) for s in pr_shas(pr)):
            return f"says it was cherry-picked from {_sha7(m.group(1))}"
    return None


def _first_line(text: str | None) -> str:
    return _TITLE_NUM_RE.sub("", (text or "").strip().splitlines()[0] if (text or "").strip() else "").strip()


def is_candidate(message: str, pr: dict) -> bool:
    """A commit that may be the fix under another commit: it names the
    ticket, or its first line is the PR's title. Only a patch check makes it
    a match."""
    title = _first_line(pr.get("title"))
    if title and _first_line(message).lower() == title.lower():
        return True
    return bool(pr_keys(pr) & set(_KEY_RE.findall(message or "")))


def diff_files(diff: str) -> dict[str, list[str]]:
    """``{path: [added lines]}`` from a unified diff (``git diff`` format)."""
    out: dict[str, list[str]] = {}
    current = None
    for line in (diff or "").splitlines():
        if line.startswith("diff --git "):
            m = re.match(r"diff --git a/(.+?) b/(.+)$", line)
            current = m.group(2) if m else None
            if current:
                out.setdefault(current, [])
        elif line.startswith("+++ "):
            path = line[4:].strip()
            if path != "/dev/null":
                current = path[2:] if path.startswith("b/") else path
                out.setdefault(current, [])
        elif current and line.startswith("+") and not line.startswith("+++"):
            out[current].append(line[1:])
    return out


def patch_added(patch: str | None) -> list[str]:
    """Added lines of one file's patch (GitHub's ``files[].patch``)."""
    return [ln[1:] for ln in (patch or "").splitlines() if ln.startswith("+") and not ln.startswith("+++")]


def _meaningful(lines: list[str]) -> list[str]:
    stripped = [ln.strip() for ln in lines if ln.strip()]
    long = [ln for ln in stripped if len(ln) >= _MIN_LINE]
    return long or stripped


async def patch_id(diff: str | None) -> str | None:
    """``git patch-id --stable`` of a diff; None when git gives none."""
    if not diff:
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", "patch-id", "--stable", stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(diff.encode()), timeout=20)
    except Exception as e:  # noqa: BLE001 — no patch id is "couldn't check"
        logger.warning("git patch-id failed: %s", type(e).__name__)
        return None
    first = out.decode(errors="replace").split()
    return first[0] if first else None


def same_change(fix: dict[str, list[str]], build_files: list[dict]) -> tuple[bool | None, str]:
    """Whether the build's changes since the split add every line the fix
    adds, in the fix's files. ``(None, why)`` when the lines cannot decide."""
    by_name = {f.get("filename"): f for f in build_files if isinstance(f, dict)}
    overlap = [p for p in fix if p in by_name]
    if not overlap:
        return False, "no build commit since the split touches the fix's files"
    want = {p: _meaningful(fix[p]) for p in overlap}
    if not any(want.values()):
        return None, "the fix only removes lines, which a line check cannot confirm"
    found = total = 0
    for p, lines in want.items():
        patch = by_name[p].get("patch")
        if patch is None:
            return None, f"GitHub gave no patch for {p}"
        have = {ln.strip() for ln in patch_added(patch)}
        total += len(lines)
        found += sum(1 for ln in lines if ln in have)
    files = ", ".join(sorted(overlap))
    if found == total:
        return True, f"every line the fix adds is in the build's {files}"
    if found == 0 and len(overlap) == len(fix):
        return False, f"the build changed {files} since the split, but none of the fix's lines"
    return None, f"the build has {found} of the fix's {total} added lines in {files}"


async def find_in_build(github, repo: str, pr: dict, pr_commit: str, deployed: str,
                        cache: dict | None = None) -> tuple[bool | None, str]:
    """``(included, detail)`` for a merged PR whose merge commit the build
    does not contain (the compare said ``diverged``)."""
    cache = cache if cache is not None else {}
    detail_fn = getattr(github, "compare_detail", None)
    diff_fn = getattr(github, "commit_diff", None)
    if detail_fn is None or diff_fn is None:
        return None, "the build is on another line and its commits could not be read for a cherry-pick"
    ck = ("cmp", repo, pr_commit, deployed)
    if ck not in cache:
        cache[ck] = await detail_fn(repo, pr_commit, deployed)
    det = cache[ck]
    if det is None:
        return None, "the build is on another line and GitHub would not list its commits"
    commits = det.get("commits") or []
    for c in commits:
        how = names_pr(c.get("message") or "", pr)
        if how:
            return True, f"cherry-picked: build commit {_sha7(c.get('sha'))} {how}"

    async def diff_of(sha: str) -> str | None:
        k = ("diff", repo, sha)
        if k not in cache:
            cache[k] = await diff_fn(repo, sha)
        return cache[k]

    fix_diff = await diff_of(pr_commit)
    unsure = None
    candidates = [c for c in commits if is_candidate(c.get("message") or "", pr)][:_MAX_CANDIDATES]
    if candidates:
        fix_id = await patch_id(fix_diff)
        for c in candidates:
            cid = await patch_id(await diff_of(c.get("sha") or ""))
            if fix_id and cid and fix_id == cid:
                return True, f"cherry-picked: build commit {_sha7(c.get('sha'))} is the same patch (git patch-id)"
            if not (fix_id and cid):
                unsure = f"build commit {_sha7(c.get('sha'))} names the ticket but its patch could not be compared"
    if fix_diff is None:
        return None, "the build is on another line and the fix's diff could not be read"
    verdict, why = same_change(diff_files(fix_diff), det.get("files") or [])
    complete = bool(det.get("commits_complete")) and bool(det.get("files_complete"))
    if verdict is True:
        return True, f"same change: {why}"
    if verdict is False and complete and not unsure:
        return False, (f"the build is on another line ({det.get('ahead_by')} commit(s) since it split "
                       f"from the fix): no commit names #{pr.get('number')} or the ticket, and {why}")
    if verdict is False and not complete:
        why = f"{why}, but GitHub listed only part of the build's commits"
    return None, f"couldn't confirm a cherry-pick: {unsure or why}"
