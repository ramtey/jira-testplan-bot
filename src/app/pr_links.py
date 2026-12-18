"""GitHub pull-request links pasted into a ticket's description or comments.

Jira's development panel lists only PRs its GitHub integration saw name the
ticket. A PR that merged before the ticket existed (SK-3397..3480: the
SkySlope MCP launch tickets, filed after the code shipped) is linked by hand,
as a URL in a comment, and the panel stays empty. Every reader of "the
ticket's PRs" (plan generation, auto-intake's merged-PR gate, the UAT build
check and the sign-off deploy check behind ``pass_ticket``) takes the same
links from here, so they all see the same set.

Only PRs in the team's GitHub orgs count: a link to an upstream library's PR
in a comment is context, not this ticket's change. The orgs are
``GITHUB_ORGS`` when set, else the owners of the repos already configured
(``DEPLOYMENTS_REPOS``, ``DEPLOY_STATE_SOURCES``, ``GITHUB_HEALTHCHECK_REPO``);
with none of those, any org counts.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

from .config import settings

# owner, repo, number. Tolerates www., /pulls/, a trailing /files or #anchor.
PR_URL_RE = re.compile(
    r"https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pulls?/(\d+)",
    re.IGNORECASE,
)


def github_orgs() -> set[str]:
    """Lower-cased orgs whose PRs count; empty means any org."""
    explicit = {o.strip().lower() for o in (settings.github_orgs or []) if o and o.strip()}
    if explicit:
        return explicit
    repos: list[str] = list(settings.deployments_repos or [])
    repos += list((settings.deploy_state_sources or {}).keys())
    if settings.github_healthcheck_repo:
        repos.append(settings.github_healthcheck_repo)
    return {r.split("/", 1)[0].strip().lower() for r in repos if r and "/" in r}


def canonical_pr_url(url: str | None) -> str | None:
    """``https://github.com/<owner>/<repo>/pull/<n>``, or None for a non-PR URL."""
    m = PR_URL_RE.search(url or "")
    if not m:
        return None
    owner, repo, n = m.groups()
    return f"https://github.com/{owner}/{repo}/pull/{int(n)}"


def _texts(node: Any) -> Iterable[str]:
    """Every string in an ADF tree a URL can hide in: text, smart-link
    ``attrs.url`` and link-mark ``href``. Plain strings pass through."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, list):
        for item in node:
            yield from _texts(item)
    elif isinstance(node, dict):
        if isinstance(node.get("text"), str):
            yield node["text"]
        attrs = node.get("attrs")
        if isinstance(attrs, dict):
            for k in ("url", "href"):
                if isinstance(attrs.get(k), str):
                    yield attrs[k]
        for mark in node.get("marks") or []:
            if isinstance(mark, dict) and isinstance((mark.get("attrs") or {}).get("href"), str):
                yield mark["attrs"]["href"]
        if "content" in node:
            yield from _texts(node["content"])


def pr_urls_in(*docs: Any, orgs: set[str] | None = None) -> list[str]:
    """Canonical PR URLs found in ``docs`` (ADF dicts, strings, Jira comment
    objects or lists of them), first-seen order, deduplicated, scoped to
    ``orgs`` (default ``github_orgs()``; empty = any)."""
    allowed = github_orgs() if orgs is None else {o.lower() for o in orgs}
    seen: dict[str, str] = {}
    for doc in docs:
        if isinstance(doc, dict) and "body" in doc and "type" not in doc:
            doc = doc["body"]  # a Jira comment object
        if isinstance(doc, list):
            doc = [d["body"] if isinstance(d, dict) and "body" in d and "type" not in d else d
                   for d in doc]
        for text in _texts(doc):
            for m in PR_URL_RE.finditer(text):
                owner = m.group(1)
                if allowed and owner.lower() not in allowed:
                    continue
                url = canonical_pr_url(m.group(0))
                seen.setdefault(url.lower(), url)
    return list(seen.values())
