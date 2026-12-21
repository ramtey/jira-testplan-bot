"""Repositories whose code moved, and how to compare across the move (n60).

SK-3196's fix merged in an old repo (#134, merge 84da346) the day before the
team imported that repo into a monorepo. The import rewrote every commit (the
same change has a new id there) and archived the old repo, so its URL still
answers with no redirect. From then on integ ran monorepo builds, and the
sign-off deploy check asked GitHub to compare the old merge commit with a
monorepo build commit in the old repo: a 404, reported as "couldn't confirm
deploy", on a fix that was deployed.

Two kinds of move:

* A rename or transfer keeps commit ids, and GitHub redirects the old name
  (``GitHubClient`` follows redirects). Nothing to configure; an entry with a
  bare new name only skips the redirect.
* An import that rewrites history needs the old-to-new commit map the import
  left behind: a TSV of ``old<TAB>new`` lines (a header line is fine) at a path
  in the new repo's default branch.

Which repos moved, and where their maps live, is team-specific, so it is
configuration (``REPO_MOVES``), empty by default.

Every answer is a commit to compare or a reason it cannot be had. A map that
could not be read, or that does not hold the commit, is never guessed past.
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass

logger = logging.getLogger(__name__)

_SHA = re.compile(r"^[0-9a-f]{7,40}$")
# A map read is ~200 KB and one GitHub call; a map never changes once the
# import is done, but keep the cache bounded in time anyway.
MAP_TTL_SECONDS = 6 * 3600
_maps: dict[tuple[str, str], tuple[float, dict[str, str]]] = {}


@dataclass(frozen=True)
class RepoMove:
    old: str
    new: str
    commit_map: str | None = None  # path in `new`; None when commit ids were kept


def moves() -> dict[str, RepoMove]:
    """The configured moves, keyed by the old repo in lower case."""
    from .config import settings

    out: dict[str, RepoMove] = {}
    for old, raw in (settings.repo_moves or {}).items():
        if isinstance(raw, str):
            new, cmap = raw, None
        elif isinstance(raw, dict):
            new, cmap = raw.get("repo"), raw.get("commit_map")
        else:
            continue
        if not old or not new or "/" not in old or "/" not in new:
            logger.warning("REPO_MOVES entry %r -> %r is not owner/name; ignored", old, raw)
            continue
        out[old.strip().lower()] = RepoMove(old.strip(), new.strip(), (cmap or "").strip() or None)
    return out


def move_for(repo: str | None) -> RepoMove | None:
    return moves().get((repo or "").strip().lower()) if repo else None


def parse_commit_map(text: str) -> dict[str, str]:
    """``{old: new}`` from ``old<TAB>new`` lines; anything else is skipped."""
    out: dict[str, str] = {}
    for line in (text or "").splitlines():
        parts = line.strip().split()
        if len(parts) >= 2:
            old, new = parts[0].lower(), parts[1].lower()
            if _SHA.match(old) and _SHA.match(new):
                out[old] = new
    return out


def clear_cache() -> None:
    _maps.clear()


async def load_commit_map(github, move: RepoMove) -> dict[str, str] | None:
    """The move's commit map, or None when it could not be read (not cached)."""
    if not move.commit_map:
        return None
    key = (move.new.lower(), move.commit_map)
    hit = _maps.get(key)
    if hit and time.monotonic() - hit[0] < MAP_TTL_SECONDS:
        return hit[1]
    try:
        files = await github.fetch_files_at_ref(move.new, None, [move.commit_map],
                                                max_bytes=20_000_000)
    except Exception as e:
        logger.warning("could not read the commit map %s:%s: %s", move.new, move.commit_map, e)
        return None
    if move.commit_map not in files:
        logger.warning("could not read the commit map %s:%s", move.new, move.commit_map)
        return None
    cmap = parse_commit_map(files[move.commit_map])
    if not cmap:
        logger.warning("commit map %s:%s holds no commit pairs", move.new, move.commit_map)
        return None
    _maps[key] = (time.monotonic(), cmap)
    return cmap


def lookup(cmap: dict[str, str], sha: str | None) -> str | None:
    """The new id of `sha` (full or an unambiguous prefix of 7+), else None."""
    s = (sha or "").strip().lower()
    if not _SHA.match(s):
        return None
    if s in cmap:
        return cmap[s]
    if len(s) == 40:
        return None
    hits = [new for old, new in cmap.items() if old.startswith(s)]
    return hits[0] if len(hits) == 1 else None


@dataclass
class Resolved:
    """Where to compare a moved repo's commits: ``repo``, ``base``, ``head``;
    or ``problem`` saying why that cannot be told (then do not compare)."""
    repo: str
    base: str | None
    head: str | None
    moved: RepoMove | None = None
    problem: str | None = None

    def note(self) -> str | None:
        """A short note for a reader, e.g. ``compared in acme/mono (moved from acme/api)``."""
        if not self.moved or self.problem:
            return None
        return f"compared in {self.repo} (moved from {self.moved.old})"


async def resolve(github, repo: str, base: str | None, head: str | None) -> Resolved:
    """Translate a compare of `base...head` in `repo` across a configured move.

    `base` is the fix commit (from the old repo); it must map, or the answer
    is a ``problem``. `head` is a build commit, which may come from either
    side of the move: one the map knows is translated, any other is taken as
    the new repo's own.
    """
    move = move_for(repo)
    if move is None:
        return Resolved(repo, base, head)
    if not move.commit_map:
        return Resolved(move.new, base, head, move)
    cmap = await load_commit_map(github, move)
    if cmap is None:
        return Resolved(move.new, None, None, move,
                        problem=f"{move.old} moved to {move.new}; its commit map "
                                f"{move.commit_map} could not be read")
    new_base = lookup(cmap, base) if base else None
    if base and not new_base:
        return Resolved(move.new, None, None, move,
                        problem=f"{move.old} moved to {move.new}; commit {base[:9]} "
                                f"is not in its commit map")
    new_head = (lookup(cmap, head) or head) if head else None
    return Resolved(move.new, new_base, new_head, move)


def following_moves(compare):
    """Wrap a ``compare(repo, base, head)`` (``GitHubClient.compare_commits``'s
    shape) so a moved repo's commits are compared in the repo they moved to.
    An untranslatable commit answers None (could not tell), as a failed
    compare does."""
    from .github_client import GitHubClient

    async def wrapped(repo, base, head):
        if move_for(repo) is None:
            return await compare(repo, base, head)
        r = await resolve(GitHubClient(), repo, base, head)
        if r.problem:
            logger.warning("compare %s %s...%s: %s", repo, (base or "")[:7], (head or "")[:7], r.problem)
            return None
        return await compare(r.repo, r.base, r.head)
    return wrapped
