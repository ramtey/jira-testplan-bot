"""Which tickets in the QA queue are one piece of work, and so get one plan.

The problem this solves
-----------------------
The watcher used to plan every queued ticket on its own. Two tickets fixed by
the same pull request got two plans, two Jira comments and two UAT runs over
the same code, and the tester ran the shared cases twice. Multi-ticket mode
(``generate_multi``) already writes one plan across several tickets, but only
a person ever invoked it, by typing the keys into the UI. Grouping by epic
would not have helped: related work routinely sits under different epics
(a backend story under the API epic, its mobile story under the app epic), and
one epic holds plenty of tickets that have nothing to do with each other.

So the epic is deliberately **not** a signal, in either direction. Two
tickets are related when the work itself ties them together:

* ``shared_pr`` — the same pull request is linked to both. The strongest
  signal: it is literally the same code change.
* ``shared_branch`` — PRs from the same source branch in the same repo
  (a re-opened or split PR). Default branches (main, develop, ...) never
  count: every PR into them shares that "branch".
* ``issue_link`` — an explicit Jira issue link of any type between the two.
  Only an edge when *both* tickets are being planned now: a "relates to" link
  to a ticket elsewhere on the board pulls nothing in.
* ``parent_child`` — one is the other's parent, when that parent is not an
  epic (a story and its sub-task). An epic is never a parent here, for the
  reason above.

What is deliberately not a signal: overlapping changed files. Unrelated
tickets touch the same hub files (route tables, lockfiles, a shared
constants module) all the time, and a false merge is worse than a missed
one — it puts one ticket's cases on another ticket's tester.

Groups are the connected components of those relations, capped at
``max_size``. A component bigger than the cap is not merged at all: a chain of
"relates to" links across half the sprint is more likely a habit than one
piece of work, and one 20-ticket plan is worse than 20 small ones.

Everything here is pure: the watcher fetches, this decides.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from ..source_grounding import PR_STATE_CLOSED_UNMERGED, classify_pr_state

SIGNAL_SHARED_PR = "shared_pr"
SIGNAL_SHARED_BRANCH = "shared_branch"
SIGNAL_ISSUE_LINK = "issue_link"
SIGNAL_PARENT_CHILD = "parent_child"
ALL_SIGNALS: tuple[str, ...] = (
    SIGNAL_SHARED_PR,
    SIGNAL_SHARED_BRANCH,
    SIGNAL_ISSUE_LINK,
    SIGNAL_PARENT_CHILD,
)

# The trigger the watcher records on the runs it starts. A multi-ticket run
# with this trigger and a recorded host is a group the bot formed itself, so
# the bot also posts it and queues its UAT run. A batch a person put together
# in the UI keeps its old rule: where it goes is the tester's call.
WATCHER_TRIGGER = "watcher"

# Source branches every PR into a repo shares. A match on one says nothing.
_SHARED_BRANCH_NAMES = frozenset({
    "main", "master", "develop", "development", "dev", "trunk", "staging",
    "stage", "production", "prod", "integ", "integration", "qa", "uat",
    "release", "head",
})
_SHARED_BRANCH_PREFIXES = ("release/", "hotfix/release", "dependabot/", "renovate/")

_GITHUB_PR = re.compile(r"github\.com/([^/\s]+/[^/\s]+)/pulls?/(\d+)", re.IGNORECASE)
_TICKET_KEY = re.compile(r"(?<![A-Z0-9])([A-Z][A-Z0-9_]+-\d+)(?![0-9])")


@dataclass(frozen=True)
class Relation:
    """One reason two tickets are the same piece of work."""

    a: str
    b: str
    signal: str
    detail: str

    def describe(self) -> str:
        return f"{self.a}~{self.b} {self.signal} ({self.detail})"


@dataclass
class TicketGroup:
    """Tickets to plan together. A group of one is planned as before."""

    keys: list[str]
    relations: list[Relation] = field(default_factory=list)
    # Set on each ticket of a component bigger than the cap, which is planned
    # alone; the size is kept so the sweep can say why.
    oversized_component: int = 0

    @property
    def is_group(self) -> bool:
        return len(self.keys) > 1

    def why(self) -> str:
        """One line naming what tied the group together, for logs and outcomes."""
        if not self.relations:
            return ""
        seen: list[str] = []
        for r in self.relations:
            line = f"{r.signal} {r.detail}"
            if line not in seen:
                seen.append(line)
        return "; ".join(seen)


def parse_signals(raw: str | Iterable[str] | None) -> tuple[str, ...]:
    """The enabled signals, from a comma list (``WATCH_GROUP_SIGNALS``).

    An unknown name is an error rather than ignored: a typo would otherwise
    switch grouping off silently while the setting reads as configured.
    """
    if raw is None:
        return ALL_SIGNALS
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    names = [s.strip().lower() for s in items if s and s.strip()]
    unknown = [n for n in names if n not in ALL_SIGNALS]
    if unknown:
        raise ValueError(
            f"unknown related-ticket signal(s) {unknown}; known: {', '.join(ALL_SIGNALS)}"
        )
    return tuple(dict.fromkeys(names))


# ---------------------------------------------------------------------------
# Reading a ticket
# ---------------------------------------------------------------------------


def _pull_requests(ticket: Mapping) -> list[dict]:
    """PRs that still describe code: merged, open or unknown — not abandoned.

    A PR closed without merging is code that will never ship, so two tickets
    sharing one share nothing that is being tested.
    """
    dev = ticket.get("development_info") or {}
    if not isinstance(dev, Mapping):
        return []
    return [
        pr for pr in dev.get("pull_requests") or []
        if isinstance(pr, Mapping) and classify_pr_state(dict(pr)) != PR_STATE_CLOSED_UNMERGED
    ]


def _repo_of(pr: Mapping) -> str | None:
    repo = pr.get("repository")
    if isinstance(repo, str) and repo.strip():
        return repo.strip().lower()
    m = _GITHUB_PR.search(str(pr.get("url") or ""))
    return m.group(1).lower() if m else None


def pr_identity(pr: Mapping) -> str | None:
    """A stable name for one PR: ``owner/repo#n`` when it can be read, else
    its URL normalised. Jira's dev panel and the GitHub enrichment spell the
    same PR's URL differently (``/pull/`` vs ``/pulls/``, a trailing slash, a
    ``/files`` suffix), so comparing raw URLs would miss real matches."""
    repo = _repo_of(pr)
    number = pr.get("number")
    if repo and isinstance(number, int):
        return f"{repo}#{number}"
    url = str(pr.get("url") or "").strip()
    m = _GITHUB_PR.search(url)
    if m:
        return f"{m.group(1).lower()}#{int(m.group(2))}"
    if not url:
        return None
    return url.split("?", 1)[0].split("#", 1)[0].rstrip("/").lower()


def branch_identity(pr: Mapping) -> str | None:
    """``owner/repo@branch`` for a PR's source branch, or None when that branch
    is one every PR shares (or cannot be read)."""
    branch = str(pr.get("source_branch") or "").strip()
    repo = _repo_of(pr)
    if not branch or not repo:
        return None
    low = branch.lower()
    if low in _SHARED_BRANCH_NAMES or low.startswith(_SHARED_BRANCH_PREFIXES):
        return None
    return f"{repo}@{branch}"


def _link_keys(ticket: Mapping) -> set[str]:
    """Every ticket this one has a Jira issue link to, whatever the link type.

    ``link_keys`` carries all of them (relates to, duplicates, clones, ...);
    the typed ``linked_issues`` / ``linked_info`` lists only blocks and causes,
    and are read too so a payload without ``link_keys`` still works.
    """
    keys: set[str] = set()
    for k in ticket.get("link_keys") or []:
        if isinstance(k, str) and k.strip():
            keys.add(k.strip().upper())
    for field_name in ("linked_issues", "linked_info"):
        typed = ticket.get(field_name) or {}
        if not isinstance(typed, Mapping):
            continue
        for links in typed.values():
            for link in links or []:
                key = link.get("key") if isinstance(link, Mapping) else None
                if isinstance(key, str) and key.strip() and key.strip().upper() != "UNKNOWN":
                    keys.add(key.strip().upper())
    return keys


def _parent_key(ticket: Mapping) -> str | None:
    """The parent's key, unless the parent is an epic (never a grouping signal)."""
    parent = ticket.get("parent") or ticket.get("parent_info") or {}
    if not isinstance(parent, Mapping):
        return None
    if str(parent.get("issue_type") or "").strip().lower() == "epic":
        return None
    key = parent.get("key")
    return key.strip().upper() if isinstance(key, str) and key.strip() else None


def mentioned_keys(ticket_key: str, ticket: Mapping, projects: Iterable[str]) -> set[str]:
    """Other tickets of `projects` named in this ticket's PR titles or branches.

    Jira links a PR to every key its title or branch names, so a key found
    there is a ticket the same PR is (or soon will be) linked to — a sibling
    that may not have reached the queue yet. Restricted to the watched
    projects so ``UTF-8`` or ``ISO-8601`` in a title is not a ticket.
    """
    prefixes = {p.upper() for p in projects}
    own = ticket_key.upper()
    found: set[str] = set()
    for pr in _pull_requests(ticket):
        for text in (pr.get("title"), pr.get("source_branch")):
            for key in _TICKET_KEY.findall(str(text or "").upper()):
                if key != own and key.split("-", 1)[0] in prefixes:
                    found.add(key)
    return found


# ---------------------------------------------------------------------------
# Relating and grouping
# ---------------------------------------------------------------------------


def find_relations(
    tickets: Mapping[str, Mapping], *, signals: Sequence[str] = ALL_SIGNALS
) -> list[Relation]:
    """Every relation between two of `tickets` (keyed by ticket key)."""
    keys = [k.upper() for k in tickets]
    by_key = {k.upper(): v for k, v in tickets.items()}
    enabled = set(signals)
    out: list[Relation] = []

    def _shared(identity_of, signal: str) -> None:
        owners: dict[str, list[str]] = {}
        for key in keys:
            ids = {i for pr in _pull_requests(by_key[key]) if (i := identity_of(pr))}
            for i in ids:
                owners.setdefault(i, []).append(key)
        for ident, owner_keys in owners.items():
            for a, b in zip(owner_keys, owner_keys[1:]):
                out.append(Relation(a, b, signal, ident))

    if SIGNAL_SHARED_PR in enabled:
        _shared(pr_identity, SIGNAL_SHARED_PR)
    if SIGNAL_SHARED_BRANCH in enabled:
        _shared(branch_identity, SIGNAL_SHARED_BRANCH)

    present = set(keys)
    if SIGNAL_ISSUE_LINK in enabled:
        for key in keys:
            for other in sorted((_link_keys(by_key[key]) & present) - {key}):
                a, b = sorted((key, other))
                rel = Relation(a, b, SIGNAL_ISSUE_LINK, f"{a}<->{b}")
                if rel not in out:
                    out.append(rel)
    if SIGNAL_PARENT_CHILD in enabled:
        for key in keys:
            parent = _parent_key(by_key[key])
            if parent and parent in present and parent != key:
                out.append(Relation(parent, key, SIGNAL_PARENT_CHILD, f"{key} is under {parent}"))
    return out


def group_related(
    keys_in_order: Sequence[str],
    tickets: Mapping[str, Mapping],
    *,
    signals: Sequence[str] = ALL_SIGNALS,
    max_size: int = 6,
) -> list[TicketGroup]:
    """Split `keys_in_order` into groups to plan, in queue order.

    Each group is a connected component of the relations, members in queue
    order, groups ordered by their first member. Every key ends up in exactly
    one group; a ticket related to nothing is a group of one.
    """
    order = [k.upper() for k in keys_in_order]
    rank = {k: i for i, k in enumerate(order)}
    relations = find_relations({k: tickets.get(k) or tickets.get(k.lower()) or {} for k in order},
                               signals=signals)

    parent = {k: k for k in order}

    def find(k: str) -> str:
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for r in relations:
        ra, rb = find(r.a), find(r.b)
        if ra != rb:
            # The earlier ticket in the queue is the root, so a group sorts by
            # its first member without a second pass.
            first, second = sorted((ra, rb), key=rank.__getitem__)
            parent[second] = first

    components: dict[str, list[str]] = {}
    for k in order:
        components.setdefault(find(k), []).append(k)

    groups: list[TicketGroup] = []
    for root in sorted(components, key=rank.__getitem__):
        members = components[root]
        member_set = set(members)
        rels = [r for r in relations if r.a in member_set and r.b in member_set]
        if len(members) > 1 and max_size > 0 and len(members) > max_size:
            for k in members:
                groups.append(TicketGroup(
                    [k], [r for r in rels if k in (r.a, r.b)], oversized_component=len(members),
                ))
            continue
        groups.append(TicketGroup(members, rels))
    return groups


def is_watcher_group(run) -> bool:
    """Whether `run` (a ``Run`` or a runs-by-ticket row dict) is a group plan
    the watcher formed: several tickets, the watcher's trigger, a recorded host.

    Only these are posted and given a UAT run unattended. A batch put
    together by a person keeps the existing rule — its host is their call.
    """
    get = run.get if isinstance(run, Mapping) else (lambda name: getattr(run, name, None))
    keys = get("ticket_keys") or []
    return len(keys) > 1 and get("trigger") == WATCHER_TRIGGER and bool(get("batch_host_key"))
