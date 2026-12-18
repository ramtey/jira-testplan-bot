"""Doc-only tickets: the deliverable is a document, not code (n57).

SK-3414 ("Mobile embedding doc: add a Forms onboarding section") is a Task
whose whole change is a section in a shared doc; the developer handed it back
with a comment linking the doc. It has no PR anywhere, so the watcher skipped
it every sweep as ``no_merged_pr`` and auto-intake as ``no_plan`` / ``no_pr``.

A ticket is doc-only when, and only when, all of these hold:

* it has no GitHub PR at all: none in the development panel, none pasted in
  the description or comments (callers check this; any PR, open or merged,
  keeps the ticket on the code path and its gates);
* it is not an Epic (never planned) or a Bug (a bug's fix is code);
* its summary or labels name a doc deliverable (``doc``, ``docs``,
  ``documentation``, ``runbook``, ``playbook``, ``readme``, ``wiki``,
  ``confluence``; never ``document``, which is a SkySlope product noun);
* it links the doc: a Confluence page (``<site>.atlassian.net/wiki/...``) or a
  Google Doc, Sheet or Slides file, in the description, a comment or a Jira
  remote link.

The plan then checks the doc itself (section present, content matches the
ask, links work) from the description and comments; Confluence pages are
already read into the prompt by ``confluence_client``, Google files are not.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

from .pr_links import _texts

DOC_LINK_RE = re.compile(
    r"https?://(?:"
    r"[A-Za-z0-9-]+\.atlassian\.net/wiki/"
    r"|docs\.google\.com/(?:document|spreadsheets|presentation)/d/"
    r")[^\s<>\"'\])]*",
    re.IGNORECASE,
)

# Whole words only; "document(s)" is deliberately absent (Forms, DigiSign and
# Transactions all have "documents", so the word names a feature, not a doc).
_DOC_WORD_RE = re.compile(
    r"\b(?:docs?|documentation|runbooks?|playbooks?|readme|wiki|confluence)\b",
    re.IGNORECASE,
)
DOC_LABELS = frozenset({"doc", "docs", "documentation", "doc-only", "doc_only", "runbook"})
# Epic is never planned; a Bug's fix is code even when a doc is linked.
NOT_DOC_ONLY_TYPES = frozenset({"epic", "bug"})


def doc_links_in(*docs: Any) -> list[str]:
    """Doc URLs in ``docs`` (ADF, strings, Jira comment objects, payload
    comment dicts or lists of them), first-seen order, deduplicated."""
    seen: dict[str, str] = {}
    for doc in docs:
        for text in _texts(_bodies(doc)):
            for m in DOC_LINK_RE.finditer(text):
                url = m.group(0).rstrip(".,;:")
                seen.setdefault(url.lower(), url)
    return list(seen.values())


def _bodies(doc: Any) -> Any:
    """A comment object (``{"body": ...}``) is read through its body."""
    if isinstance(doc, dict) and "body" in doc and "type" not in doc:
        return doc["body"]
    if isinstance(doc, list):
        return [_bodies(d) for d in doc]
    return doc


def names_doc_deliverable(summary: str | None, labels: Iterable[str] | None = None) -> bool:
    if any((lb or "").strip().lower() in DOC_LABELS for lb in labels or ()):
        return True
    return bool(_DOC_WORD_RE.search(summary or ""))


def doc_only_links(*, issue_type: str | None, summary: str | None,
                   labels: Iterable[str] | None = None, texts: Iterable[Any] = (),
                   remote_urls: Iterable[str] | None = None) -> list[str]:
    """The doc links that make a PR-less ticket doc-only, or [] when it is not.

    The caller has already established that the ticket has no PR anywhere;
    this never looks at PRs.
    """
    if not could_be_doc_only(issue_type, summary, labels):
        return []
    return doc_links_in(*texts, list(remote_urls or []))


def could_be_doc_only(issue_type: str | None, summary: str | None,
                      labels: Iterable[str] | None = None) -> bool:
    """Type and summary/labels allow doc-only; the doc link is still needed."""
    if (issue_type or "").strip().lower() in NOT_DOC_ONLY_TYPES:
        return False
    return names_doc_deliverable(summary, labels)
