"""Runner-capability labels for open gap cases (n73).

A gap worker (``testplan uat-gap``) is read-only and has no simulator: the
gap-ready guidance gives it 0 heavy slots. Until now every open case looked
the same to it, so a lead started a worker on SK-3036 (all iPad cases) or
SK-3372 (cards in an AI client) and the worker found out case by case that it
could do nothing. Each open case now says what a runner needs beyond a
browser and the APIs, read only from the stored plan and the run:

* ``needs-sim``: the case runs on the iOS/Android app. Surface ``mobile``
  (``mobile_build.is_mobile_case``, the same test the build check uses), or a
  bare regression item (no surface) whose repo ships through an app store
  (the build target's platform ``ios`` / ``android``). A case with its own
  non-mobile surface (``backend_http`` on a mobile repo, SK-3023) is not one.
* ``needs-card-host``: an MCP Apps card a person works in an AI client
  (SK-3372's address picker, SK-3478's upload cards). A web or manual case
  whose text names an AI host *and* a card, or (on an MCP server) whose step
  inputs cite a card source file, even when its text never says "card". A raw
  MCP client call (``backend_http``) is not one.
* ``manual-only``: a person runs it. The plan marks it ``manual_only`` (and no
  simulator or card host already says why), or a gap worker already reported
  it Not Run ``not_automatable`` / ``permission_denied`` (SK-3371 run 292:
  "Close with: integ Mongo read"). Not something an automated or read-only
  worker can run, so ``uat_gap`` keeps it out of ``worker_case_ids`` and
  ``read_only_case_ids`` and lists it as ``manual_case_ids``; a person still
  records it through the gap results.
* ``needs-vault-caps``: the case's own text, or a shared precondition it
  cites (``S4``), needs a Vault secret (SK-3023's restricted Places key).
* ``needs-sentry``: the case's own text, or a shared precondition it cites,
  reads Sentry (SK-3033 ``happy_path:0``). The label carries the read-only
  ``testplan sentry-check`` command for it (n77, ``sentry_check.case_hint``).

Only the case's own fields are read (title, preconditions, steps, expected,
how to verify, test data, credentials, environment, setup), never code
citations (``grounded_in``, ``traced_path``, ``signal_sources``): a file named
``SentryLogger.swift`` in a trace is not a step that reads Sentry. A plan-wide
risk that mentions Vault labels no case.

``needs-sim``, ``needs-card-host`` and ``manual-only`` are what a read-only
worker cannot do at all (``NOT_READ_ONLY``). The other two it can, given access, which
``uat-gap --preflight`` checks for Vault.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

NEEDS_SIM = "needs-sim"
NEEDS_CARD_HOST = "needs-card-host"
NEEDS_VAULT_CAPS = "needs-vault-caps"
NEEDS_SENTRY = "needs-sentry"
MANUAL_ONLY = "manual-only"
LABELS = (NEEDS_SIM, NEEDS_CARD_HOST, MANUAL_ONLY, NEEDS_VAULT_CAPS, NEEDS_SENTRY)
#: What a read-only gap worker (no simulator, no AI client, no person) can never run.
NOT_READ_ONLY = frozenset({NEEDS_SIM, NEEDS_CARD_HOST, MANUAL_ONLY})
#: Not Run codes that, from a gap worker, mean a person has to close the case.
GAP_WORKER_MANUAL_CODES = ("not_automatable", "permission_denied")
GAP_WORKER_SOURCE = "gap_runner"
#: The bucket for open cases with no label.
NO_LABEL = "no-special-capability"

APP_STORE_PLATFORMS = ("ios", "android")

#: The case fields that say what a tester does or needs. Code citations are left out.
_TEXT_FIELDS = ("title", "preconditions", "steps", "expected", "how_to_verify", "test_data",
                "credentials", "environment", "required_setup", "blocked_by_setup", "trigger")

_HOST_RE = re.compile(
    r"\b(?:AI (?:client|assistant|host)|the assistant|in (?:the )?chat|plugin chat|"
    r"Claude(?: Desktop| Code)?|claude\.ai|ChatGPT|MCP (?:host|Apps?))\b", re.I)
_CARD_RE = re.compile(r"\bcards?\b", re.I)
_CARD_SOURCE_RE = re.compile(r"(?:^|[/:])[\w.-]*card[\w.-]*\.(?:tsx?|jsx?|html|vue|svelte)\b", re.I)
_IOS_SOURCE_RE = re.compile(r"\b[\w/+-]+\.(?:swift|xib|storyboard)\b")
_MCP_RE = re.compile(r"\bMCP\b|[\w-]mcp\b|\bmcp[\w-]", re.I)
_VAULT_RE = re.compile(r"\bVault\b|\bvault(?:-safe|\s+kv|\s+read)\b")
_SENTRY_RE = re.compile(r"\bSentry\b", re.I)
_SHARED_REF_RE = re.compile(r"\bS(\d{1,2})\b")
#: ``Vault fnf/agent-calculator/integ-west``, ``NPE Vault github-ci/ios-client/places``,
#: ``prod Vault (fnf/pulse/prod)``: a KV path of mount + at least two segments
#: within a few characters after the word.
_VAULT_PATH_RE = re.compile(
    r"(?P<pre>\b(?:npe|prod(?:uction)?)\s+)?\bVault\b[^.\n]{0,30}?"
    r"(?<![\w/.-])(?P<path>[a-z0-9][a-z0-9_.-]*(?:/[a-z0-9][a-z0-9_.-]*){2,6})", re.I)


def _flatten(value: Any) -> Iterable[str]:
    if value is None:
        return
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from _flatten(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from _flatten(v)
    else:
        yield str(value)


def case_text(content: Any, *, title: str | None = None) -> str:
    """The tester-facing text of one case (a bare regression item is its string)."""
    if isinstance(content, str):
        return "\n".join(t for t in (title, content) if t)
    if not isinstance(content, dict):
        return title or ""
    parts = [title] if title else []
    for key in _TEXT_FIELDS:
        parts.extend(_flatten(content.get(key)))
    return "\n".join(p for p in parts if p)


def shared_preconditions(body: Any) -> dict[str, str]:
    """``{"S4": text}`` from the plan's shared preconditions."""
    out: dict[str, str] = {}
    items = (body or {}).get("shared_preconditions") if isinstance(body, dict) else None
    for item in items or []:
        if isinstance(item, dict) and item.get("id") and item.get("text"):
            out[str(item["id"]).upper()] = str(item["text"])
    return out


def _cited_shared(text: str, shared: dict[str, str]) -> list[tuple[str, str]]:
    seen, out = set(), []
    for m in _SHARED_REF_RE.finditer(text):
        sid = f"S{m.group(1)}"
        if sid in shared and sid not in seen:
            seen.add(sid)
            out.append((sid, shared[sid]))
    return out


def _app_store_repo(case: dict) -> str | None:
    for b in case.get("builds") or []:
        if isinstance(b, dict) and b.get("platform") in APP_STORE_PLATFORMS:
            return b.get("repo") or b.get("platform")
    return None


def _needs_sim(case: dict, content: Any) -> str | None:
    from .mobile_build import is_mobile_case

    surface = case.get("surface") or ""
    probe = {**(content if isinstance(content, dict) else {}), "surface": surface,
             "title": case.get("title") or (content.get("title") if isinstance(content, dict) else None)}
    if surface == "mobile" or (not surface and is_mobile_case(probe, None)):
        return "the case runs on the mobile app (surface mobile)"
    if surface in ("", "manual_only"):
        repo = _app_store_repo(case)
        if repo:
            return f"no surface of its own, and {repo} ships as an app-store build"
    if not surface and isinstance(content, str):
        # A bare item on a run whose build platform was not detected (older
        # runs say "unknown"): an iOS app source in its "at risk via" chain.
        m = _IOS_SOURCE_RE.search(content)
        if m:
            return f"a regression item on iOS app code ({m.group(0)})"
    return None


def _needs_card_host(case: dict, content: Any, text: str) -> str | None:
    surface = case.get("surface") or ""
    if surface not in ("web_ui", "manual_only", ""):
        return None
    host, card = _HOST_RE.search(text), _CARD_RE.search(text)
    if host and card:
        return f"an MCP Apps card in an AI client ('{host.group(0)}' … '{card.group(0)}')"
    # A card source file counts only on an MCP server: a web app's
    # ``TransactionCard.tsx`` is an ordinary page, not a card in a host.
    # The docstring's rule: a cited card source file is enough on its own; the
    # word "card" in the text is not required (F2).
    mcp = _MCP_RE.search(text) or any(_MCP_RE.search(str(r)) for r in case.get("repos") or [])
    if not mcp:
        return None
    inputs = content.get("surface_inputs") if isinstance(content, dict) else None
    sources = [str(i.get("source") or "") for i in inputs or [] if isinstance(i, dict)]
    if not surface and isinstance(content, str):
        sources.append(content)  # a bare item cites its card in its "at risk via" chain
    for src in sources:
        m = _CARD_SOURCE_RE.search(src)
        if m:
            return f"a step works on an MCP card ({m.group(0).lstrip('/:')})"
    return None


def _manual_only(case: dict) -> str | None:
    if (case.get("surface") or "") == "manual_only":
        return "the plan marks this case manual only: a person runs it"
    result = case.get("result") or {}
    code = ((result.get("not_run") or {}).get("code") or "") if isinstance(result, dict) else ""
    if result.get("source") == GAP_WORKER_SOURCE and code in GAP_WORKER_MANUAL_CODES:
        return f"a gap worker already reported it Not Run ({code}): a person with more access closes it"
    return None


def vault_paths(text: str) -> list[dict]:
    """``[{"path", "env"}]`` Vault KV paths named in ``text`` (env ``prod`` when
    the text says "prod Vault", else ``npe``)."""
    out, seen = [], set()
    for m in _VAULT_PATH_RE.finditer(text or ""):
        path = m.group("path").strip("/.")
        if path in seen:
            continue
        seen.add(path)
        pre = (m.group("pre") or "").strip().lower()
        out.append({"path": path, "env": "prod" if pre.startswith("prod") else "npe"})
    return out


def labels_for(case: dict, *, shared: dict[str, str] | None = None) -> list[dict]:
    """``[{"label", "why"}]`` for one gap case, in ``LABELS`` order.

    ``case`` is a ``uat_runs.run_view`` case (``surface``, ``title``,
    ``builds``, ``case`` = the stored plan content).
    """
    content = case.get("case")
    own = case_text(content, title=case.get("title"))
    cited = _cited_shared(own, shared or {})
    full = "\n".join([own] + [t for _, t in cited])
    out = []
    why = _needs_sim(case, content)
    if why:
        out.append({"label": NEEDS_SIM, "why": why})
    why = _needs_card_host(case, content, own)
    if why:
        out.append({"label": NEEDS_CARD_HOST, "why": why})
    # Only when nothing above already says why a worker cannot run it: a
    # manual_only case on an app-store repo stays needs-sim (n73).
    why = None if out else _manual_only(case)
    if why:
        out.append({"label": MANUAL_ONLY, "why": why})
    for label, rx, thing in ((NEEDS_VAULT_CAPS, _VAULT_RE, "a Vault secret"),
                             (NEEDS_SENTRY, _SENTRY_RE, "a Sentry lookup")):
        if rx.search(own):
            out.append({"label": label, "why": f"the case needs {thing}"})
            continue
        sid = next((sid for sid, t in cited if rx.search(t)), None)
        if sid:
            out.append({"label": label, "why": f"shared precondition {sid} needs {thing}"})
    vault = next((o for o in out if o["label"] == NEEDS_VAULT_CAPS), None)
    if vault is not None:
        paths = vault_paths(full)
        if paths:
            vault["vault_paths"] = paths
    sentry = next((o for o in out if o["label"] == NEEDS_SENTRY), None)
    if sentry is not None:
        # n77: the read-only command a runner uses, or who must get a token
        # into Vault first (config only, no I/O).
        from . import sentry_check

        sentry["sentry"] = sentry_check.case_hint(full, case.get("repos") or [])
    return out


def buckets(gaps: list[dict], ids: Iterable[str] | None = None) -> dict[str, list[str]]:
    """``{label: [case ids]}`` over ``gaps`` (only ``ids`` when given); a case
    with no label is under ``NO_LABEL``. Labels in ``LABELS`` order."""
    wanted = set(ids) if ids is not None else None
    out: dict[str, list[str]] = {}
    for g in gaps:
        if wanted is not None and g["id"] not in wanted:
            continue
        names = g.get("capabilities") or [NO_LABEL]
        for name in names:
            out.setdefault(name, []).append(g["id"])
    order = {name: i for i, name in enumerate((*LABELS, NO_LABEL))}
    return dict(sorted(out.items(), key=lambda kv: order.get(kv[0], 99)))


def read_only_runnable(gaps: list[dict], ids: Iterable[str]) -> list[str]:
    """The ``ids`` a read-only worker can run: none of ``NOT_READ_ONLY``."""
    by_id = {g["id"]: g for g in gaps}
    return [i for i in ids if not (set((by_id.get(i) or {}).get("capabilities") or []) & NOT_READ_ONLY)]
