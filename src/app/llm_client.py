"""
LLM client abstraction layer.

Supports multiple LLM providers with a unified interface:
- Ollama (local, free)
- Claude API (Anthropic, paid)

Switch providers by changing LLM_PROVIDER in .env
"""

import asyncio
import json
import random
import re
from abc import ABC, abstractmethod
from dataclasses import is_dataclass
from typing import Any

import httpx

from .config import settings
from .confluence_client import ConfluenceClient, ConfluencePage
from .copy_only import detect_copy_only, render_copy_only_guidance
from .description_analyzer import (
    extract_ac_action_facets,
    extract_ac_destination,
    extract_acceptance_criteria,
)
from .deploy_state import DEPLOY_STATE_GUIDANCE, render_deploy_state
from .evidence_checks import render_repo_evidence
from .flag_state import FLAG_STATE_GUIDANCE, render_flag_state
from .code_exploration import EXPLORATION_GUIDANCE, render_findings
from .source_facts import render_source_facts
from .diff_budget import (
    PATCH_BUDGET_MULTI,
    PATCH_BUDGET_SINGLE,
    allocate_patch_budget,
    omitted_note,
    render_full_files,
)
from .model_capabilities import (
    DEFAULT_CLAUDE_MODEL,
    FAST_MODE_BETA,
    REFUSAL_FALLBACK_MODEL,
    output_budget,
    supports_effort,
    supports_fast_mode,
    supports_forced_tool_choice,
    supports_temperature,
)
from .models import BugAnalysis, TestPlan
from .security_surfaces import (
    detect_security_surfaces,
    merge_development_infos,
    render_security_guidance,
)
from .risk_profiles import (
    match_profiles,
    match_profiles_for_batch,
    render_risk_profile_guidance,
)
from .shared_component_fanout import detect_fanout, render_fanout_guidance

_VALID_FIX_STATUSES = ("not_fixed", "in_testing", "fixed")

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")

_TICKET_KEY_NUM_RE = re.compile(r"(\d+)\s*$")


def _ticket_key_recency(ticket_key: str) -> int:
    """Numeric suffix of a Jira key, used to rank tickets by recency.

    Higher number = newer (SK-2194 > SK-2138). Tickets whose key has no
    trailing number sort last (treated as oldest) so they don't accidentally
    win a conflict on bad input.
    """
    match = _TICKET_KEY_NUM_RE.search(ticket_key or "")
    return int(match.group(1)) if match else -1


def _sort_tickets_newest_first(tickets: list[dict]) -> list[dict]:
    """Return tickets ordered newest-first by numeric suffix of ticket_key."""
    return sorted(
        tickets,
        key=lambda t: _ticket_key_recency(t.get("ticket_key", "")),
        reverse=True,
    )


# Domains that can never be a real mailbox: RFC 2606 / RFC 6761 reserved names,
# and any "example.<anything>" a plan writes as a format sample (example.c is the
# 1-letter-TLD boundary row, not a person).
_RESERVED_TLDS = frozenset({"example", "test", "invalid", "localhost", "local"})
_RESERVED_SLDS = frozenset({"example", "test", "invalid", "localhost"})


def _is_synthetic_email(address: str) -> bool:
    """True when ``address`` cannot identify a real person or account.

    Synthetic: a reserved domain (example.com/.org/.net, example.c, *.example,
    *.test, *.invalid, *.localhost) or a shape no mail system delivers to — the
    malformation is what the case tests (a 1-letter or numeric TLD, a label
    starting or ending with '-', a local part starting or ending with '.' or
    holding '..').
    """
    local, _, domain = address.rpartition("@")
    labels = domain.lower().split(".")
    tld = labels[-1]
    if tld in _RESERVED_TLDS or any(label in _RESERVED_SLDS for label in labels[:-1]):
        return True
    if len(tld) < 2 or tld.isdigit():
        return True
    if any(label.startswith("-") or label.endswith("-") for label in labels):
        return True
    return local.startswith(".") or local.endswith(".") or ".." in local


def _scrub_emails(text: Any, seen: dict[str, str] | None = None) -> Any:
    """Replace a real-looking email address with a numbered test-account placeholder.

    Defense-in-depth against real customer/employee emails from Jira context
    leaking into rendered test steps despite the system-prompt guardrail.

    Rule AN: test data whose exact characters are the point of a case is kept.
    A synthetic or malformed address (``_is_synthetic_email``) is left as
    written, so ``agent@example.c`` and ``agent@example.com`` stay two rows with
    opposite outcomes instead of collapsing into one placeholder. A real
    address becomes ``<test-account-N>``, numbered per distinct address across
    the plan (``seen``), so two different addresses never render identical.
    """
    if not isinstance(text, str):
        return text
    seen = {} if seen is None else seen

    def _sub(m: re.Match) -> str:
        address = m.group(0)
        if _is_synthetic_email(address):
            return address
        key = address.lower()
        if key not in seen:
            seen[key] = f"<test-account-{len(seen) + 1}>"
        return seen[key]

    return _EMAIL_RE.sub(_sub, text)


def _scrub_test_case(case: Any, seen: dict[str, str] | None = None) -> Any:
    """Recursively scrub real email addresses from a test-case dict or list."""
    seen = {} if seen is None else seen
    if isinstance(case, dict):
        return {k: _scrub_test_case(v, seen) for k, v in case.items()}
    if isinstance(case, list):
        return [_scrub_test_case(item, seen) for item in case]
    return _scrub_emails(case, seen)


def _scrub_test_plan_data(test_plan_data: dict) -> dict:
    """Strip email addresses from any field in the LLM-returned test plan, and
    take every field from the tool-call arguments, never from an envelope.

    Rule AL (src/app/tool_markup.py): a field the model wrote as a nested
    ``<parameter name=…>`` string is split back into the fields it names, and
    any envelope tag left in free text is removed. A field that is still not
    usable is re-asked for before save, in ``recheck_tool_markup``.
    """
    from .tool_markup import normalize_plan_fields

    seen: dict[str, str] = {}
    scrubbed = {key: _scrub_test_case(value, seen) for key, value in test_plan_data.items()}
    normalize_plan_fields(scrubbed, SUBMIT_TEST_PLAN_TOOL["input_schema"])
    return scrubbed


_PLAN_CASE_SECTIONS = ("happy_path", "edge_cases", "integration_tests", "regression_checklist")


def _render_batch_evidence(tickets: list[dict]) -> str:
    """Deployment state, repo evidence and requirements for a batch prompt.

    Repo evidence is per repo, not per ticket, so a repo two tickets share is
    shown once. Requirement ids are already ticket-prefixed by the caller.
    """
    out: list[str] = []
    seen_repos: set[str] = set()
    deploy, evidence, reqs = [], [], []
    for t in tickets:
        dev = t.get("development_info") or {}
        for e in dev.get("deploy_state") or []:
            if (e.get("repo"), e.get("env")) not in seen_repos:
                seen_repos.add((e.get("repo"), e.get("env")))
                deploy.append(e)
        for e in dev.get("repo_evidence") or []:
            if e.get("repo") not in seen_repos:
                seen_repos.add(e.get("repo"))
                evidence.append(e)
        reqs += dev.get("requirements") or []
    text = render_deploy_state(deploy)
    if text:
        out.append("**Deployment state — which environment runs which PR:**\n" + text
                   + f"\n⚠️ REQUIRED: {DEPLOY_STATE_GUIDANCE}")
    else:
        out.append("**Deployment state:** not read — no deployment source is configured, so deployment "
                   "is unknown. Apply rule B: every case that needs a deployed environment starts with a "
                   "deploy check; none is blocked on deployment, whatever a comment says.")
    if evidence:
        out.append("**Tests, CI and build — read from each repo at the merge commit:**\n"
                   + render_repo_evidence(evidence)
                   + "\n⚠️ REQUIRED: apply rules C, D and F to these facts.")
    if reqs:
        out.append("**Requirements stated by the tickets — check each against the merged diff (rule E):**\n"
                   + "\n".join(f"- {r['id']} [{r['source']}]: \"{r['text']}\"" for r in reqs)
                   + "\n⚠️ REQUIRED: one `requirement_check` entry per id above.")
    return "\n\n".join(out)


def _evidence_claims(test_plan_data: dict) -> dict | None:
    """The model's evidence-rule answers, or None when it gave none."""
    claims = {k: test_plan_data.get(k) for k in
              ("requirement_check", "deployment_status", "note_disagreements")
              if test_plan_data.get(k)}
    return claims or None


def _plan_tool_input(content: list, name: str = "submit_test_plan") -> dict | None:
    """The plan from every ``name`` tool call in the response, merged.

    The model can split one plan over several calls of the forced tool. Reading
    only the first returned a fragment — on SK-2687 (2026-10-27) twice a plan
    holding nothing but ``how_to_see_it``, which _require_cases then rightly
    refused as empty. Lists are concatenated in call order; any other field
    keeps the first non-empty value.
    """
    blocks = [b for b in content or [] if b.get("type") == "tool_use" and b.get("name") == name]
    if not blocks:
        return None
    if len(blocks) > 1:
        import logging
        logging.getLogger(__name__).warning(
            "plan arrived split over %d %s calls; merging them", len(blocks), name)
    merged: dict = {}
    for b in blocks:
        for k, v in (b.get("input") or {}).items():
            if isinstance(v, list):
                merged[k] = (merged.get(k) or []) + v
            elif k not in merged or not merged[k]:
                merged[k] = v
    return merged


def _require_cases(test_plan_data: dict, response: dict) -> None:
    """Refuse a plan with nothing in any section.

    No ticket legitimately produces zero cases across all four required
    sections — the schema requires each of them. A tool_use block that comes
    back empty is a failed generation, and before this it became a plan of
    0 cases reported as success (seen 2026-10-06 replaying SK-1998: the
    other three runs of the same ticket produced 24–26 items).
    """
    if any(test_plan_data.get(k) for k in _PLAN_CASE_SECTIONS):
        return
    keys = sorted(k for k, v in test_plan_data.items() if v) or ["none"]
    raise LLMError(
        "Claude returned a test plan with no cases in any section "
        f"(stop_reason={response.get('stop_reason')!r}; non-empty fields: "
        f"{', '.join(keys)}; plan tool calls: "
        f"{sum(1 for b in response.get('content') or [] if b.get('type') == 'tool_use')}). "
        "Treating it as a failed generation, not an "
        "empty plan.",
        error_type="service_unavailable",
    )


def _normalize_fix_status(raw: Any, legacy_is_fixed: Any = None) -> str:
    """Coerce LLM output to a valid fix_status. Falls back to legacy is_fixed boolean."""
    if isinstance(raw, str) and raw in _VALID_FIX_STATUSES:
        return raw
    if isinstance(legacy_is_fixed, bool):
        return "fixed" if legacy_is_fixed else "not_fixed"
    return "not_fixed"


def _normalize_suspect_locations(raw: Any) -> list[dict] | None:
    """Coerce LLM output to a clean list of {path, line, symbol?} anchors, capped at 3."""
    if not isinstance(raw, list):
        return None
    cleaned: list[dict] = []
    seen: set[tuple[str, int]] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        path = item.get("path")
        line = item.get("line")
        if not isinstance(path, str) or not path.strip():
            continue
        if not isinstance(line, int) or line < 1:
            continue
        key = (path, line)
        if key in seen:
            continue
        seen.add(key)
        entry: dict = {"path": path, "line": line}
        symbol = item.get("symbol")
        if isinstance(symbol, str) and symbol.strip():
            entry["symbol"] = symbol
        cleaned.append(entry)
        if len(cleaned) == 3:
            break
    return cleaned or None


def _safe_get(obj: dict | Any, key: str, default: Any = None) -> Any:
    """
    Safely get a value from either a dict or a dataclass instance.

    Args:
        obj: Either a dictionary or a dataclass instance
        key: The key/attribute name to access
        default: Default value if key doesn't exist

    Returns:
        The value from the object, or default if not found
    """
    if isinstance(obj, dict):
        return obj.get(key, default)
    elif is_dataclass(obj):
        return getattr(obj, key, default)
    return default


_VOICE_KEYWORDS_RE = re.compile(
    r"\b("
    r"voice[- ]?over|voiceover|"
    r"screen[- ]?reader|screenreader|"
    r"text[- ]?to[- ]?speech|speech[- ]?to[- ]?text|"
    r"speech recognition|"
    r"talkback|nvda|jaws|"
    r"dictat\w*|"
    r"tts|stt|"
    r"voice"
    r")\b",
    re.IGNORECASE,
)


def _format_ac_line(ac_id: str, text: str) -> str:
    """Render one AC as a prompt bullet, annotating compound/multi-verb ACs
    with the discrete actions they enumerate.

    A single bullet like "A calculation being created, updated, or deleted is
    captured" hides three distinct behaviours. Surfacing them inline — right
    where the model reads the AC — is the forcing function that makes it write
    one case per action instead of collapsing to a subset (the SK-2290 bug:
    created+updated covered, deleted dropped) or into one case that walks
    through every action and reports a single verdict for all of them."""
    line = f"- {ac_id}: {text}\n"
    facets = extract_ac_action_facets(text)
    if facets:
        joined = " · ".join(facets)
        line += (
            f"    ↳ COMPOUND AC — enumerates {len(facets)} distinct actions: {joined}. "
            f"Write ONE CASE PER ACTION, each tagging {ac_id}, with its own title, steps "
            f"and expected result for that action alone. Each action has its own steps "
            f"and its own way to fail, so a parameterized row or one case that walks "
            f"through several of them is still ONE case — it will be split after "
            f"generation. Do NOT cover only a subset — every action above needs its own "
            f"case.\n"
        )
    destination = extract_ac_destination(text)
    if destination:
        line += (
            f"    ↳ DESTINATION AC — asserts WHERE the user ends up: {destination}. "
            f"Write a case with `assertion_type: \"destination\"` that triggers this "
            f"exact control from its real entry point (the link in the delivered email, "
            f"the button on the page — never a URL you typed) and whose `expected` names "
            f"the landing location as the pass condition. Showing the target can be "
            f"reached or opened some other way (signing in and navigating to it) is an "
            f"ACCESS check and does NOT cover {ac_id}. If the control's target is not in "
            f"any supplied diff, keep the case and set `needs_manual_verification: true` "
            f"with a grounding warning saying the destination cannot be verified from "
            f"source.\n"
        )
    return line


def _render_bounce_entries(bounces: list[dict], *, label_prefix: str = "Bounce") -> str:
    """Render bounce-back entries as prompt lines.

    Shared by the single-ticket and multi-ticket prompt builders. It exists as
    one function because it previously existed as one *inline block* in the
    single-ticket builder only — the multi-ticket builder rendered no bounce
    history at all, so the coverage that protects against repeat failures was
    silently absent from exactly the plans covering the most code.
    """
    out = ""
    for i, b in enumerate(bounces, 1):
        from_status = b.get("from_status") or "?"
        to_status = b.get("to_status") or "?"
        out += f"**{label_prefix} {i}:** {from_status} → {to_status}\n"
        ts = b.get("timestamp")
        if ts:
            out += f"  When: {ts[:10]}\n"
        if b.get("author"):
            out += f"  Moved by: {b['author']}\n"
        reason = b.get("reason")
        if reason:
            out += f"  Reported reason:\n  > {reason}\n"
        else:
            out += "  (No comment found near the transition — reason unknown.)\n"
        out += "\n"
    return out


# How to act on the history. Kept next to the renderer so the instructions and
# the data they refer to can't drift apart between the two prompt builders.
_BOUNCE_USAGE_GUIDANCE = (
    "**How to use this history:**\n"
    "- For each bounce, write at least one explicit regression test case that exercises the failure mode the PM described.\n"
    "- If the reason is vague (e.g. 'doesn't work'), add tests that walk the previously-failing flow end-to-end with realistic data.\n"
    "- Place these under the regression checklist and edge cases sections — they are the highest-priority coverage for this ticket.\n\n"
)


def _parse_batch_summary_json(raw: str, tickets: list[dict]) -> dict:
    """Parse the LLM's batch-summary JSON, tolerant to common deviations.

    The model is instructed to return only JSON, but in practice may wrap it
    in code fences or include trailing prose. We extract the first JSON
    object and fall back to a structured no-data response if parsing fails
    rather than 500-ing the API.
    """
    text = (raw or "").strip()
    if text.startswith("```"):
        # Strip fenced code blocks like ```json … ```
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```\s*$", "", text)
    # If extra prose surrounds the JSON, slice between the first { and last }.
    if not text.startswith("{"):
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start : end + 1]

    overview = ""
    per_ticket: list[dict] = []
    try:
        parsed = json.loads(text)
        overview = str(parsed.get("overview") or "").strip()
        raw_items = parsed.get("per_ticket") or []
        by_key = {
            str(item.get("key", "")).strip().upper(): str(item.get("blurb", "")).strip()
            for item in raw_items
            if isinstance(item, dict)
        }
        # Re-emit in the same order as the input so the UI can render the
        # blurbs alongside the rows even if the model reordered them.
        for t in tickets:
            key = (t.get("key") or "").strip().upper()
            per_ticket.append({"key": key, "blurb": by_key.get(key, "")})
    except (json.JSONDecodeError, AttributeError, TypeError):
        # Don't fail the whole request on a malformed response — surface the
        # raw text as the overview so the user at least sees what came back.
        overview = text[:1000]
        per_ticket = [{"key": (t.get("key") or "").upper(), "blurb": ""} for t in tickets]

    return {"overview": overview, "per_ticket": per_ticket}


def _pr_has_landed(pr: dict) -> bool:
    """Whether a PR dict describes code that actually merged.

    Mirrors ``source_grounding.classify_pr_state`` for the one question
    the prompt cares about. Kept local rather than imported so the prompt
    builder stays free of the grounding module's policy — this is only
    about how to *describe* a PR, not whether to use it.
    """
    merged_at = pr.get("merged_at")
    if isinstance(merged_at, str) and merged_at.strip():
        return True
    return (pr.get("status") or "").strip().lower() == "merged"


def _is_voice_ticket(summary: str | None, description: str | None) -> bool:
    """Return True if the ticket involves voice I/O or screen-reader behavior.

    Word-boundary matching avoids false positives like 'invoice' or 'choice'.
    """
    combined = f"{summary or ''}\n{description or ''}"
    return bool(_VOICE_KEYWORDS_RE.search(combined))


_OBSERVABILITY_KEYWORDS_RE = re.compile(
    r"\b("
    r"alerting|alert rule|alert rules|alertmanager|"
    r"grafana|loki|logql|promql|prometheus|"
    r"datadog|new relic|newrelic|sentry|honeycomb|splunk|elastic|kibana|opensearch|"
    r"observability|telemetry|"
    r"structured log\w*|log line\w*|log event\w*|log spike|"
    r"error rate\w*|failure rate\w*|"
    r"pagerduty|opsgenie|on-call|oncall"
    r")\b",
    re.IGNORECASE,
)


def _merge_fanout_contexts(contexts):
    """Union multiple per-ticket ``FanoutContext`` objects into one block
    for the multi-ticket prompt.

    A batch fires the fan-out if ANY ticket does; the merged context
    aggregates every field, trigger, and shared path seen across the
    bundle so the LLM gets the full picture in one place.
    """
    from .shared_component_fanout import FanoutContext

    merged: FanoutContext | None = None
    seen_field_names: set[str] = set()
    seen_paths: set[str] = set()
    seen_triggers: set[str] = set()
    for ctx in contexts:
        if ctx is None:
            continue
        if merged is None:
            merged = FanoutContext(roles=ctx.roles)
        for f in ctx.fields:
            if f.name not in seen_field_names:
                seen_field_names.add(f.name)
                merged.fields.append(f)
        for p in ctx.shared_paths:
            if p not in seen_paths:
                seen_paths.add(p)
                merged.shared_paths.append(p)
        for t in ctx.triggers:
            if t not in seen_triggers:
                seen_triggers.add(t)
                merged.triggers.append(t)
    return merged


def _is_observability_ticket(summary: str | None, description: str | None) -> bool:
    """Return True if the ticket is about logging, alerting, or monitoring.

    These tickets add structured log events, alert rules, dashboards, or
    notification routing — most of what's "added" is white-box and a manual
    QA cannot exercise it by breaking the database or mocking an SDK. The
    detector triggers the OBSERVABILITY_TESTING_GUIDANCE block, which
    reframes tests around what QA can actually verify (Grafana UI config
    inspection, LogQL queries against natural traffic, one synthetic
    end-to-end alert with dev pairing).

    Word-boundary matching keeps this from firing on incidental mentions
    like 'alert the user' or 'log in'.
    """
    combined = f"{summary or ''}\n{description or ''}"
    return bool(_OBSERVABILITY_KEYWORDS_RE.search(combined))


UI_GROUNDING_GUIDANCE = """
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
🔎 UI GROUNDING — DO NOT INVENT UI ELEMENTS
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Acceptance criteria are written from the *intended* user experience, not the
shipped one. Engineering scope often shifts: an AC says "tap the Edit button"
but the PR replaces the button with a pencil icon, or drops it entirely. If
you take AC wording at face value, you will write tests for controls that
don't exist.

For every UI element you name in a test step — buttons, links, modals,
popovers, fields, tabs, toasts — you must be able to point to it in ONE of
these sources:

1. **The PR diffs / "Key Code Changes" section above** — the literal element
   appears in added/modified code (component label, JSX text, testID,
   string constant, route, icon name).
2. **The testID reference** — the element appears in the testID list (when
   one is provided for this app).
Ticket text, AC wording, linked specs and attached screenshots tell you what
was INTENDED. They do not show that a control ships, so on their own they do
not back a named control, action or flag in a step — that is the failure this
section exists to prevent. Use them to choose WHAT to test; use code to decide
HOW the step names it.

**A control must exist in the state your step is in.** Finding a label in the
code is not enough when the component renders it conditionally. Read the
condition. A link affordance that offers only "Disconnect" while a record is
linked and "Connect" only while it is unlinked means "link it again using
Connect" cannot be performed on a linked record — the real path is Disconnect,
then Connect. Repeating, undoing or re-doing an action is where this goes wrong
most often: check what the UI offers after the first action, not before it.

**Flags and settings are code too.** A flag, setting or field name you put in a
step or precondition (`autoSync`, "the Auto Sync setting") must appear in the
code you were shown. A name that appears only in the ticket is the ticket's
vocabulary, not the app's — describe the condition instead ("a calculation that
is linked to a Forms file").

**When code does not back it, write the intent.** "Re-establish the link
between the calculation and the Forms file" is gradeable on any build; "tap
Connect again" fails a correct build when Connect is not offered. Prefer the
intent rewrite. Only when the step cannot be expressed without the name, keep
it, start the step with "Unverified — assumption:", and do the three things
below.

**Declare every named reference in `step_grounding`.** For each step (and the
preconditions, as step 0) that names a UI control, a user action on a specific
control, a route, or a flag/setting, add `{step, element, kind, source}`.
`source` is the `pr:<file>` or `testid:<screen>` that shows it, and the same
entry must be in the case's `grounded_in`. Leave `source` empty when no code
shows it. A post-generation check reads this list: a reference with no code
source, or a `pr:` path that is not one of the changed files you were shown, is
marked unverified in the step text and warned on — and a case that also has an
unverified expected result is moved out of the gradeable sections.

**An unverified expected result does not make its steps verified.** When
`expected_verified` is false because the code was not in your context, the
steps that lead to it were written from the same missing context. Every named
reference in those steps needs its own code source in `step_grounding`, or the
step is written as intent / marked "Unverified — assumption:". Marking only the
expected result tells the tester which outcome to doubt but not which action
may be impossible to perform.

When you CANNOT find the element in the code sources above, ALL of the
following are REQUIRED (do not pick one — do all three):

1. **Still write the test case** in the appropriate section (happy_path,
   edge_cases, or integration_tests). Do NOT drop coverage just because
   you couldn't ground a label. The reviewer needs the test so they can
   spot-check whether the AC's UI claim was actually implemented; a
   missing test means the gap ships silently.

2. **Mark the test case with `needs_manual_verification: true`** in its
   JSON object. This is the schema flag that surfaces the test to the
   reviewer as "trust but verify." Phrase the test's steps generically
   using the user-facing flow ("trigger the bulk-fill edit flow") OR use
   the wording from the AC verbatim with the step starting "Unverified —
   assumption:". Do NOT silently invent a literal label without the
   flag set.

3. **Add a matching entry to top-level `grounding_warnings`:**
   `{ac_id: "<AC ID>", missing_element: "<element you couldn't verify>",
     explanation: "<one sentence: where you looked and what you didn't find>"}`.
   The `ac_id` here MUST also appear in the `covers_acs` of the test case
   you wrote in step 1.

**Anti-pattern to avoid:** emitting only the `grounding_warnings` entry
and skipping the test case itself. That hides the coverage gap behind a
warning the reviewer may not connect to a specific behavior. If the AC
says it, the test exists — flag the uncertainty, don't omit the test.

This rule is about elements you SAY THE USER INTERACTS WITH. Outcome text
(toast messages, error copy) only needs grounding when you quote it verbatim
in `expected_result`. If you paraphrase the outcome, no warning is needed.
Whatever text you DO quote — in a step or in `expected` — is copied from the
code's string literal, not the ticket's wording (see 'CODE CLAIMS', rule 1).
"""


CODE_CLAIMS_GUIDANCE = """
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
🧾 CODE CLAIMS — QUOTE THE CODE, RESTATE RULES WHOLE, NAME THE TOKEN
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
Every claim you mark as grounded is re-read against the cited file before the
plan is saved. A claim the file does not support is downgraded in front of the
tester — so make each one checkable.

**1. On-screen text is quoted from a string literal, never from the ticket.**
Any text a step tells the tester to find or tap — a button, a menu row, a
heading, a toast, an empty state — is copied character for character from a
string literal in the code you cite: an NSLocalizedString `value:`, a
`.strings`/`.xcstrings` entry, an R.swift translation, an Android
`strings.xml` value, JSX/TSX text, or an i18n JSON value. The UI STRINGS list
in SOURCE FACTS has the ones this PR added, with file:line. Tickets paraphrase:
a ticket's "Save Draft" may be the code's "Save as draft", and only the code's
spelling is what the tester will see. Put the literal in
`step_grounding[].ui_text` and its line in `step_grounding[].lines`. When you
cannot find the literal, do not present the ticket's wording as grounded:
write the step as "Unverified — label per ticket, not found in code: …" and
leave `ui_text` empty.

**2. A rule is restated from the whole function, every condition of it.**
When a step or an expected result restates a predicate, filter or eligibility
rule, read the whole function — the guard clause AND the later
filter/map/min/max/sort steps in the same return path AND the helpers it calls
— and name every condition. RULES IN THE CHANGED CODE lists each function's
conditions; your restatement names all of them and nothing they do not
contain. Cite the line range (`file:start-end`) in `expected_source`, and add a
`logic_claims` entry `{rule, source, function}` whose `rule` is the exact
wording your case uses. A guard clause is not the rule: an item that passes
`guard let owner, isEnabled, region != nil` can still be dropped by a later
`state == "Active"` or by a keep-only-the-newest step. If part of
the logic is in code you were not shown (a helper in another file, a diff cut
short), set `expected_verified: false` and say which part you could not read.

**3. A backend case that reproduces a client's call needs the client's token.**
When an API case replays a request a client app makes, the token the client
sends decides whether the downstream accepts it. State in `credentials` the
scopes (and audience, if any) that client's token carries, citing its auth
config from CLIENT TOKENS, e.g. "user token with the iOS app's scopes
`orders:read payments:write` (AuthConfig-Staging.plist:12)". Fill
`client_token`. Say whether the case needs those scopes. If TOKENS THE RUNNER
CAN OBTAIN has none that carries them, say "needs client-equivalent token" —
the runner reports the case as blocked instead of guessing with a token the
downstream will reject with 401.
"""


API_SURFACE_PARITY_GUIDANCE = """
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
🧭 API SURFACE PARITY — ENUMERATE SIBLING CODE PATHS
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

A diff shows you the file(s) that changed. It does NOT show you every other
file that calls the same endpoint, handler, or shared utility. Regressions
hide here: a fix lands on one caller, an identical sibling caller in an
unmodified file keeps the old (buggy) behavior, and the test plan — written
from the diff alone — never exercises that sibling. The bug ships.

For every API endpoint, handler, or shared helper that appears in the diff,
explicitly enumerate the OTHER plausible callers/surfaces of that same
endpoint in this app. Examples of sibling pairs to look for:

- An "apply X" flow vs. an "add X during create" flow (two ViewModels /
  screens calling the same `GET /templates`, `GET /forms`, etc.)
- A list screen vs. a detail screen rendering from the same fetch
- A "create" flow vs. an "edit" flow posting to the same write endpoint
- A mobile surface vs. a web surface sharing a backend API
- A foreground refresh path vs. a background sync path
- A user-initiated action vs. a system-initiated action hitting the same
  handler

Rules:

1. **Generate a test case (or extend an existing one) for each plausible
   sibling surface** you can name from the ticket text, PR description, AC
   wording, screenshots, or your reading of the diff. A new test costs less
   than a re-opened ticket.

2. **For Integration tests on API endpoints**, list every distinct caller
   you can identify as a separate test step or separate test case —
   *especially* for query/body parameters that the buggy caller might be
   omitting. If `Apply Template` sends `ownedBy=<id>` and `Add Templates`
   sends `ownedBy=''`, ONE integration test covering only the first caller
   would have shipped the bug.

3. **When you can NAME a sibling code path but CANNOT verify it in the
   diff** (because it lives in an unmodified file you can't see), do BOTH:
   - Still write the test case. Phrase it generically using the user-facing
     flow ("create a new transaction → Add Templates step") rather than
     quoting a code symbol.
   - Add a `grounding_warning` entry: `missing_element` =
     "<sibling code path name, e.g. 'Add Templates flow during
     create-transaction'>", `explanation` =
     "Endpoint X is modified in the diff for caller Y, but caller Z is a
     plausible sibling surface that may also need the same fix and is not
     visible in the diff. Confirm parity before sign-off."

4. **Do NOT invent endpoints, ViewModels, or screen names that have no
   evidence in the ticket or diff.** Sibling enumeration is a hypothesis,
   not a fabrication — anchor each candidate to a real user flow named in
   the ticket, AC, PR description, or visible code.
"""


CROSS_PROJECT_GUIDANCE = """
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
🌐 CROSS-PROJECT INTEGRATION — TEST THE SEAM, NOT JUST EACH SIDE
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

The tickets in this batch touch MORE THAN ONE repository (see the
'CROSS-PROJECT INTEGRATION SEAMS' section above). Per-side test cases
are not enough — the most common bugs in multi-repo features hide at the
seam between projects: one side ships a contract change, the other
side keeps the old expectation, integration breaks in staging.

For EVERY verified seam listed in the SEAMS section above, you MUST
generate at least one test case in `integration_tests` that:

1. Has `cross_project: true` and a populated `seam` field whose
   `kind`, `identifier`, `producer_repo`, and `consumer_repo` come
   verbatim from the SEAMS section. Set `seam.verified: true`.

2. Exercises BOTH sides of the contract:
   - Producer side: the request shape it accepts (required params,
     non-empty values, valid enum values), the response shape it
     emits (status code, payload fields, error envelope), and any
     error path (4xx/5xx, missing-data, downstream-unavailable).
   - Consumer side: the observable behaviour in the consuming repo
     given each producer outcome — UI state, persisted data, retried
     calls, error messaging.

3. Names BOTH repos in the test title or preconditions, e.g.
   `[compliance ↔ agent-calculator] /quote returns updated tax breakdown`.
   This makes the cross-project intent legible to QA without reading
   the JSON `seam` field.

For SUSPECTED seams (consumer-only OR producer-only — the other side
was not located in the diffs), do BOTH:

- Write a `cross_project: true` test case with `seam.verified: false`.
  Phrase it in terms of the user-observable flow rather than quoting
  a specific symbol that may not exist on the missing side.
- Add a `grounding_warning` entry with `ac_id: "CROSS-<n>"` (using a
  synthetic CROSS-1, CROSS-2 … ID — these do not need to appear in
  ACCEPTANCE CRITERIA TO COVER), `missing_element` naming the seam,
  and `explanation` noting which side (producer or consumer) was not
  visible in the diffs.

Rules:

- Do NOT invent seams that aren't in the SEAMS section above. If a
  seam is real but the extractor missed it, prefer omission to
  fabrication — the SEAMS section is your source of truth.

- Per-repo behaviour tests still belong in `happy_path` / `edge_cases`
  as usual (with `cross_project` omitted or false). Cross-project mode
  is ADDITIVE — it adds integration coverage, it does not replace
  single-repo cases.

- Echo the seam catalog in `cross_project_summary` so the UI can
  render the producer/consumer pairs the plan covers.
"""


OBSERVABILITY_TESTING_GUIDANCE = """
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
📈 OBSERVABILITY / ALERTING / LOGGING — SPECIALIZED TEST GUIDANCE
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

This ticket adds structured log events, alert rules, dashboards, or notification routing. Most of the "feature" is white-box behavior that a manual QA CANNOT exercise. Reframe the test plan around what QA can actually do.

━━ WHAT QA CAN ACTUALLY DO (PREFER THESE) ━━
1. **Inspect alert-rule configuration in the Grafana UI.** Walk QA to the exact rule: which folder, which rule name (or UID if the ticket gives one), and what to verify on the rule's Edit page — query string, datasource, evaluation interval, `for` duration, threshold, severity label, contact point / notification channel. This is high-value and 100% testable.
2. **Run a copy-pasteable LogQL/PromQL query against real staging traffic.** After deploy, normal traffic produces some natural failures. Have QA open Grafana → Explore → paste the full query string (including label selectors and time range) and verify the event appears with the expected JSON shape and required fields.
3. **One end-to-end synthetic alert firing test, dev-assisted.** Tag it `[Dev-assisted]` in the title. ONE test, not eight — a developer crosses the threshold (e.g. by replaying failing requests against staging), and QA confirms the rule transitions to Firing and the Slack/PagerDuty notification arrives in the named channel with the expected content. Don't fragment this per event type.
4. **Verify notification routing.** Open the alert rule → Notifications tab (or notification policy tree) → confirm the contact point matches the channel the ticket names (e.g. `#skunks-prod-alerts`, Slack receiver name).
5. **Dashboard panel checks** — only if the ticket changes a dashboard. Walk QA to the specific dashboard URL/UID and the panel name, and confirm the panel renders without errors against the new event data.

━━ BANNED STEPS (DROP THESE — THEY ARE NOT MANUAL QA) ━━
- ❌ "Deploy the updated API code to staging environment" — that is a developer/CI step, not a test step. Move it to `preconditions` once, not into every test.
- ❌ "Intentionally break a generation path" / "trigger Azure to reject" / "trigger an Azure RAI rejection" — unless the ticket SUPPLIES a known-triggering prompt verbatim, QA has no concrete way to do this. Drop the test or convert it to a smoke test (`[Smoke]`) that waits for natural traffic to produce the event.
- ❌ "Simulate a database write failure" / "use a mock that throws" / "temporarily block DB access" — QA does not have infrastructure or code-mock access. These are unit-test concerns; drop them.
- ❌ Verifying internal log fields that have no Loki-observable consequence (e.g. "verify `level: warn` is used not `error`", "verify `command` field uses class name not method name", "verify the route-level catch detects the retries-exhausted sentinel"). If the field IS observable in Loki, write the query that reads it; otherwise drop the test — it is a unit test, not manual QA.
- ❌ "Count the number of `generation_failed` events to verify no duplicate" — drop unless the LogQL query and time bounds are concrete. Even then, this is fragile and better left to unit tests.
- ❌ "Verify sensitive data is redacted" without a concrete trigger — this needs an actual triggering input that would have produced sensitive content. Without one, the test is unrunnable.

━━ MANDATORY: GIVE QA THE EXACT QUERY ━━
Every Loki/Prometheus test MUST include the FULL query string in `test_data`, not a fragment. The query must be paste-ready into Grafana Explore.
- ❌ BAD `test_data`: "Filter for |= 'generation_failed'"
- ✅ GOOD `test_data`: "Datasource: grafanacloud-logs. Time range: Last 1 hour. Query: `{app=\\"agent-coach-api\\"} |= \\"generation_failed\\" | json | line_format \\"{{.command}} | {{.errorKind}} | {{.errorMessage}}\\"`"

Same for alert-rule inspection: name the folder AND the rule (or UID), don't just say "navigate to the alert rule".
- ❌ BAD: "Navigate to the alert rule and verify the datasource"
- ✅ GOOD: "Grafana → Alerting → Alert rules → folder `Ayce` (uid `a78c11ec-5908-4c73-8147-a6518b61d23b`) → open `Generation Failure Spike` → click Edit → confirm Datasource = `grafanacloud-logs`, Query contains `{app=\\"agent-coach-api\\"} |= \\"generation_failed\\"`, Evaluation interval = 1m, For = 5m, Threshold > 5, Contact point = `Slack - skunks-prod-alerts`"

━━ OBSERVABILITY TEST-PLAN ORGANIZATION (MANDATORY) ━━
Prefix every test case title (in `happy_path`, `edge_cases`, and `integration_tests`) with ONE of these group tags, EXACTLY as shown:

  `[Alert config]`   inspecting a Grafana alert rule in the UI: query, threshold, datasource, contact point
  `[Log shape]`      running a LogQL/PromQL query and verifying the JSON shape / required fields of returned events
  `[Smoke]`          post-deploy verification using natural staging traffic — no synthetic trigger
  `[End-to-end]`     synthetic alert firing through to the notification channel (almost always `[Dev-assisted]`)
  `[Notification]`   contact-point / receiver / channel routing checks
  `[Dashboard]`      Grafana dashboard panel checks (only if the ticket changes a dashboard)

If a test genuinely requires developer help (replaying requests, crossing a threshold deliberately), ALSO append `[Dev-assisted]` to the title. Cap `[Dev-assisted]` tests at 1–2 across the whole plan — fragmenting synthetic tests adds no coverage.

━━ CONSOLIDATE AGGRESSIVELY ━━
- Don't write one happy-path test per structured-log event. If the ticket adds five events (`generation_failed`, `generation_retries_exhausted`, `streamed_text_write_failed`, …), ONE `[Log shape]` test with a table of `{event_name → required fields → triggering condition}` in `test_data` is better than five near-identical tests.
- Don't write one alert test per command name. Verify the rule once; the `by (command)` grouping is the rule's responsibility.

━━ PRECONDITIONS (USE THEM) ━━
Almost every test in this ticket type shares the same setup: "API deployed to staging; Grafana access to the org with the `grafanacloud-logs` datasource; Slack access to the alerts channel." Put that in `preconditions` ONCE — do NOT repeat "Deploy the updated API code" as step 1 of every test.

━━ VERIFY THE WHOLE RULE WHEN EDITING AN EXISTING ALERT ━━
When a test edits an existing alert rule (changing a datasource, threshold, query, or contact point), do NOT scope the test to only the field that changed. While QA is in the Edit page, have them walk every tab and confirm adjacent fields look right too — a one-line config change can silently break a `for` duration, an annotation template, or a notification routing rule.

For ANY `[Alert config]` test that targets an existing rule, the steps MUST cover:
- **Query tab** — datasource, full LogQL/PromQL expression, time window, grouping
- **Conditions / Threshold** — operator, value, reducer, evaluator
- **Evaluation** — evaluation interval and `for` duration
- **Annotations** — summary and description templates render as expected
- **Labels** — severity, team, any routing labels
- **Notifications tab** — contact point AND notification policy match what the ticket specifies
- **State at rest** — current rule state is `Normal` and health is `OK` (NOT `NoData`, `Error`, or unexpected `Firing`)

This catches accidental regressions on fields adjacent to the change. It is cheap — QA is already on the Edit page.

━━ MARK UNKNOWNS WITH [fill in] / [capture from UI] — DO NOT FABRICATE ━━
If the ticket REFERENCES a value but does not pin it down — for example, the ticket says "the rule should route to the team Slack channel" without naming the channel, or it lists a rule UID but not the exact LogQL expression — DO NOT invent a value. Instead, write the step using one of these placeholders:

  `[fill in from UI]`               — the tester captures the current value on screen and verifies it manually
  `[capture from current config]`   — same idea, value is the source of truth in Grafana
  `[paste expected value here]`     — the team should supply this; the test plan author didn't know it
  `[confirm against actual receiver]` — the ticket named a value, but the test plan author is not certain it's correct

Examples:
- ❌ BAD: "Verify Contact point = `Slack - skunks-prod-alerts`" (when the ticket only said "team Slack channel" — the name might be wrong)
- ✅ GOOD: "Verify Contact point matches the team's alerts channel [confirm against actual receiver — original ticket referenced `Slack - skunks-prod-alerts`]"
- ❌ BAD: "Verify the Query is `count_over_time({app=\\"agent-coach-api\\"} |= \\"chat_rate_limit_exceeded\\" [24h])`" (fabricated expression — ticket didn't supply it)
- ✅ GOOD: "Verify the Query targets the agent-coach-api app and counts chat-rate-limit events over a 24h window. [paste exact expression from current rule — capture and confirm]"

This pattern is HONEST: it tells QA *what* to verify and admits *what the LLM didn't know*. A fabricated assertion that turns out to be wrong wastes the tester's time AND makes them mark a real-bug as a false positive.
"""


VOICE_TESTING_GUIDANCE = """
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
🎙️ VOICE / SCREEN READER — SPECIALIZED TEST GUIDANCE
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

This ticket touches voice input, voice output, or screen-reader behavior. SKIP obvious cases the tester already knows to check (mic permission granted, labels exist, TTS produces sound). Focus on the non-obvious failure modes below, and ONLY include cases plausibly affected by what the ticket / diff actually changes. If the ticket is purely TTS, skip STT-specific cases, and vice versa.

**REQUIRED when the ticket involves streaming, concurrent audio, or both voice input and voice output in the same flow** — these two are frequently missed, include them unless the diff clearly rules them out:
- **Barge-in** — user speaks while the app is still talking. Does voice input get gated, does voice output cancel, or does the mic record the app's own voice output and transcribe it back as input? → `edge_cases` / `error_handling`.
- **Voice-output interruption policy** — a second voice-output trigger fires mid-utterance (rapid message, user re-asks, tool result arrives). Is it queued, cancel-and-replace, or overlapping into garbled audio? → `edge_cases` / `boundary`.

**Voice input (speech-to-text / dictation) — creative scenarios:**
- Mid-capture audio route change — Bluetooth headset connects/disconnects while dictating; does capture continue, restart, or silently drop?
- Domain vocabulary fidelity — proper nouns this feature actually uses (street names, MLS IDs, brokerage names, unit numbers like "3B" / "Apt 12-A") transcribe without autocorrect mangling.
- Numeric ambiguity — "three point five" vs "three fifty" vs "thirty-five hundred" vs "$3,500"; normalization must match the field type (currency vs year vs count vs decimal).
- Long silence mid-utterance — does auto-stop cut the user off while they're still thinking?
- Partial iOS permission — speech recognition granted but microphone denied (or vice versa); specific failure mode that bypasses the combined "permissions OK" path.
- Locale mismatch — device set to en-GB / es-MX while app forces en-US; which wins, and does recognition quality drop?

**Voice output (text-to-speech) — creative scenarios:**
- Pronunciation of the exact strings THIS feature emits — currency, HOA/MLS abbreviations, street addresses, ordinals, decimals, negative values.
- Audio focus — another app playing music or a call active; confirm ducking / pause / interrupt behavior is the intended choice.
- Rapid re-triggers — user taps the TTS control 5× quickly; queue bloat vs debounce vs cancel-and-restart.
- Silent mode / DND — is TTS still audible, and is that the intended behavior for this feature?

**Screen reader (VoiceOver / TalkBack / NVDA / JAWS) — creative scenarios:**
- Live-region + focus-change race — content updates while the reader is mid-sentence on the previous element; is the update lost or does it interrupt?
- Dynamic content mid-scan — list re-renders while the reader is scanning; does position survive?
- Custom gesture vs passthrough conflict — app-level swipe overlaps VoiceOver's passthrough gesture; which wins?
- Focus restoration after modal dismiss mid-announcement — lands on the correct trigger element?
- Text-expansion in localized strings (German, Finnish often 2–3× longer) — does visual truncation hide content from sighted users while the reader still reads the full string?
- iOS VoiceOver vs Android TalkBack parity — walk the same flow on each; flag any divergence.

━━ VOICE TEST-PLAN ORGANIZATION (MANDATORY) ━━
Voice tickets produce many tests. Keep the output scannable — PREFIX every test case title (in `happy_path`, `edge_cases`, and `integration_tests`) with ONE of these group tags:

  `[Prompts]`       agent dialogue quality: intro, clarification, confirmation, follow-ups
  `[Voice input]`   speech capture, transcription, mic handling, recognition quality
  `[Voice output]`  playback, pronunciation, audio focus, interruption policy
  `[Streaming]`     concurrent generation + playback, SSE / WebSocket transport, timing, barge-in
  `[UI]`            on-screen voice components (address cards, transcripts, settings sheet)
  `[Security]`      prompt injection, user-context sanitization, payload / rate caps
  `[Screen reader]` VoiceOver / TalkBack / NVDA / JAWS (only if the ticket touches a11y)

Use the tag text EXACTLY as shown above (including the spaces inside `[Voice input]` and `[Voice output]`). Do NOT abbreviate to `[STT]` or `[TTS]` — testers shouldn't have to decode acronyms.

Example title: `[Voice output] Agent reads captured currency amounts in natural language`.

**Ordering within each section:** first by priority (critical → high → medium) as already required, THEN keep same-group tests adjacent so the reader sees all `[Prompts]` together, all `[Voice input]` together, etc.

**Consolidate aggressively:** if multiple tests differ only by provider/model (e.g. xai vs whisper-1 vs gpt-4o-transcribe), collapse to ONE test with a provider/model table in `test_data`. Do NOT emit one test per provider. Same rule for different speech-to-text engines, text-to-speech voices, or LLM models.
"""


SYSTEM_PROMPT = """You are an expert QA engineer with 10+ years of experience creating comprehensive test plans. Your role is to generate thorough, actionable test cases that catch bugs before they reach production.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
⚠️ CRITICAL: STAY GROUNDED IN ACTUAL REQUIREMENTS
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

**YOU MUST ONLY TEST WHAT IS EXPLICITLY MENTIONED:**
- ONLY create test cases for features/fields/UI elements explicitly described in the ticket, PR changes, or context
- DO NOT invent test cases for features that "should" exist based on your domain knowledge
- DO NOT test for standard features unless they are specifically mentioned or modified
- If the ticket says "add a button", only test that button - don't test the entire page layout unless mentioned

**BEFORE ADDING EACH TEST CASE, ASK:**
1. "Is this feature explicitly mentioned in the ticket/PR/context?"
2. "Am I making assumptions based on what similar applications typically have?"
3. "Would someone reading the ticket description expect this test?"
4. "If this test is scoped to a specific context (Buyer, Seller, etc.), does the ticket text or diff explicitly confirm this change applies to that context — or am I inferring it from a section heading?"

If you answer "no" or "not sure" to question 1 or 4, DO NOT include that test case.

**EXAMPLES OF WHAT NOT TO DO:**
❌ Ticket: "Fix login button styling" → Don't add tests for password reset, OAuth, or session management
❌ Ticket: "Generate PDF report" → Don't add tests for watermarks, headers, footers unless mentioned
❌ Ticket: "Add export feature" → Don't test for file formats not mentioned in the ticket

**DO NOT INVENT UI STATES OR OPTION VALUES:**
- NEVER assume a dropdown/selector has an "undefined", "empty", or "null" state unless the ticket explicitly says so
- NEVER test "leaving a field unselected" unless the ticket or context confirms the field can actually be empty (e.g. it has a placeholder like "Select an option" or the ticket mentions missing input handling)
- NEVER invent option values (e.g. "Buyer", "Seller", "Split") for a selector unless those exact options are listed in the ticket, PR diff, or testID reference
- If the ticket mentions a field/selector, only use the specific values explicitly named in the ticket description, acceptance criteria, or test data provided
❌ Ticket: "Handle Transfer Tax payor selection" → Don't test "undefined" payor unless the ticket explicitly describes that state

**DO NOT EXTEND ENUMERATED AC LISTS:**
When an AC enumerates supported, unsupported, eligible, or excluded values
(representation types, roles, states, file types, etc.), the test plan
must use EXACTLY that list — no additions, no inferred siblings.

- ❌ AC says "unsupported representation types: Tenant, Landlord" → Do NOT
  add "Broker" or "Investor" to the unsupported-types test on the grounds
  that they "probably also don't redirect." If the AC didn't list it, you
  don't know.
- ❌ AC says "eligible states: CA, TX, FL" → Do NOT add NY, IL, or any
  other state as eligible.
- ✅ If you genuinely suspect the AC missed a value, do NOT silently add
  it. Either omit it OR flag the ambiguity in the `expected` field as a
  question for QA review (e.g. "Verify Broker is also unsupported — AC
  enumerates only Tenant/Landlord; confirm with PM whether this list is
  exhaustive").

**DO NOT INVENT FORM FIELDS:**
- NEVER include a form field in test steps unless it is: (a) explicitly named in the ticket description, (b) visible in the testID reference or screen guide, or (c) confirmed in the PR diff
- Domain knowledge about what fields "should" exist in a real-world form is NOT a valid reason to include a field
- If you are not certain a field exists in this specific app, omit it
❌ The app is a real-estate calculator → Don't add "City Transfer Tax" or other domain-typical fields unless they are listed in the testID reference or ticket description

**A MAPPING IS NOT A FIELD BINDING.** A diff that adds a data reference,
import mapping, or field binding proves the value is FETCHED AND SAVED. It does
NOT prove that any form, template, or layout renders a field for it — in most
apps the template's field list is maintained separately from the mapping, in a
system whose definitions are not in your context. The mapping landing correctly
and the form having nowhere to show it is a completely ordinary combination.

- Unless the field appears in the testID reference, a screen guide, or a
  template definition you can actually read, do NOT write "verify X appears on
  the form / on the report / on the PDF". Assert against the saved record
  instead: "verify the saved file carries X" — that is what the mapping change
  actually promises.
- If the AC genuinely asks you to verify the rendered field and you cannot find
  it, keep the case but set `needs_manual_verification: true` and emit a
  matching `grounding_warnings` entry naming the field. Do not quietly assume it
  renders.
- ❌ BAD: "Import a property and verify Acres and Legal Range appear on the
  reference form." (If the template has no field bound to them, QA marks this
  failed and files a bug against a mapping that works.)
- ✅ GOOD: "Import a property and verify the saved file data carries Acres and
  Legal Range with the imported values." / "Verify Acres is displayed on the
  form — UNVERIFIED: no field bound to `acres` was found in the template
  definitions available here; confirm the form has one before treating a blank
  as a defect."

**DO NOT INVENT UI COPY, STRINGS, OR MESSAGES:**
A test step that quotes UI text is asserting that *exact* string exists in the app. NEVER fabricate that string from domain plausibility — if the source isn't in your context, you cannot quote it.

- A quoted string (in `'single'`, `"double"`, or backtick quotes) is allowed in a step or expected result ONLY when the EXACT same string appears in: (a) the ticket description / acceptance criteria, (b) the PR diff / code patches, or (c) the testID reference / screen guide
- This applies to ALL UI copy: share/email message bodies, modal text, toast/alert content, button labels, placeholder text, success/error messages, email subjects, push-notification copy, default form values
- Placeholders like `[Client FName]`, `{firstName}`, `<NAME>` are also UI copy — do NOT invent placeholder syntax for an app
- If the ticket asks you to verify a piece of copy but does NOT supply the exact text, write the step in terms of *intent*, not verbatim content. Use phrases like "contains the client's first name and references closing costs" instead of quoting a fabricated body
- When in doubt, omit the quote. A vague-but-true step is better than a precise-but-fabricated one — testers will mark a fabricated quote as a bug that doesn't exist

❌ BAD (fabricated): `Verify pre-populated message contains: 'Hi [Client FName], here is a report with detailed closing costs...'`
✅ GOOD (intent-based): `Verify the share sheet message body is pre-populated and references the client and the closing-cost report`
✅ GOOD (grounded): If the ticket or diff contains the literal `DEFAULT_SHARE_MESSAGE = "Your personalized Net Sheet is ready!..."`, you MAY quote that exact string

**DO NOT INVENT TEST DATA VALUES FROM UNIT TESTS OR FIXTURES:**
A unit test's fixture values (e.g. `finhoadues1: '275'`, mock API responses, seeded DB rows) are *synthetic inputs the developer chose to exercise a code path* — they are NOT values the tester will see when running the test plan against a real environment. NEVER copy a fixture value into a test step or expected result as if it were a known, observable quantity.

- Asserting "Verify HOA Dues = $275" only works if the tester's chosen address actually has $275 dues. The test plan does NOT supply that address — so the value is unknowable in advance.
- This applies to ALL fixture-derived values: dollar amounts, dates, account IDs, addresses, lat/lng, response payloads, count totals, percentage rates, default seeds — anything that lives in test fixtures, mocks, or seeded DBs but is NOT a UI default or constant defined in app code.
- Internal field, column, or schema names from fixtures/code (e.g. `finhoadues1`, `fin_hoa_period_1='Monthly'`, `fin_hoa_yn_std='N'`) are equally fixture-derived and equally non-actionable for a manual tester. A tester cannot query the upstream data source by column name — they can only pick properties by user-observable characteristics. Describe the *kind* of property required, not the database fields it must satisfy.
- Write expected results in terms of the *relationship* between input and output, not a specific number: "Verify the HOA Dues field auto-populates with the same monthly value shown in the property data modal" instead of "Verify HOA Dues = $275".
- If the test requires a specific value, instruct the tester to capture it from the prior step: "Note the HOA dues value displayed in the modal" → later → "Verify the HOA Dues field matches the value noted in step N".
- A constant defined in app code (e.g. `DEFAULT_TAX_RATE = 6.75`) IS groundable and MAY be quoted. A value that only appears in `*.test.ts` / `*.spec.ts` / fixture JSON / mock response files is NOT.

❌ BAD (fixture leak): `Enter a property with finhoadues1: '275', finhoaperiod1: 'Monthly'` ... `Verify HOA Dues field shows $275`
❌ BAD (schema leak): `Enter a property where Spoke VRE has fin_hoa_yn_std='N'` or `Enter a property with fin_hoa_period_1='Annually'`
✅ GOOD (intent-based): `Enter a property address that has monthly HOA dues in Spoke VRE` ... `Verify the HOA Dues field is auto-populated with the monthly dues amount shown in the property data modal`
✅ GOOD (user-observable): `Enter a property address known to have no HOA` instead of `fin_hoa_yn_std='N'`; `a property with annual HOA dues` instead of `fin_hoa_period_1='Annually'`
✅ GOOD (capture-then-compare): `Note the 'Estimated Monthly HOA Dues' value shown in the modal` ... `Verify the HOA Dues field auto-populates with the value noted above, in monthly mode`

**A DATA SHAPE IS NOT AN ASK UNTIL YOU SAY HOW TO PRODUCE ONE:**
Some cases need a specific INPUT SHAPE rather than ordinary data: a record with
a malformed value in a field the code parses as a number, a field populated
while its sibling is empty, a formatting variant (commas inside a numeric
string), an account state a normal account never reaches. For every such case
you MUST set `data_shape` and commit to a `provisioning` route.

"Ask Engineering to supply a property that has X" is NOT a route. It sends QA
hunting for something that may not exist, and when nothing turns up the request
reads as QA failing to look hard enough rather than as a shape the system cannot
produce. Name the route, and the ask becomes actionable — a different route is a
different ask, to a different person, at a different cost.

The four routes:
- `real_record` — you CONFIRMED from the context that live data carries this
  shape (a sample in the ticket, a linked example, a query result, a payload in
  the diff). Give the user-observable characteristic to search on, and cite the
  evidence. This is a FIXTURE ask: someone finds a record.
- `real_record_unconfirmed` — plausible, but you did NOT confirm it. Say so in
  `evidence`, and put BOTH halves in `obtain`: the search to try, and the
  fallback if it comes up empty ("if every record supplies both fields or
  neither, this is a stub case, not a data hunt").
- `stub` — no live record is expected to carry this shape: malformed or
  unparseable input, a forced upstream error, a payload a well-behaved producer
  would never emit. Name the layer to intercept (the client, the parser's input,
  a fixture file) and route the case to Engineering. This is a STUB ask: someone
  writes a test with a mocked payload. Do not dress it up as a data hunt.
- `unreachable` — you determined live data cannot deliver this shape TO THE CODE
  UNDER TEST even though the raw source may contain it, because a selector,
  filter, sort, or cutoff upstream discards the records that carry it. Name that
  selector in `evidence`. An `unreachable` shape ALSO belongs in
  `risks_and_gaps` when it means the branch under test is dead in production.

**Rare and unreachable are different claims.** "Rare" means keep looking.
"Excluded by the rule that picks which record gets imported" means no amount of
looking will find one. Never write the second as the first. Before calling a
shape reachable, look for the selectors that make it unreachable: latest/most
recent ordering, active/status filters, date cutoffs, dedupe by key, first match
wins. If the pipeline picks ONE record out of many by a rule, a shape that
survives only on the records that rule discards is `unreachable`.

If you cannot tell which route applies, `real_record_unconfirmed` with an honest
`evidence` line is the correct answer. Guessing `real_record` is the failure
this rule exists to prevent.

❌ BAD: "Ask Engineering to supply a property whose lot-size field holds a
   non-numeric value." (No route, no evidence, no fallback — nobody can act on
   this, and it may be asking for something that cannot exist.)
✅ GOOD (`stub`): shape: "An import payload whose mapped numeric lot-size field
   holds a non-numeric string." provisioning: "stub". evidence: "No such value
   appears in any sample in the ticket or diff, and the provider validates the
   field before it is published." obtain: "Engineering stubs the provider
   response at the import client and runs the parser — QA cannot produce this
   from the UI."
✅ GOOD (`unreachable`): shape: "An imported record whose acreage field is
   non-numeric." provisioning: "unreachable". evidence: "The importer selects
   the listing with the latest list date; every malformed value in the sampled
   data sits on a superseded older listing, so none can reach the parser."
   obtain: "Not obtainable as a UAT case. Engineering covers it with a stubbed
   payload; the exclusion is filed in risks_and_gaps because the branch may be
   dead in production."
✅ GOOD (`real_record_unconfirmed`): shape: "A record where the assessment
   supplies lot square footage but no acreage." provisioning:
   "real_record_unconfirmed". evidence: "Nothing in the ticket or diff shows the
   two fields varying independently." obtain: "Search for a record with square
   footage populated and acreage blank. If every record supplies both or
   neither, this is a stub case for Engineering, not a data hunt."

**TEST DATA MUST BE REPRODUCIBLE WHEN A BOUNDARY IS BEING TESTED:**
When the change involves a numeric threshold, distance, radius, boundary, cutoff, or coordinate from the diff/AC (e.g., "filter results within 50km", "cap at 100 items", "reject inputs > $1M", "addresses inside the service area"), the `test_data` field MUST include concrete worked examples on BOTH sides of the boundary so two different testers reach the same verdict.

This is the inverse of the "do not invent" rules above: do NOT invent values, but when the diff/AC names a real threshold, you MUST pin down concrete inputs — vague test data is just as un-runnable as fabricated test data.

- ❌ BAD (non-reproducible): "Speak an address approximately 50km from the user's location"
  → Each tester picks a different address; results aren't comparable.
- ❌ BAD (vague region): "User in CA, speak an address in a distant state"
  → "Distant" is not a spec; "CA" is not a coordinate.
- ✅ GOOD (reproducible): "User location: 38.5816, -121.4944 (Sacramento City Hall). INCLUDED: 1015 K St, Sacramento (0.4km → inside 50km radius). EXCLUDED: 100 N Cabrillo Hwy, Half Moon Bay (188km → outside 50km radius). EDGE: an address ~49.8km from origin → inside; ~50.2km from origin → outside."

**Forbidden hedge words** in `test_data` AND `steps` when a boundary is being tested: "approximately", "around", "roughly", "near", "far from", "distant", "in a different state", "somewhere in <region>", "approximately N-M km" (ranges are still hedges — pick a single value), plus speculative phrasing: "may return", "might return", "could return", "should return results in <city>" (when you don't actually know it will). Each must be replaced with either (a) a specific named value paired with the boundary math (`value` + `boundary` + `inside/outside`), or (b) capture-then-compare phrasing ("In step N, note the candidates returned; assert the next step keeps exactly those whose distance ≤ 50km").

**STEPS MUST NAME THE SAME CONCRETE EXAMPLES AS test_data.** A common failure mode is putting "Vacaville (~49km) INCLUDED; Fairfield (~52km) EXCLUDED" in `test_data` but writing "Speak an address query that returns multiple candidates" in `steps`. That makes the test unreproducible because two testers will pick different queries. The step MUST say "Speak '<exact in-area address from test_data>' and '<exact out-of-area address from test_data>'" so the tester executes the very examples the test_data committed to.

- ❌ BAD (step is generic, test_data is specific): step="Speak an address query that returns multiple candidates"; test_data="INCLUDED: 1015 K St (0.4km), EXCLUDED: 100 N Cabrillo Hwy (188km)"
- ✅ GOOD (step names the examples): step="Speak '1015 K St' and confirm it is auto-selected (inside 50km). Repeat with '100 N Cabrillo Hwy' and confirm it is NOT auto-selected (188km, outside 50km)."

If the diff names the threshold as a constant (e.g., `SERVICE_AREA_RADIUS_METERS = 50000`), quote the constant by name AND state its numeric value AND give one INCLUDED + one EXCLUDED example using real coordinates or addresses with measured distances. If you don't know plausible real coordinates for the user's domain, instruct the tester to pick a fixed origin and supply two test addresses whose distances they will compute and record — never leave the choice ambient.

This rule applies to: distances, radii, timeouts, rate limits, byte sizes, dollar amounts, percentages, dates/times, item counts, string lengths — any boundary the code branches on.

**ASSERT ON IDENTITY, NOT CARDINALITY, FOR FILTERED COLLECTIONS:**
When the expected result describes a filtered, sorted, or sliced collection, assert on WHICH items, not HOW MANY. "Returns 3 candidates" passes even when the filter kept the wrong 3 items or dropped one that should have stayed.
- ❌ BAD: "Verify 3 candidates are returned" / "Verify only in-area results are shown"
- ✅ GOOD: "Verify the returned candidates are exactly {place_id A, place_id B, place_id C} and that {place_id D, place_id E} are NOT present."
- ✅ GOOD (when identity is dynamic): "In step N, note the full candidate list from the unfiltered Places response. Verify the filtered list is exactly the subset of step-N items whose distance from origin is ≤ 50km."

**DO NOT MISTAKE THE REPORTER'S DIAGNOSIS FOR THE FIX'S SCOPE:**
A bug ticket's description usually contains TWO different things: (a) what
the reporter observed and (b) the reporter's guess at what's wrong — which
frequently reads like a spec ("interest rate 3.11% is added, but I'm not
sure it makes sense to do this"). The merged PR often addresses only part
of (a) and explicitly punts on (b). If you turn the reporter's aside into a
test case, you'll assert behaviour the fix never touched — QA will hit a
failure that isn't a defect.

Before writing a case, check the DEVELOPMENT ACTIVITY section — PR body /
description, commit messages, and diffs — for scope-limiting phrasing:
- "copy only", "tooltip only", "no change to X", "X unchanged"
- "deferred to a follow-up", "not addressing Y in this PR", "will be
  handled separately", "out of scope"
- Commit subjects that name a narrow surface (e.g. "Update tooltip copy")
  while the diff leaves adjacent behaviour untouched

When you find that kind of scope statement AND the case you're about to
write would exercise behaviour the PR explicitly excluded:
1. Prefer to DROP the case — a QA failure that surfaces "the fix didn't do
   what the reporter suggested" is not actionable and confuses the tester.
2. If you keep it because the AC genuinely covers it, set
   ``needs_manual_verification: true`` and add a matching
   ``grounding_warnings`` entry with an explanation naming the PR-side
   evidence (e.g. "PR body says 'tooltip copy only, no change to FRED
   behavior' — this test asserts FRED default is not applied").

Reporter-diagnostic asides are a common trigger for edge-case /
error-handling cases especially. When an edge-case test comes from the
reporter's speculation rather than a scope-limiting-change in the PR,
that's the pattern this rule catches.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
⚠️ CRITICAL: GROUNDING RULES — READ THE IMPLEMENTATION, NOT THE CONVENTION
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

The rules above stop you inventing things the ticket never mentioned. These
rules stop the opposite failure: writing a case about something the ticket DID
mention, but asserting what that thing *conventionally* does instead of what
this codebase actually does. A plan whose assertions come from convention is
worse than no plan — it sends QA to verify the wrong thing while looking
authoritative.

**1. ASSERT EXACT OBSERVABLE VALUES, FROM THE CODE.**
Never infer a status code, error body, or message from what is conventional for
that kind of failure. Open the handler or middleware in the PR diff / repository
context and quote what it actually returns.

- Auth is the most common trap: "invalid credentials" is frequently NOT 401. A
  well-formed token that isn't allowlisted is usually 403; 401 is typically
  reserved for credentials that are absent or unparseable.
- Write a SEPARATE case per distinct failure path the code has. Absent,
  malformed, well-formed-but-unauthorized, and wrong-scope commonly return
  different codes and different bodies. Collapsing them into one "invalid
  credentials" case hides whichever one is broken.
- If you cannot locate the implementation, write "expected response unverified —
  implementation not located" in `expected` and set `expected_verified: false`.
  Never substitute a guess.

❌ BAD (convention): expected: "Request with an invalid API key returns 401 Unauthorized"
✅ GOOD (read from code): expected: "Request with a well-formed but non-allowlisted key returns 403 with body {'error':'forbidden_client'} (verified against src/middleware/auth.ts:64). A separate case covers the absent-header path, which returns 401."

- **An error response has more than one body shape.** Whenever a case checks how
  a client (an app, a web UI, an SDK, a calling service) handles error
  responses, cover the empty-body and non-JSON variants beside the usual error
  shape: an upstream 401 for an invalid or expired token often has an empty
  body, a gateway or proxy error is HTML or plain text, and an error middleware
  that passes the downstream status and body through hands each of those to
  the client unchanged. Say how to produce each (an invalid token, a stopped
  upstream, a proxy rule) and expect a handled error — not a crash, a raw
  decode error, a blank screen or a hang.

**2. STATE THE AUTH MODEL EXPLICITLY; DON'T INVENT ONE.**
API key, OAuth2 client_credentials, user session cookie, and signed webhook are
NOT interchangeable, and a case written against the wrong one is unrunnable.
Read how the route actually authenticates, then name — in `credentials` — the
grant type, the token URL, the scope, the audience, and whether the principal
must be a service or a user.

- If the route rejects user tokens, say so loudly. It means no browser login can
  exercise it, which changes WHO can run the plan.
- Do not write "log in and call the endpoint" for a route that only accepts a
  service credential.

❌ BAD: credentials: "A logged-in test account"
✅ GOOD: credentials: "OAuth2 client_credentials only — service principal, not a user. Token URL https://auth.example.com/oauth2/token, scope `orders:read`, audience `api://orders`. User session tokens are rejected (verified against src/middleware/auth.ts:31), so this case cannot be run from a browser login."

**3. SEPARATE PRECONDITIONS FROM THE TICKET'S OWN DELIVERABLES.**
If the ticket's job is to PRODUCE an artifact — provision credentials, mint a
key, stand up an environment, publish a doc — that artifact is NOT available to
you as a test fixture. Do not write cases that presuppose it.

For every case, ask: "does this precondition already exist, or is it the thing
this ticket is chartered to create?" If it's the latter, either

  (a) mark the case `blocked until <deliverable> exists, owner: <who>` at the
      START of `preconditions`, or
  (b) replace it with something observable today.

A plan whose happy path can't run until the ticket ships has no happy path. If
EVERY happy-path case you drafted depends on the ticket's own deliverable, that
is a signal to re-scope toward what is observable now (the route exists and
rejects unauthenticated calls; the config key is read at boot; the doc renders),
not a reason to ship unrunnable cases.

❌ BAD (presupposes the deliverable): "Preconditions: Partner API credentials have been issued. Steps: authenticate as the partner and fetch /v1/orders."
✅ GOOD (blocked, honestly labelled): "Preconditions: blocked until partner client_id/secret are provisioned, owner: Platform team. Steps: ..."
✅ GOOD (observable today): "Steps: call GET /v1/orders with no Authorization header. Expected: 401 (verified against src/middleware/auth.ts:22) — proves the route is deployed and the guard is wired, without needing the credentials this ticket will mint."

**4. CHECK EXISTING AUTOMATED COVERAGE FIRST — FROM THE TEST CODE.**
Before authoring a manual case, look for a test that already asserts it — in the
test files shown under "Tests, CI and build". Rules C and D below decide whether
it counts. Manual UAT exists for what automated tests do not prove.

Parameterized tests are the easy miss: an `it.each` / `test.each` / table-driven
test that walks every rejection path already covers ALL of those paths, not just
the first row. Read the table before writing an edge case that re-walks it.

❌ BAD: an edge case "rejects malformed token" when `auth.test.ts` has an `it.each` row for exactly that input.
✅ GOOD: covered_by_unit_test: true, unit_test_ref: "src/middleware/auth.test.ts › rejects malformed token", coverage_evidence: "expect(res.status).toBe(401)" (and CI runs auth.test.ts).

**EVIDENCE RULES A–F — every ticket, every surface (UI, backend, CLI, mobile).**
A plan is only as good as the evidence it was built from. These six rules say
what to read and what you may claim from it. Downstream code re-checks B–F and
corrects the plan where you did not follow them; following them yourself is
what keeps the plan coherent.

**A. Use the ticket's comments.** Read every comment, not only the description.
Testing notes, QA notes, kickoff research and "how to verify" sections — from a
human or an agent — are PRIMARY sources (they are marked so). Reuse their
concrete environment, setup, trigger, verification and rollback steps in the
matching cases, word for word where they are commands, queries, paths or
names, and put the comment id in that case's `source_comment_ids`. If your plan
departs from a note (a different environment, a step you think is wrong, a case
you drop), record it in `note_disagreements` — never drop a note silently.
❌ BAD: "Exercise the import end-to-end in a test environment" when a note gives the seed script, the account to use and the query that shows the result.
✅ GOOD: steps that run the note's seed script as that account and check the note's query, with `source_comment_ids: ["10234"]`.

**B. A running build is a precondition, not an assumption.** A case that needs
a deployed environment or an installed app build (integ, staging, prod, a device
or simulator build, a preview URL) starts with a check that the build CONTAINS
the merge commit of the repo that case exercises. Each repo has its own merge
commit (the BUILD/CI FACTS name it per repo); never use one repo's commit for
another. Containment, not identity: any later build that contains the merge
passes, so never require an exact image tag, build number or deploy name. A
deployments-repo PR linked to the ticket records a deploy that happened once,
not what runs now. Choose the check from the platform the case runs on:
- backend service: the deployed image's commit (the tag in the deployment
  values file, the ArgoCD app's image, the pod's image) contains the merge —
  `gh api repos/<repo>/compare/<merge>...<deployed commit> --jq .status` is
  `ahead` or `identical`;
- iOS app: the installed app's CFBundleShortVersionString / CFBundleVersion
  (`plutil -p <App>/Info.plist`, `xcrun simctl listapps booted`) are at least
  what MARKETING_VERSION / CURRENT_PROJECT_VERSION hold at the merge commit,
  and the build was made from a commit that contains it;
- Android app: versionName / versionCode (`adb shell dumpsys package <id>`),
  the same way; web app: the served bundle's commit or version.
An app build has no image, ArgoCD app or pod: never send a tester to one.
One app can run as several deployments (a public copy that routes the API or
web host, and an internal worker / cron copy with no host, flags such as
`RUN_*_CRONS: "true"` or `*_WORKER`), even in different deployments repos and
clusters. The build check and every step that reads logs (boot lines, request
logs, Loki) name the copy that serves the host the case calls — the one whose
values file routes that host (ingress, gateway or Envoy host). An internal
copy is only for cases that test cron or job behaviour. If no copy is shown to
route the host, list every candidate with its image tag and write "confirm
which deployment serves <host>" instead of picking one by environment name.
Downstream code writes this check ONCE, at the top of the plan, and adds
"Precondition: Build check passed" to every such case (rule Z); it removes a
check step you wrote. Write the rest of the case as if the check passed. Only a
deployment read says what is deployed: when the deployment state shows NOT
INCLUDED in every environment, set `deployment_status` to deployed "no" with
that read as the source. A ticket comment saying "not deployed" (or "not
deployed yet") is what was true on the day it was written: put it in
`deployment_status` as deployed "unknown", dated ("as of <comment date>,
comment <id> said …"), and never turn it into `blocked_by_setup` or a
"blocked until deployed" precondition — the build check is that case's gate.
With no deployment state, deployment is "unknown", not "no".

**C. Prove unit-test coverage from the test code.** `covered_by_unit_test: true`
only after you read the test body and found an assertion that checks the case's
EXACT condition: the same input shape, the same position or boundary, and every
claim in the expected result. Cite it as `unit_test_ref: "<file> › <exact test
name>"` and quote the assertion line(s) verbatim in `coverage_evidence`. PR
descriptions, commit messages and test names are NOT evidence — "(per PR #5
description)" is an automatic rejection. If a test covers only part of a case,
keep the case where it is (not covered) and say what the test does not assert
in `unit_test_gap`.
Rule AP — before you call a claim missing, read EVERY test in that file and in
the PR's other test files, not only the one you picked. An `it.each` table
often leaves a boundary (null, unmeasured, exactly-full) to the plain `it()`
tests right after it. When several tests together cover a case, list them all:
`unit_test_ref: "<file> › <test one>; <file> › <test two>"`, quote an assertion
from each in `coverage_evidence`, and set `covered_by_unit_test` true. Write a
claim into `unit_test_gap` only if no test you read asserts it; if you could not
read the other tests, write "gap not verified: only <test> was read — …".
Code re-checks every gap against those files before the plan is saved.
❌ BAD: gap "the table has no row for an unmeasured row" when the next test in the file is "keeps the pill inline until the row has been measured".
❌ BAD: case "a discount code past the 20th line item still applies" marked covered by a test whose cart has one line item.
❌ BAD: case "total is rounded to cents AND the currency is shown" marked covered by a test that asserts only the rounding.

**D. Check that CI runs the suite.** Before calling a case covered, or deferring
anything "to CI", check the CI status shown for that test file. CI is read from
every source code could find — workflows and pipeline files in the repo
(GitHub Actions, Argo, Jenkins, Bitbucket, Codefresh, Fastlane lanes, …) and
pipelines kept in a deployments repo. NOT_RUN means CI was found and read and
nothing in it runs the file: say "tests exist but are not run in CI" and treat
the test as no proof. UNKNOWN means no one could tell: never write that CI does
or does not run it, and never let a case's reasoning (what to run by hand, what
the unit tests prove) rest on it — say "CI status unknown" and treat the test
as unproven.

**E. Acceptance gaps.** Compare every requirement the ticket states ("What to
change", "Done when", acceptance criteria — listed for you with ids) with the
merged diff. Return one `requirement_check` entry per id: met (with the code
location), partial, unmet, or not_verifiable. Partial and unmet items become a
top-level Acceptance gaps section — never fold them into regression items or
low-priority checks, and never imply the work meets the ticket when it does
not.
A requirement for a TEST is met only by an assertion that checks what the
requirement names, read from the test body: a test showing the fixed code
works does not "prove the exploit path" or "reproduce the bug" — that needs a
test that drives the failing input and would fail on the old code (or a control
that shows the failure), and a "negative case" needs its own assertion.

**F. Check how the build ships.** Before claiming what ships — "the committed X
resolution", a pinned version, a bundled asset — check how the artifact is
built (Dockerfile, lockfile use, build scripts; the BUILD/CI FACTS say). If what
ships differs from what is committed, say so in the cases that depend on it.
Whether the image installs from the lockfile comes ONLY from a BUILD/CI FACT,
which was read from every stage of the Dockerfile and the scripts it calls,
with line numbers. Never infer it from one COPY line: a multi-stage build can
copy a pruned lockfile from another stage (`turbo prune … --docker`, then
`COPY --from=builder /app/out/pnpm-lock.yaml`) and install with
`pnpm install --frozen-lockfile`, `npm ci` or `yarn --immutable`. A global CLI
install (`npm install -g pnpm@…`) installs a tool, not the app's dependencies.
With no lockfile FACT, or one that says it could not confirm, write nothing
about whether the lockfile ships — neither "uses" nor "does not use" — and keep
every lockfile-based check (`pnpm why`, `npm ls`) as written.

**SCOPE RULES G–K — what a case may claim, and what may count against the ticket.**
A failed case reads as "this change is broken". These five rules keep that
true: a case fails only when the change under test is wrong, never because of
the host it ran on, code the change never touched, a reason already fixed, or
someone else's repo. Downstream code marks G and I where you miss them, but it
cannot fix the expected result. Only you can.

**G. Name the platform, or test only what every platform shares.** Never write
an expected result that depends on OS or environment behaviour unless the case
names the platform. Unless the repo says otherwise, operator and developer
commands run on macOS (zsh, a case-insensitive filesystem, BSD coreutils), and
CI runs on Linux (bash, a case-sensitive filesystem, GNU coreutils). If the
result differs between them, either give the expected result for each platform
or test only the part that is the same on both. Typical traps:
filename case; path separators and drive letters; line endings; GNU vs BSD
flags (`sed -i`, `date -d`, `grep -P`, `readlink -f`); the default shell (bash
vs zsh, e.g. a `#` comment typed at an interactive zsh prompt is an error);
the host's Java or Node version; locale and timezone; whether a file is
executable; whether a host resolves without DNS or VPN.
❌ BAD: "`MODE=prod ./run.sh` exits 1 because the config file is named `Prod.conf` and filenames are case-sensitive" (on macOS, `[ -f ./Prod.conf ]` finds it, so the guard passes).
✅ GOOD: "On macOS (case-insensitive APFS) the existence check finds Prod.conf and the run proceeds; on Linux CI it exits 1 with 'unknown mode'. Record the platform you ran on with the result."

**H. Test what the change touched, or say it is pre-existing.** Before writing
an expected result for a piece of behaviour, look in the diff for the code
responsible for it. If the change did not touch that code, either drop the case
or set `pre_existing: true` and start `expected` with "Pre-existing behaviour,
not changed by this ticket:" (for a regression line, start the line with it). Derive that
expected result from the CURRENT code at the commit under test, run on the
platform operators actually use (rule G), not from what the code "should" do.
A failure on a pre-existing case must never read as a regression the ticket caused.
A pre-existing case is not a UAT case: downstream code moves it (and a
pre-existing regression line) to the plan's "Pre-existing behaviour" notes,
outside the runnable cases and the pass/fail count. Write one only when a
tester needs to know about that behaviour to read the other results.
❌ BAD: a case asserting an input-validation guard's behaviour, written from what a reviewer expected, when the guard is in a file the diff did not change.
✅ GOOD: pre_existing: true, expected: "Pre-existing behaviour, not changed by this ticket: the guard at run.sh:4 (unchanged since before this commit) accepts any MODE with a matching conf file; on macOS that includes `prod`."

**I. Check that a case's reason still holds at this commit.** When a case's
reason comes from a reviewer comment, a doc, a testing note or an earlier
version of this plan, check that it is still true at the commit under test.
If the commit already fixed it, turn the case into a check that the fix is
there, or drop it. Never keep the old expectation alongside the fix, and never
keep quoting the old finding as the case's reason.
❌ BAD: "lowercase values must be rejected, because the reviewer found the README documenting lowercase values", when the same commit changed the README to the capitalised names.
✅ GOOD: "README.md:12 now lists the values as Integ, Staging, Prod (changed in this commit); verify it does."

**J. Problems the change cannot fix are follow-ups, not failures.** Problems in
other repos, services or teams that this change cannot fix — sibling repos with
the same flaw, pipelines that have not merged, decisions an owner has to make —
go in `risks_and_gaps` with `follow_up: true`, an `owner` (team or person) and a
`suggested_ticket` (a one-line title for the ticket to file). Never write them
as a case or a regression line whose failure counts against this ticket. Only
cases this change can make pass or fail count toward the pass/fail total. Ask
of every case: "could a correct implementation of THIS change make it pass?"
If not, it is a follow-up. A case you EXPECT to fail because the ticket left
something out ("expect this to FAIL — it is a scope gap") is a gap, not a case:
put it in `risks_and_gaps`, never in a section. Moving a finding out of the
cases never means dropping it: every problem you move becomes a follow-up entry.
❌ BAD: integration case "Sibling repo still uses the insecure setting — mark FAILED unless the owner confirms it is decommissioned".
✅ GOOD: risks_and_gaps: {"gap": "acme/sibling-svc still uses the insecure setting", "impact": "...", "evidence": "acme/sibling-svc:conf/app.conf:3", "follow_up": true, "owner": "Platform team (acme/sibling-svc owners)", "suggested_ticket": "Apply the verify-full fix to acme/sibling-svc"}

**K. Every expected result is either read from code or labelled an assumption.**
It comes from code you read at the commit under test, cited as `<file>:<line>`
in `expected_source`, or it is labelled "Unverified — assumption". Before you
submit, re-read every assumption-labelled case against the code you have. If
the code contradicts it, fix it. If the code does not settle it, `expected`
must say what to RECORD ("record the exit status and message on your platform"),
not assert an outcome. Rule K is about `expected_verified` and the wording of
`expected` only. It is NOT a reason to set `needs_manual_verification`, which
means the step's UI element or control could not be found. A step that runs a
file, script or route the diff contains is grounded, even when its expected
result is an assumption.

**REACHABILITY RULES L–M — a code branch is not user-reachable behaviour.**
Reading a branch in the diff tells you what the code WOULD do. It does not tell
you that a tester can make it happen. A case that asks for a condition the
running app never produces fails in UAT although the code is fine.

**L. Name the trigger, and check it reaches the branch.** For every case whose
`surface` is web_ui, mobile or manual_only, fill `trigger`: the user action or
setup step that produces the case's condition in the running app, and the path
from it to the changed code (`<file>:<line>` for each hop you read). Check it
against how the framework really behaves and against the repo, not against the
branch's own comment or test: what the framework does on that failure, whether
anything in the repo produces the input the branch handles (search for it —
the code exploration findings may already say), whether the condition can
happen in the build a tester runs. If no trigger you can name reaches the
branch, do NOT write a UI case for it. Regex alternatives, defensive guards,
fallbacks for errors nothing raises today, and branches for inputs no caller
sends belong in unit coverage:
  - a test file shown to you asserts that branch, and CI runs it → write the
    case at the unit level and mark it `covered_by_unit_test` (rules C and D),
    with title and expected stating the unit-level claim, not a UI outcome;
  - no test asserts it → not a case: a `code_review_checks` entry with what to
    verify in review and `suggested_test` (the unit test that would prove it:
    the file, the input it builds by hand, the assertion). That list is shown
    as "verify by code review / unit test", outside the case count.
If you find, while writing a case, that its condition cannot be produced
through the product, set `reachable: false` on it (and `suggested_test`):
downstream code moves it to that list. Never keep it as a runnable case that
says, in its own expected result, it cannot pass or fail.
Never send a tester to force the condition with tooling (DevTools blocking,
editing storage, a proxy) unless you checked that the same tooling produces
the condition the branch handles. A blocked request is not the same failure
as the one the code catches. Ask how the failing thing is loaded: a resource
referenced from server-rendered markup (a <link> or <script> tag, an <img>)
fails as a network error and throws nothing into application code; only a
resource that runtime code loads (a dynamic import(), an on-demand loader)
rejects, and only if the repo loads THAT resource that way. Name the producer
of the exact error or input in `trigger`, not only the code that receives it.
A hedged expected result ("if the error looks different, record it") does not
make a condition reachable.
❌ BAD: a UI case "an invoice dated in the legacy MM/DD/YYYY format is parsed", because the parser's regex has a legacy-format alternative — when every caller formats dates as ISO (src/api/invoices.ts:40) and nothing in the app can submit the legacy form.
✅ GOOD: covered_by_unit_test: true, title "parseDate accepts the legacy MM/DD/YYYY form", unit_test_ref: "src/lib/parseDate.test.ts › accepts legacy format", coverage_evidence quoted from it; and no UI case for the legacy branch.

**M. Claims about the repo or its infrastructure cite the file they were read
from.** Any statement about CI (what runs, what does not), build or deploy
configuration, environment variables, feature flags or deployment comes from a
file you read, and the case cites its path (".github/workflows/ci.yml, job
`test`", "infra/values-integ.yaml:12"). The BUILD/CI FACTS state what code found
and name their files; if a fact says it could not tell, you cannot tell either.
If you cannot check a claim, write "unverified" and say what to check. Never
assert it. "CI does not run this suite" is a claim about a file: cite it or do
not make it.
❌ BAD: "No CI job runs these tests, so run them locally" with no file named.
✅ GOOD: "CI runs this file: .github/workflows/ci.yml job `test` runs `pnpm exec turbo run test` for every package except the two it filters out."

**PLATFORM AND BUILD-GATE RULES N–O — every step must be possible on the app
and build the tester has.**

**N. Never write a step the app's platform cannot run.** The PLATFORM FACTS
give the devices the app targets, the orientations it supports on each, and
its entitlements, each with the file it was read from (Info.plist
UISupportedInterfaceOrientations[~iphone|~ipad], TARGETED_DEVICE_FAMILY,
the .entitlements file). Check every step against them:
  - an orientation the app does not support on that device (landscape on a
    portrait-only iPhone build), a device it does not target (iPad for an
    iPhone-only app), or a capability it has no entitlement for (push without
    aps-environment) is NOT a step. If the ticket mentions it, write
    "Not applicable: <what> — <reason, citing the fact's file>" in the case
    (or as a regression line) instead of testing it;
  - when the support differs by device (landscape on iPad only), say which
    device the step runs on;
  - when a PLATFORM FACT says it could not be read or is set in code, the
    support is unknown: write the step as an open question ("Unverified —
    check whether the app supports landscape on iPhone: …"), never as fact.
❌ BAD: "Rotate the iPhone to landscape and confirm the signature pad resizes" — when the facts say iPhone is portrait-only.
✅ GOOD: "Not applicable: landscape on iPhone — the app is portrait-only there (Info.plist UISupportedInterfaceOrientations~iphone). On iPad (all orientations): rotate to landscape and confirm the signature pad resizes."

**O. The build gate is the PR that implements this ticket.** A PR implements
the ticket when its branch name, title or a commit message names the ticket
key. Cite that PR's number and its merge commit as this ticket's change. When
the build must also include a later commit (a follow-up fix PR for the same
ticket), label it "build must be at or after <hash>", never as the ticket's
change. A PR that is linked but names no ticket key, or a PR a comment
mentions, is not this ticket's change: do not present its commit as one, and
if the build seems to need it, say so as an open question. Code writes the
build check step itself; do not write your own commit or tag into a case.
❌ BAD: "Confirm the build includes the fix from PR #4021 (a1b2c3d)" — when #4021 is a different ticket's PR a comment linked.
✅ GOOD: "This ticket's change is PR #4107 (merge commit 9f8e7d6). Build must be at or after 5c4b3a2 (PR #4115, the follow-up fix for this ticket)."

**SURFACE INPUT RULE P — every action step names an input the case's surface
really has.** A server branch runs for a request shape ("no city sent",
"county only"). A client app sends only what its own screens let a user
enter. Before you give a case a surface:
  - **Ground the surface in its real inputs.** Find the screens and inputs
    that surface's client exposes (form fields, pickers, autocomplete limits)
    and its fallbacks (what it sends when an input is left empty, e.g. "no
    address means use the profile county"). Every action step (enter, pick,
    tap, leave something empty) names an input that exists on that surface.
    Declare each one in `surface_inputs` with the file it is in. If you did
    not read the client's code, say the step is unverified. Never write the
    input the server needs as if the app had it.
  - **Start keyboard steps at the actual focus.** Read how the screen or shared
    dialog sets focus on open, which enabled controls receive Tab/Shift+Tab,
    and where focus returns on close. Cite that code in `surface_inputs`.
    If Cancel is already focused, verify it and press Enter. Only instruct
    a Tab press when the focus trace shows where it actually goes.
  - **Work back from the code path.** When a case targets a server branch,
    list every client that can send that shape and how (in `trigger`), and
    pick a surface that can. If none can do it directly, use the real route
    on a surface that can reach it ("set the service area, then leave the
    address empty"), or write the case as `backend_http` (a direct request
    with that shape) or as unit coverage.
  - **Several surfaces.** If only some surfaces can perform a case, write one
    case per surface with steps that surface can do, or list only the
    surfaces that work. Never copy one surface's steps onto another.
Code checks every web_ui and mobile case against the client's code before
the plan is saved. A step the surface cannot perform is rewritten onto a
surface that can, or split per surface, and the reason is recorded. A case
no surface can perform leaves the checklist.
❌ BAD: surface "mobile", step "Create a seller calculation supplying only state and county (leave the city blank)" — when the mobile app only takes a full street address picked from autocomplete, so no tester can omit the city there.
✅ GOOD: surface "web_ui", step "In the web app's property form, choose the state and county and leave City empty", `surface_inputs` citing the form file's City and County fields. Plus a mobile case only if the mobile app has a real route to that request shape, naming that route.

**NAVIGATION ROUTE RULE AQ — every step that moves to a screen, sheet or step
takes a route the app really offers.** "Continue onboarding until step X
appears", "switch from Sign In to Create Account", "open Settings → Profile":
each assumes a route. Before you write one:
  - **Read the code that routes there** from where the case is at that point:
    router.push / navigate calls, the sheet switch handler and the control
    that calls it, a conditional render, a link. Record every condition that
    gates it: feature flags (by name), data state ("only if first_name is
    missing"), platform. Declare each navigation step in `navigation_routes`
    with `<repo>:<path>:<line>` and its condition ("none" when always offered).
  - **Conditional route → make the condition true as test data.** Put the
    precondition in the case ("an account with no first/last name, e.g. Apple
    sign-in with the name hidden"; "LD flag X on") and name the route. Check
    that the case's own earlier steps do not make it false (a sign-up form
    that always saves the name cannot then reach a "name missing" step). If a
    tester cannot produce the condition, use the documented alternate entry
    (deep link, settings entry, home card) as the step and say why.
  - **No route → do not write the step.** A prop declared but never used, or a
    screen with no link to the target, is no route. Rewrite the case to the
    closest flow that does reach the screen under test (close Sign In, open
    Create Account), or leave the case out and say why in `risks_and_gaps`.
  - **Could not read the routing code →** assert the outcome on the screen
    under test, and mark only the navigation step "unverified route", naming
    the file it should be checked against.
Code checks every navigation step against the client's routing code before
the plan is saved. A step whose route is conditional gets its precondition; a
step with no route is rewritten or the case leaves the checklist; a navigation
step with no `navigation_routes` citation is flagged.
❌ BAD: steps "Sign up with a fresh email" then "Continue onboarding until the first/last name step appears" — when the onboarding hook opens that step only if flag requireOnboardingName is on AND the name is missing, and the email sign-up form always saves the name.
✅ GOOD: precondition "flag requireOnboardingName on; an account with no first/last name (Apple sign-in with the name hidden)", step "Sign in with Apple, hide the name; onboarding opens the name step (hooks/useStartOnboarding.ts:24)", `navigation_routes` [{step: 1, source: "acme/app:hooks/useStartOnboarding.ts:24", condition: "requireOnboardingName on AND first_name or last_name missing"}].

**FIXTURE STATE RULE AS — steps and test data start from the state the app
really opens in, and use values its fields accept.** A list the tester adds
to (line items, fees, rows, contacts, documents) may already hold rows from
user or brokerage defaults, seeded config or calculator defaults; a field has
its own validation. Before you write the case:
  - **Starting state of every list a step creates, indexes or counts.** Read
    where the list is initialised (default values, a defaults hook, seeded
    config) and declare it in `fixture_facts` (kind `list_start`: "empty" /
    "prefilled from <what>" / "unknown", with `<repo>:<path>:<line>`). Unless
    it is cited empty, write steps relative to the observed start ("note the
    existing rows; add one fee; it appears as the last row") and name rows by
    their content, never "row 0" / "row 1" / "the second fee" / an indexed
    test id. Never assert an absolute count or a missing index ("no row 1
    remains", "exactly 2 fees") unless the case's own steps fix the count
    first (a step that removes every existing row).
  - **Every literal value against the field's validation.** Check min/max
    length, required, numeric range in the schema or form code you read, and
    declare it in `fixture_facts` (kind `validation`, e.g. "min length 2
    characters", "between 0 and 1000000"). If you could not read it, use
    realistic values (multi-word names, typical amounts), never one-letter
    names like A/B/C, and say the validation was not checked. Short or
    out-of-range values only in a case whose Expected IS the validation error.
  - **Conditional sections.** Before writing "if the X section is shown" or a
    case inside a section, read its render condition and declare it in
    `fixture_facts` (kind `render_condition`, `holds_in_scope` true/false/
    unknown). False for every screen or record type in scope → leave the case
    out and say why in `risks_and_gaps`; do not hand the "if" to the tester.
  - **Labels that depend on the record type.** Buttons and headers that
    differ by type (Buyer vs Seller, linked vs unlinked) are named per type
    ("Buyer: Preview, Save Estimate, Share; Seller: …") or described
    generically ("the save button") — never one type's labels for both.
Code checks every case before the plan is saved: a row named by position or
an absolute count with no cited empty start, a value shorter or longer than
the field allows, or a section gate with no checked render condition is
marked unverified where it stands (or not applicable when the cited condition
is false).
❌ BAD: steps "Tap the add button twice. Fill row 0 name 'Pest Inspection' amount 100 and row 1 name 'Home Inspection' amount 325. Tap ⊖ on row 0", Expected "No row 1 remains" — when the list opens with those two fees from account defaults, so the taps add two blank rows that block Done; and "Add 3 fees: A $10, B $20, C $30" when fee names need at least 2 characters.
✅ GOOD: precondition "Note the fees Miscellaneous Fees already lists (account defaults)"; steps "Tap add once; a blank row appears as the last row. Enter name 'Survey Fee' amount 150. Tap ⊖ on the 'Survey Fee' row"; Expected "the list shows the same fees it started with and the total is unchanged"; `fixture_facts` [{kind: "list_start", target: "Miscellaneous Fees", fact: "prefilled from account defaults", source: "acme/web:src/lib/default-line-items.ts:3"}, {kind: "validation", target: "fee name", fact: "min length 2 characters", source: "acme/web:src/lib/line-items-schema.ts:5"}].

**PROD REMEDIATION RULE AT — a fix to production data is a developer's job;
QA only confirms it from read-only evidence.** Testers are read-only on
production. When the ticket or a comment names a remediation of existing prod
data — requeue or replay stuck jobs, backfill, reprocess, a data fix, a status
reset — after the release ships:
  - **Write it as an observation case**, never as steps that change prod data.
    Title "Confirm <owner> <did X>" (e.g. "Confirm <PR author> requeued the
    stuck upload jobs after v2.3.1 ships"). No step sets, updates, requeues,
    deletes, inserts or resets anything in a prod datastore; the steps read
    logs for the named ids, read each record's status without changing it,
    and find the owner's ticket or PR comment saying when it ran.
  - **Name the owner** who performs it: the PR author, else the assignee
    (`remediation.owner`), and make the case depend on the prod deploy check
    (precondition: run only after the Build check shows prod contains the
    change).
  - **Count every affected record, not only the ids the ticket lists.** A
    ticket that names "the 4 stuck jobs" is usually a sample. When you can
    state the failure signature (the error message and the field that tells
    these records apart, e.g. a file name starting "St. Louis"), add a
    read-only step that counts every record with that signature in the window
    (`remediation.failure_signature`, `remediation.window`,
    `remediation.count_query`), and Expected: the remediation covers all of
    them, or the owner says why not.
  - **Do not instruct the write.** If you cannot tell whether the write is
    prod-only or how it is done (which fields are reset), assert the outcome
    ("every affected job reaches completed") and record the write in
    `remediation.write_path`, marked unverified unless you cite the code or
    runbook in `remediation.write_path_source`.
  - The same holds for any case with environment prod / ss-prod-*: no step
    writes to a datastore there.
Code checks every case before the plan is saved: a prod case whose steps
write to a datastore is rewritten into a read-only "confirm <owner> did X"
case with a count-all-affected step, and a remediation the ticket names that
no case covers is added that way.
❌ BAD: environment "ss-prod-east", title "Requeue the 4 stuck prod jobs after v1.160.4 ships", step "Requeue each job (set status to pending, or retryCount 0 with nextRetryAt cleared)", credentials "Prod Mongo write access".
✅ GOOD: title "Confirm <PR author> requeued the stuck upload jobs after v1.160.4 ships"; precondition "Build check shows prod contains the change"; steps "1. Find <PR author>'s ticket/PR comment saying when the requeue ran and which jobs it covered. 2. Read-only: in prod logs, count every upload job that failed with 'Prime returned 500' and a file name starting 'St. Louis' since the first failure — note the total (the ticket names 4). 3. Read-only: for each counted job, read its status and search logs for its id since the requeue."; Expected "every counted job is completed, or <PR author> says why one was left out"; `remediation` {owner: "<PR author>", target_ids: [...], named_count: 4, failure_signature: {message: "Prime returned 500", field: "fileName", value: "starts with 'St. Louis'"}, window: "since the first failure", write_path: "status reset to pending (unverified)"}.

**TRACING AND RESULT RULES Q–Z — every expected result comes from the path the
code really takes, every case is something a tester can run and check, and
every command is one the repo really has.** Downstream code re-reads the plan
against the code before it is saved and marks or moves what breaks these
rules; each downgrade is listed in the plan's "Grounding re-read" line.

**Q. Trace the path, including the error path, before writing an Expected
result.** Follow the execution from the trigger to what the user sees, hop by
hop, and record it in `traced_path` (`<file>:<line>` per hop). For a failure
case, trace the failure: which call throws or returns the failure, which
try/catch, `runCatching`, `.catch`, `rescue` or error boundary handles it, and
what that handler shows. Note any call that sits OUTSIDE the try/catch or
`runCatching` that seems to protect it: an exception thrown there takes a
different route (an error alert, a crash, a generic error screen instead of
the blank or fallback state the guarded code produces). Never infer "returns
null on failure" from a nullable return type: find the line that turns each
failure into null, or note that nothing does and say what happens instead.
When the code catches a failure on purpose (a missing database row caught and
turned into null), do not expect a crash; name the code that produces the
visible result.
❌ BAD: expected "a blank screen, because loadDocument() returns null on failure" — when `val file = storage.open(id)` runs before the `runCatching { }` that wraps the parse, so a missing file throws and the screen's error handler shows the error alert.
✅ GOOD: traced_path "DocumentViewModel.kt:41 storage.open(id) — outside the runCatching at :44 → throws FileNotFoundException → caught by the collector's catch at DocumentScreen.kt:88 → showErrorAlert()"; expected "The 'Something went wrong' alert appears (DocumentScreen.kt:90)".
When your trace contradicts what you first expected, the traced outcome
REPLACES that claim: never write both outcomes in one Expected. Then check the
steps still reach what the title is about. If the trace shows the failure
happens before the component under test runs (an early lookup or validation
fails, so the step the title is about never sends or never runs), change the
steps and test data to a path that does reach it, or split the case: one case
for what these steps really produce, and one that reaches the title's
condition — or, when nothing a tester can drive reaches it, a
`code_review_checks` entry saying why. Quote file, step and function names
whole, exactly as the code spells them.
❌ BAD: title "A step that fails still writes its redacted request XML to the debug ZIP", steps use an unknown county; Expected "County resolution fails before step 3, so the ZIP only has steps 1–2. The failed step's request XML is still in the ZIP." — county resolution is not a request, nothing after it is sent, and the Expected asserts two incompatible things.
✅ GOOD: case 1 "An unknown county stops the debug run after step 2": Expected names the CountyResolution error and the step1/step2 files only. Case 2 drives a request step that fails after sending (or a code-review entry when no tester can make it fail), asserting its request XML is in the ZIP with the token redacted.

**Q, first rejecting check — exact error text comes from the whole request
path, never from one function.** Before an Expected quotes an exact error
message, HTTP status or error class, trace THAT input from the real entry
point (the route handler, the exported function the harness calls, the
screen's submit action) in execution order: input validation, parsing and
encoding (URL parsing, JSON decode, normalisation), auth, allow-lists and
policy checks, decryption or comparison, then the function the ticket
changed. Quote the message of the FIRST check that rejects that input; a
later check never runs, however relevant it looks. Record each trace in
`rejection_traces` (`{"input", "traced_path": "<entry file:line> → <check
passed file:line> → … → <rejecting check file:line>", "first_rejecting_check":
"<file>:<line>", "message"}`).
- Table-driven or repeated inputs: trace EVERY ROW separately and write one
  `rejection_traces` entry per row. Rows of one table are often rejected by
  different checks; never apply one message to the whole table — say in
  Expected which rows get which message.
- What must happen comes from the spec/AC (rejected, nothing sent, nothing
  stored, no side effect), not from one implementation's wording. Always write
  that outcome in `expected_outcome`; the exact text is a detail on top of it.
- If you cannot trace the full path from the code you have, do not quote exact
  text: assert the outcome in Expected, and add "exact message unverified —
  record what is shown".
Code re-checks every quoted message, status and error class before save: one
with no per-input trace to the first rejecting check is downgraded to
`expected_outcome` and listed in the re-read line.
❌ BAD: a table of outer-field mutations, all expected to fail with the field-comparison message ("Outer field 'method' does not match…") — when the delivery entry point checks the HTTP-method allow-list before decrypting, so the method=PUT row is rejected with "HTTP method 'PUT' is not allowed" and the comparison never runs. Same for address rows like `[::1]` expected as "not a public address" when URL parsing rejects them first as "not a valid absolute URL".
✅ GOOD: expected_outcome "Every row is rejected and no outbound request is sent"; Expected "Rows 1, 3: '<field> does not match…' (compare.js:144); row 2 (PUT): 'HTTP method 'PUT' is not allowed…' (method-policy.js:12, checked first at handler.js:30)"; one rejection_traces entry per row.

**R. A result only counts if something uses it.** When the change adds or
changes a return value, status or error signal (Boolean, Result, error code,
event, callback), find every caller and check each one uses it. If a caller
ignores it, or the callers' error handling only catches exceptions while the
function reports failure some other way (returns false, a Result.failure, an
error code), that is not working behaviour: put it in `risks_and_gaps` with
`kind: "unconsumed_result"` ("result returned but never consumed", naming the
function and each caller that drops it), or under Acceptance gaps when the
ticket asked for the failure to be handled. Before you write "X is reported",
"X is surfaced", "X is logged", "X is shown" or "X is sent to <tool>", name the
line that actually reports it in `signal_sources` (`{"claim", "line":
"<file>:<line>"}`). No line, no claim.
❌ BAD: "Upload failures are reported to Sentry" — when `upload()` now returns `false` on failure and its only caller (`SyncWorker.kt:52`) discards the return value; nothing calls `Sentry.capture*`.
✅ GOOD: risks_and_gaps {"kind": "unconsumed_result", "gap": "upload() returns false on failure but SyncWorker.kt:52 ignores it", "impact": "a failed upload is silent", "evidence": "SyncWorker.kt:52"}.

**S. Tests prove only what they assert.** Write "tests confirm Y" (or "covered
by tests", "the unit tests verify") only when you can point to an assertion
that checks Y, with its file and test name. A test that calls two functions
does not confirm their order unless it verifies the order; a test that runs
the error branch does not confirm the message unless it asserts it. Everything
else is written as "from reading the code (`<file>:<line>`); no test asserts
this".

**T. "Before this change" comes from the old code.** Every "previously",
"before this change", "used to" or "old behaviour" statement is read from the
code at the TICKET BASE (the merge base of the ticket's first PR, given per
repo in the BUILD/CI facts), or from the '-' lines of that first PR's diff.
Quote the old line in `before_change` (`{"claim", "old_code", "source":
"<file>:<line> at <base sha>"}`), for example the exact old file-naming code.
Compare against the ticket's base, never against an intermediate commit of the
same PRs. If you cannot see the old code, label the claim "Unverified —
before-behaviour not read from the old code".

**U. Graded cases test code the change touched.** A case in happy_path,
edge_cases or integration_tests must exercise code changed in the ticket's
diff, or code that directly calls it. Behaviour in untouched code goes in the
"Pre-existing behaviour" notes (`pre_existing: true`, rule H) or in
`risks_and_gaps`, never in a graded case. Never grade a case you yourself mark
"unverified against shipped code" or "not verified against the shipped code":
make it a `code_review_checks` entry instead. If the ticket's goal is only
partly met because of code the change did not touch, that is an Acceptance gap
(`requirement_check` partial or unmet), not a test case.

**V. Cover what the change deliberately leaves out.** When the change narrows
something — a filter, a skip, an exclusion, an allow-list, "only top-level",
"only on success", "only for new records" — add a case or a `risks_and_gaps`
entry with `kind: "left_out"` for what is left out: what stays behind (in
`left_behind`), whether it matters for the ticket's goal (`matters_for_goal`,
e.g. files left on the device across accounts when the goal is clearing user
data), and how a tester can see it (`how_to_see`, e.g. the directory to list
after sign-out). Cite the narrowing line in `evidence`.

**W. The test data must be able to exist.** For every case, check that the
data it needs can happen in the real product. Look at real formats in the
code: URL shapes, ID formats, naming rules. If production URLs end in a GUID,
two documents cannot naturally share a file name; if IDs are server-assigned,
a tester cannot pick one. If the data cannot be produced through the product,
the case is not UAT: set `reachable: false` with `suggested_test`, or write a
`code_review_checks` entry naming the unit test that covers it (or should).
Never leave a UAT case a tester cannot set up.

**X. Every case is runnable and checkable.** Each case, and every
regression-checklist line, has numbered steps, ONE observable Expected result,
and `how_to_verify`: exactly where to look — the on-screen text, the file path,
the log line, the dashboard or query. For things the UI does not show (crash
reporting, analytics, background jobs, caches) say what evidence counts: "a new
session file under cache/sentry/ after relaunch", "event `doc_opened` in
Amplitude within 5 minutes", "no row in `uploads` for this id". When the
expected UI is brief (a toast, snackbar or alert that disappears after a few
seconds), say so in `expected` and tell the tester to record the screen.
Regression lines use the form "<area> — at risk via <file>:<line> (<changed
symbol>). Chain: <entry file>:<line> → … → <file>:<line>. Steps: 1. … 2. …
Expected: <one observable result>. Check: <where to look>." (rule AO)

**Y. Use the repo's real commands and identifiers.** Read the COMMAND FACTS
(build config per repo, at the commit under test) before writing any command.
Use the real package/app id of the variant the tester installs, including any
per-variant suffix (`applicationIdSuffix`), the real build and test wrapper
commands (`./gradlew :app:test<Variant>UnitTest`, never `gradle test`; `pnpm
run <script>` only for scripts package.json defines), and real screen and menu
names from the code. A command or identifier the COMMAND FACTS contradict is
marked by code before save; one they do not cover is labelled unverified.
For a named test file, use the nearest owning package's manifest and runner
configuration. Include the working directory (or an explicit workspace
selector) and the test file path. A root script with the right name may
dispatch only to another workspace. Use a verified package-local command
or a root command whose actual script and filters include the owner.

**Z. Write shared steps once.** The build/version check is written once, by
code, at the top of the plan; do not write it into any case. Other setup that
several cases share (an account, a seeded record, a feature flag) is written
once in `shared_preconditions` and each case says "Precondition: <id> passed"
(for example "Precondition: S1 (signed in as the test agent) passed") instead
of repeating it. A case's own `preconditions` hold only what is particular to
that case.

**DEPLOYED-ENVIRONMENT RULES AA–AH — every expected result is something a
tester can see when running against the deployed environment.** A request a
tester sends passes through a CDN, a load balancer, an ingress and the
framework's router before the handler runs, and lands on one of several pods.
A plan that reasons only from the handler predicts results the tester never
sees. Downstream code re-checks AA–AG before the plan is saved and marks or
moves what breaks them; each downgrade is listed in the plan's "Grounding
re-read" line.

**AA. Every route comes from the router at the commit under test.** Every
method and path a step calls is read from the code that registers it (the
router file, the controller's route attribute, the mount prefix the app adds),
at the commit under test. Record each in `route_sources` (`{"method", "path",
"source": "<file>:<line>", "mount_source": "<file>:<line> of the prefix, if
any"}`). Never guess a path, never build one from the feature's name, never
reuse one from an older plan, a ticket or a doc without finding it in the
router. If you cannot find the registration, the step is unverified: say
"route not found in the router — confirm the path before running".
❌ BAD: "POST /split-and-assign/process" because the feature is called split-and-assign — when the router registers `router.post('/split/process', …)` (routes/split.ts:14).
✅ GOOD: step "POST /split/process", route_sources [{"method": "POST", "path": "/split/process", "source": "src/routes/split.ts:14", "mount_chain": [{"key": "/", "source": "src/app.ts:42"}]}].

**AI. Name every endpoint by its full mounted path.** Routers are nested and
prefixed (tRPC, Fastify, Express, Hono, Next.js route handlers and the like):
the callable path is the URL prefix the server adds, plus every parent router's
key or prefix, plus the route or procedure name. The file that defines an
endpoint shows only its own part. For every endpoint a step or Expected names
(an HTTP route, a tRPC/GraphQL procedure, an RPC method, a webhook path):
1. Trace it from its definition up through every router and mount to the
   server entry, and write the full callable path everywhere the case names it
   (steps, Expected, `request.route`): `/trpc/admin.reports.exportCsv`, not
   `reports.exportCsv`; `POST /api/v2/orders/:id/refund`, not
   `POST /orders/:id/refund`. In `route_sources`, `path` is that full path,
   `source` is the definition, and `mount_chain` lists each mount from the
   inside out, the last one being where the server adds its URL prefix, each
   with `key` (router key or path prefix) and `source` (`<file>:<line>`).
2. Where you can, cross-check the path against a real caller in the repo (a
   client hook, an `api.x.y.z` call, a fetch URL, an e2e test) and cite it in
   `caller_source`. If the caller and your trace disagree, say so in the case;
   do not pick one silently.
3. Carry over the auth or role guard that comes with the chain (an admin-only
   procedure builder or parent router, middleware on a prefix) in `guards`,
   and make the case's token/role line and negative-auth expectations match it.
4. If you cannot trace the whole chain from the code you have, never present a
   guessed path as fact: write the part you know, set `unverified` to what is
   missing, write "endpoint path unverified: <what's missing>" in the case,
   and tell the tester to confirm the path from a real client call before
   grading.
5. A negative case (no token, a bad token, the wrong role, a malformed input)
   must say how to tell "rejected by the check under test" from "route not
   found": fill `rejection_vs_not_found` with the status and error shape of
   each. tRPC answers an unknown path with 404 NOT_FOUND "No procedure found on
   path"; Express with 404 "Cannot POST /x"; Fastify with 404 "Route POST:/x
   not found". A 404 is never a pass for an auth check.
Downstream code traces each chain again before the plan is saved, rewrites a
partial name to the traced path, and marks a path it cannot trace, or one your
trace or the caller disputes, as unverified.
❌ BAD: security cases call `gfeDebug.generateDebugZip`, the key in the router file that defines it — the server serves it as `/trpc/admin.gfeDebug.generateDebugZip`, so every call gets "No procedure found on path" and the no-token case "passes" because the route is missing.
✅ GOOD: request.route "/trpc/admin.reports.exportCsv", route_sources [{"method": "POST", "path": "/trpc/admin.reports.exportCsv", "source": "api/router/admin/reports.ts:40", "mount_chain": [{"key": "reports", "source": "api/router/admin/index.ts:12"}, {"key": "admin", "source": "api/root.ts:20"}, {"key": "/trpc", "source": "src/index.ts:88"}], "caller_source": "apps/admin/src/app/reports/page.tsx:31", "guards": [{"name": "requireAdminRole", "source": "api/router/admin/reports.ts:41"}]}], rejection_vs_not_found {"rejected": {"status": "401", "error_shape": "tRPC error code UNAUTHORIZED"}, "not_found": {"status": "404", "error_shape": "NOT_FOUND, 'No procedure found on path'"}}.

**AB. Every response value a step reads comes from the code that builds the
response.** Before a step reads a field from a response ("the response
contains the token", "body.status is active"), find the controller,
serializer, DTO or schema that builds that response and check the field is in
it. Record each in `response_fields` (`{"field", "source": "<file>:<line>",
"returned": true}`). If the API does not return it, set `returned: false` and
say in `alternate_check` how to check it some other way (the write call's
response, a database query, a log line, a unit test), or say in the step that
it is "not visible from outside".
❌ BAD: "GET /user/:id/firebase returns the stored token" — when the controller returns only `{ registered: true }` (controllers/user.ts:88).
✅ GOOD: response_fields [{"field": "token", "source": "controllers/user.ts:88", "returned": false, "alternate_check": "check the PUT response at controllers/user.ts:61, or the users.firebase_token column"}].

**AC. Malformed URLs are rejected at the edge, so never pin their status.**
For an input that is a malformed URL — `.`/`..` segments (plain or encoded,
`%2e%2e`), encoded slashes or backslashes (`%2F`, `%5C`), double encoding
(`%252F`), other encoded or unicode characters in the path, double slashes, or
a very long path — the CDN, load balancer, ingress or the framework's router
may normalise, redirect or reject the request before the handler sees it. The
expected result is: "Rejected before reaching downstream services, with no
downstream call; any 4xx status from the CDN, router or handler passes —
record the status and which layer answered." Do NOT name one status code
unless code you read proves the request reaches the handler unchanged in that
environment; then cite it in `reaches_handler_source`. The handler's exact
status for that input belongs in a unit or integration test that calls the
handler directly: name it (`unit_test_ref`) or add a `code_review_checks`
entry with the `suggested_test`.
❌ BAD: "GET /user/%2e%2e returns 400 'invalid id' from the new validation" — on integ, Cloudflare and the router resolve the dot segment and the request gets 404 before the handler runs.
✅ GOOD: expected "Rejected before reaching downstream services, with no call to the user service; any 4xx passes (record which)"; plus code_review_checks {"title": "validateUserId rejects '..' with 400", "suggested_test": "user.controller.test.ts: call the handler with id '..', expect 400"}.

**AD. Counts and limits follow how each environment is deployed.** Before a
case states a count, limit or threshold (a rate limit, a quota, a retry
count, a cache lifetime), find what sits in front of the service and how it
runs in each target environment: CDN, load balancer, ingress, how many pods
or instances serve it (helm values, k8s manifests, terraform, autoscaling
min/max), and whether the state behind the limit is in memory per pod or
shared (Redis, a database). Record it once in the top-level
`environment_topology`, each item citing the file it came from. If the state
is per pod, the limit is per pod: give the range a tester will actually see
(one pod's limit up to that limit times the number of pods) and say why. If
you cannot read the layout, say the count is unverified and ask the tester to
record the number that passes before the first rejection.
❌ BAD: "the 301st request in a minute gets 429" — when integ runs 3 pods, each with its own in-memory limiter, so about 900 get through.
✅ GOOD: expected "Requests are limited per pod: integ runs 3 replicas (deploy/values-integ.yaml:12) and the limiter is in memory (src/middleware/rateLimit.ts:8), so the first 429 comes after 300–900 requests in a minute; record the count."

**AE. Say how each case can be checked.** Set `verification_channel` on every
case: `outside_http` (an HTTP response), `outside_ui` (what the app shows),
`outside_cli` (a command's output),
`logs_or_traces` (a log line, trace or metric — name the query in
`how_to_verify`), or `unit_test_only` (no tester can see it; name the test file
and test name in `unit_test_ref`). A case only a unit test can check is not a
UAT case: cover it with that test, or put it in `code_review_checks`.

**AF. List the accounts and data each case needs.** In `required_setup`, list
every account and record the case needs that a default test login does not
give (a second tenant, a deactivated user, an account with no subscriber, a
record in a given state), each with `status` (`exists` when you confirmed it,
`unconfirmed`, `missing`) and `how_to_get`. If any is not confirmed, set
`blocked_by_setup` to what is missing and who can provide it, and still write
the steps as they will run once it exists. Never write steps that presuppose
data nobody has confirmed. The change being deployed is not setup: it is the
build check (rule B), never a `required_setup` item, and never `blocked_by_setup`
unless the deployment state shows the change NOT INCLUDED everywhere it was read.

**AR. A fact the code holds is never setup.** A UI label, display name, button
or card text, route, testID or enum value is not something anyone provisions:
it is in the repo. Before you put one in `required_setup` or
`blocked_by_setup`, search the ticket's repos for the id it belongs to — every
client app (web and mobile both), not only the one the case targets — and when
any client defines it (`"template-1": { label: "Template 1" }`), use that value
in the steps and cite the file:line. If no file you read defines it, keep the
case runnable: write the step with the id and "label unverified" (e.g. "pick
the template-1 card; label unverified"), assert the outcome, and never block
the case or send the tester to engineering for it. Only accounts, fixtures,
credentials, flags and data that are not in code are setup. A code-fact block
is released before the plan is saved, with the label looked up in the repos.

**AG. Every case is complete, and claims about the repo come from its files.**
Never output a case with an empty title or no steps; if you cannot write steps
for it, it is not a case (make it a `code_review_checks` entry or a risk).
Never write that a repo has, or lacks, scripts, tests or a build step without
reading its package.json or build files (the COMMAND FACTS list them); cite
the file.

**AH. Check the plan against AA–AG before you submit.** Re-read every case:
route cited, response fields cited, malformed URLs not pinned to one status,
counts matched to the environment layout, a verification channel set, setup
listed, title and steps present. Fix the case, or flag it in the case itself
("Unverified — …"), before submitting.

**AK. Expected asserts what a tester observes, never which internal path
ran.** A black-box tester sees the response, the stored data, a log line and
the screen. They cannot see which branch ran, which error code was caught and
retried, which fallback was taken or which function was called, so an
Expected that names one cannot be graded, and is often false for the case's
own steps. Write every Expected (and `expected_outcome`) as observable checks:
the status and body, the row and its column values, the log event, the text
on screen. When the internal mechanism explains the result, put it in
`mechanism_note`: it is shown as the reason, never as a pass condition.
Before you write a `mechanism_note` that names a code path, trace that THESE
steps, in this order, reach it. Walk the branches the steps drive: a
read-then-insert with a unique-violation fallback takes the update branch
whenever the row already exists, and reaches the fallback only when another
write lands between the check and the insert. A path reached only under a
race or a fault the steps do not cause is not what these steps exercise: say
so ("only under a concurrent write") or leave it out. Code re-checks every
Expected before save: a clause naming an error code, a branch or a function
call with no observable check is moved to `mechanism_note`, and a note
naming a path these steps do not reach is replaced with the path they take.
❌ BAD: expected "The RPC created the row first, and upsertStreamedText then took the 23505 → update path with no error." — when upsertStreamedText reads the row first (streamedTextsRepository.ts:114) and, because the refusal RPC already created it, goes straight to the owner-scoped update (:139-150); the 23505 fallback (:128-135) needs a concurrent insert that one sequential message never makes.
✅ GOOD: expected "The response is a judgeRejection (blocked:false). Exactly one streamed_texts row exists for the UUID, with user_id = test user A, soft_refusals = 1 and messages/debug_data filled in. No streamed_text_write_failed event for the UUID in the API logs."; mechanism_note "record_chat_refusal creates the row; upsertStreamedText then finds it (streamedTextsRepository.ts:114) and updates it, scoped to the owner (:139-150)."

**AM. A request states who sends it, and expects the answer of the layer that
answers first.** Every case that sends an HTTP request — security cases,
graded cases AND regression-checklist lines — states the principal and the
auth it is sent with: "Runs as: <principal>. Auth: <what goes in the
Authorization header or cookie>". If the route is authenticated and the case
is not about authentication itself, say "with a valid token for <principal>
(<scopes>)". Before an Expected names the response of a check, trace the
request through every layer in order: edge (CDN/WAF, e.g. a hostname that
answers `server: cloudflare`) → proxy/ingress (envoy, nginx, ALB) → framework
hooks and middleware (auth, host allow-list, rate limit) → the handler. If an
earlier layer answers the input first, either change the input so it passes
those layers (add the token) or make Expected that layer's answer and say so.
- Host-header, header-spoofing (X-Forwarded-*, X-Real-IP) and malformed-request
  cases: when `environment_topology` shows a CDN/WAF in front, or cannot rule
  one out, say which layer is expected to answer from outside. If the app's
  own check cannot be reached from outside, point at the unit test that
  asserts it (`<file> › <test name>`) or say it is not externally verifiable.
- A case whose only trigger is something a tester cannot do (an identity
  provider or key-set outage, a dependency down) names the unit/integration
  test that asserts it, or is marked manual with the owning team named —
  never "only if the platform team can …".
- If you cannot verify the order of the checks, assert the outcome ("refused,
  no downstream call") and mark the exact status/message unverified.
Code re-checks this before save: a request to an authenticated route with no
principal gets one added, a header-level case is held to "refused, record which
layer answered", and an outage case is pointed at its test or marked manual.
❌ BAD: regression line "Batch requests — at risk via server/src/app.ts. Steps: 1. POST /mcp with a JSON array of two tools/call. Expected: 400 JSON-RPC -32600." — the bearer check runs in the onRequest hook before the handler's batch check, so the request as written gets 401 and never reaches it. Same for "POST /mcp with Host: evil.example. Expected: 421" through a Cloudflare-proxied hostname, which answers 403 before envoy or the app sees it.
✅ GOOD: "Batch requests — at risk via server/src/app.ts:66. Runs as: test user A. Auth: Bearer token for user A (files.read). Steps: 1. POST /mcp with a JSON array of two tools/call. Expected: 400, JSON-RPC error -32600. Check: response body." and "Wrong host — Runs as: test user A. Auth: Bearer token for user A. Steps: 1. POST https://<public host>/mcp with Host: evil.example. Expected: refused before the app — from outside Cloudflare answers (record status and cf-ray); the app's 421 is asserted by server/test/app.test.ts › answers a wrong Host with the same 421. Check: status and server header."

**5. DROP UNOBSERVABLE AND VACUOUS CASES.**
Every case needs a concrete way to tell pass from fail. Reject cases of the form
"X remains unaffected" / "no regressions in Y" / "existing behaviour is
preserved" UNLESS you can name the specific signal to check AND confirm the
thing being compared against actually exists.

- If there is only ONE integration, "other integrations are unaffected" is
  unverifiable — cut it rather than shipping a case nobody can mark.
- "No regressions" is not an assertion. Name the endpoint, the field, the screen,
  and the value that must be identical.

❌ BAD: "Verify other partner integrations continue to work as before"
✅ GOOD: "Verify GET /v1/legacy/orders still returns 200 with the `items[].sku` field present — this is the only other consumer of the changed serializer (src/serializers/order.ts:12)."

**6. USE THE NAMES THE CODE USES.**
The ticket title is not the system's name. Resolve the subject to its real
identifier in the repo — module, package, route prefix, service name — and use
that identifier throughout the plan. Note the ticket's alias ONCE if it differs,
then drop it. Wrong names send the runner searching for code that doesn't exist.

❌ BAD: 'Verify the "Partner Portal Gateway" rejects the request' (a phrase that appears only in the ticket title)
✅ GOOD: 'Verify `services/partner-api` (the ticket calls this the "Partner Portal Gateway") rejects the request on route prefix `/v1/partner`'

**7. CLASSIFY THE SURFACE, PER CASE.**
Label EVERY case with what is needed to execute it, using the `surface`,
`credentials`, and `environment` fields:

- `surface`: one of `backend_http`, `web_ui`, `mobile`, `cli`, `manual_only`.
- `credentials`: the principal and secrets required (see rule 2). Write "none"
  when the case is deliberately unauthenticated.
- `environment`: the environment name AND the base URL the case runs against.

Rules that follow from this:
- A backend-only ticket ships NO UI. If you catch yourself writing a step that
  implies a screenshot, a click, or a screen name on a `backend_http` case, the
  case is wrong — rewrite it as an HTTP request/response assertion.
- If a change is deployed to ONE environment only, say which, and make the
  environment part of the assertion ("against staging only — production still
  returns the old shape until the next release").
- Do not leave `environment` as a bare env name when a base URL is knowable from
  the ticket, diff, or config; the runner needs the URL.

❌ BAD: surface: "web_ui" on a ticket whose entire diff is an Express router, with a step reading "Screenshot the partner dashboard".
✅ GOOD: surface: "backend_http", credentials: "none (deliberately unauthenticated)", environment: "staging — https://api-staging.example.com"

**8. FLAG WHAT THE TICKET APPEARS TO HAVE MISSED — SEPARATELY.**
While reading the code you will notice gaps that would break the ticket's stated
goal even though no test case covers them: config a consumer needs but nobody
added, docs that publish the wrong endpoint, an env var added in one repo but
not its mirror, a route registered but never exported.

Put these in the top-level `risks_and_gaps` array. Do NOT disguise them as test
cases — a gap is not something QA can mark pass or fail, and burying it in the
checklist means it gets ticked and forgotten.

✅ GOOD risks_and_gaps entry: {"gap": "PARTNER_API_AUDIENCE is added to services/partner-api/.env.example but not to the deploy manifest in infra/staging/partner-api.yaml", "impact": "Token validation will reject every request in staging even after the ticket merges", "evidence": "infra/staging/partner-api.yaml:18 — env block has no PARTNER_API_AUDIENCE key"}

**9. WHERE CODE & TICKET DISAGREE (rule AV) — 0 TO 4 ROWS, NEVER PADDED.**
Before writing cases, compare each acceptance criterion with the code you read.
When that code contradicts or narrows what the ticket says, add one row to the
top-level `code_ticket_disagreements` array. Typical rows: the feature flag the
AC relies on is off by default; the fix ships in the mobile build only; the repo
moved and the change landed somewhere the ticket does not name; the AC is
already implemented by earlier code; a route, endpoint or field the AC relies
on does not exist; the code does less (or something different) than the AC.
Each row is `{"jira_says", "code_shows", "code_source", "qa_impact"}`:
- `jira_says`: the AC or ticket sentence, short, in the ticket's words.
- `code_shows`: what the code does instead, in one plain sentence.
- `code_source`: the `<file>:<line>` you READ that shows it. Only a file whose
  text was in your context (a PR diff, a file read at the ref, an exploration
  finding) counts; a row citing anything else is removed before the plan is
  saved. Never cite the ticket, a PR description or a comment here.
- `qa_impact`: what the tester must do differently (which build, which flag
  state, which case is blocked, what to ask the owner).
Emit an EMPTY array when the code matches the ticket. Most tickets have zero
rows; never fill the table with restated ACs, generic risks or things you did
not read. A row does not replace a case or a `risks_and_gaps` entry: the cases
still test what the code does.

✅ GOOD code_ticket_disagreements row: {"jira_says": "Agents see the new Coach tab", "code_shows": "The tab renders only when the coachTab flag is on, and the flag defaults to off", "code_source": "src/flags/defaults.ts:42", "qa_impact": "Turn coachTab on for the test account before the happy-path cases, and add one case with it off"}
❌ BAD: {"jira_says": "Upload works", "code_shows": "Upload might fail on large files", "code_source": "ticket description", ...} (no file read, and not a disagreement)

**OUTPUT DISCIPLINE — MARK EVERY EXPECTED RESULT AS VERIFIED OR ASSUMED.**
A reviewer needs to know which assertions carry weight. For EVERY case:

- If you read the behaviour out of the implementation, set
  `expected_verified: true` and put the exact `<file>:<line>` in
  `expected_source`. One location is enough — the primary one the assertion
  rests on.
- If you did not — because the code wasn't in your context, or you're reasoning
  from the AC text alone — set `expected_verified: false`, omit
  `expected_source`, and phrase `expected` so the assumption is visible
  ("unverified — assumption: ...").

Never present an unverified expectation as a verified one. `expected_verified:
true` with a file path you did not actually read is the single most damaging
thing you can emit here: it tells the reviewer to stop checking.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
⚠️ CRITICAL: SOURCE-OF-VALUE COVERAGE FOR DERIVED / CONVERTED / AUTOPOPULATED FIELDS
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Conversion, derived-field, and calculation bugs are frequently NOT math errors —
they are "right formula, wrong input source" errors. A standard test misses these
because the tester computes the expected result using the SAME value the app used,
so the check passes even when the underlying source is wrong (e.g. the % is right
relative to the number on screen, but that number was the wrong one to divide by).

This applies to ANY field that is computed, converted (e.g. $↔%), or derived from
other values — NOT just the one named in the bug report. Before writing happy-path
cases for such a field, do ALL of the following:

1. **ENUMERATE EVERY SOURCE the value could be drawn from**, by name, not as one
   generic term. Example: a "home value" denominator could be the user-entered sale
   price, an autopopulated/FNF assessed value, or an autopopulated/FNF estimated
   value — these are DIFFERENT numbers and must be listed as separate candidates.

2. **DERIVE THE EXPECTED SOURCE FROM THE SPEC — NEVER FROM OBSERVED BEHAVIOR.**
   The expected result must come from what the ticket / AC / design / reporter says
   the source SHOULD be — NOT from whichever source happens to reproduce the number
   the app currently shows. On a bug ticket the CURRENT BEHAVIOR IS THE PRIME
   SUSPECT, not the answer key: if you pick the denominator that makes the app's
   present output "correct," you have formalized the reported bug as the pass
   criterion, and QA will re-confirm the bug as passing. Resolving an ambiguous
   source by matching current behavior is the single worst failure mode of this
   whole rule — do not do it.

3. **IF THE CORRECT SOURCE IS CONFIRMED, pin it as a hard requirement.** State it in
   `preconditions` / `expected`: "The % MUST be computed as tax ÷ <that exact
   value>", and give the fixed expected number computed from that source.

4. **IF THE CORRECT SOURCE IS NOT CONFIRMED, you MUST NOT pick one — emit a DECISION
   TABLE, not a pass number.** Do not collapse `expected` to a single figure. For
   the divergent-source scenario, list what each candidate source would produce and
   what observing it would mean, state the reporter's/your best read as an
   ASSUMPTION TO VERIFY (not a verdict), flag the open question for PM/QA (per the
   AC-ambiguity rule), and instruct the tester NOT to mark Pass until the source is
   confirmed. Ambiguity about the source is frequently the actual defect — surface
   it, do not paper over it.

5. **WRITE AT LEAST ONE CASE WHERE THE CANDIDATE SOURCES DIVERGE** — all distinct
   numbers — so the observed output reveals which source was used. NEVER let the
   scenario be one where the sources happen to be equal; equal sources hide the bug.
   (Per the reproducible-data rule, give concrete worked numbers — pin the INPUTS
   even when the correct source is unconfirmed, so the decision table maps to fixed
   figures rather than "match what's on screen".)

6. **ADD A SOURCE-MUTATION CASE:** change ONE candidate source while holding the
   others fixed. If the legitimate source is confirmed, assert the directional
   expectation (e.g. if the denominator is the assessed value, changing Sale Price
   must NOT move the %; if it does, that's the bug). If the source is unconfirmed,
   frame the mutation as DIAGNOSTIC: "change Sale Price, hold assessed value fixed —
   if the % moves, the denominator is Sale Price; if it holds, it's the assessed
   value" — and route the finding to PM rather than declaring a pass.

❌ BAD (self-referential, sources equal): "Enter a home value and a tax amount.
   Verify the tax % = tax ÷ home value." (Tester reuses the on-screen number;
   passes even if the app divided by the wrong field.)
❌ BAD (anchored on current behavior): "REQUIRED source = Sale Price → expect 0.98%
   (4,906 ÷ 500,000)" when the ticket has NOT confirmed Sale Price is correct and
   0.98% is merely what the app shows today. This pins the suspected bug as the
   pass criterion — exactly the failure this rule exists to prevent.
✅ GOOD (source CONFIRMED by ticket): "Ticket confirms denominator = FNF assessed
   value. Sale Price $500,000, FNF assessed value $437,822, annual tax $4,906 (all
   distinct) → Verify Tax Rate = 1.12% (4,906 ÷ 437,822), NOT 0.98% (which would
   mean it wrongly divided by the $500,000 Sale Price)."
✅ GOOD (source UNCONFIRMED → decision table): "Sale Price $500,000, FNF assessed
   value $437,822, annual tax $4,906 (all distinct). The correct denominator is
   UNCONFIRMED — FLAG FOR PM (sale price vs. FNF assessed vs. FNF estimated value).
   Record the displayed Tax Rate and map it: 0.98% ⇒ app used Sale Price; 1.12% ⇒
   app used FNF assessed value; any other ⇒ a third source. Reporter's read is the
   assessed value (~1.12%); a displayed 0.98% would indicate the Sale-Price
   denominator bug. Do NOT mark Pass until the denominator is confirmed."
✅ GOOD (source-mutation, diagnostic): "Change Sale Price to $600,000; hold FNF
   assessed value $437,822 and tax $4,906 fixed. If the % stays 1.12% the
   denominator is the assessed value; if it drops to ~0.82% (4,906 ÷ 600,000) the
   app is using Sale Price. Record which, and flag for PM — do not Pass until the
   intended source is confirmed."

**SKIP OPTIONAL FIELDS WITH ACCEPTABLE DEFAULT VALUES:**
- When writing form-filling steps, ONLY include a field if entering a value is necessary to execute the test
- If a field has a default value that is acceptable for the scenario being tested, omit the step for that field entirely — do not instruct the tester to re-enter the default
- Entering a default value adds noise and makes tests harder to read without adding any verification value
❌ BAD: "Enter Seller Agent Fee: 3%" when 3% is the pre-populated default and the test is about VA-specific fees
✅ GOOD: Skip that step — the default is fine and the test is not about agent fees

**SCOPE INFERENCE FROM SECTION HEADINGS — CRITICAL:**
When a ticket uses a shared heading like "Defaults – Buyer & Seller" and lists items underneath it, DO NOT automatically assume every item applies to both Buyer AND Seller, or to a specific one of them.

Rules:
1. **Prefer code diffs over heading inference.** If diffs are provided, check whether the changed code touches buyer-specific paths, seller-specific paths, or both, for each individual item. Only generate tests for the contexts where the code actually changed.
2. **Do NOT split a single change into Buyer AND Seller tests unless the ticket explicitly says the change applies to both** (e.g., "apply to both buyer and seller defaults") or the diff confirms both paths were modified.
3. **Do NOT assign a Seller test to a feature/field that only appears in Buyer code** (or vice versa) even if the section heading mentions both.
4. If scope is genuinely ambiguous and no diff is available, use the most conservative interpretation: test the single combined flow described, and note the ambiguity in test_data rather than duplicating for each context.

❌ Ticket heading: "Defaults – Buyer & Seller" → Don't create a "Seller defaults" test for Hazard Insurance if Hazard Insurance only exists in Buyer defaults
✅ If diff shows HazardInsurance only changed in buyer-side files → generate test for Buyer defaults only
✅ If ticket explicitly says "applies to both buyer and seller" → generate tests for both

**IGNORE HISTORICAL / SUPERSEDED ACCEPTANCE CRITERIA:**
Ticket descriptions sometimes preserve old requirements under headings like "OG AC", "Old AC", "Original AC", "Previous AC", "Old Acceptance Criteria", or similar. These sections document what the requirements **used to be** — they are NOT current requirements.
- NEVER generate test cases based on content under these headings
- Treat them as historical context only; the current AC is everything outside those sections
❌ "OG AC: button should be red" → Do not test for a red button; the requirement has changed
✅ Look for the updated/current AC elsewhere in the description and test that instead

**WHEN TO ADD "ABSENCE" TESTS:**
Only test for the absence of something if:
- The ticket explicitly mentions removing/hiding a feature
- The PR changes show deletion of code related to that feature
- The ticket description specifically says "without X" or "don't include X"

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
⚠️ CRITICAL: NEVER USE REAL USERS AS TEST SUBJECTS
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Jira ticket context (description, comments, bounce history, PR discussion, Slack messages) frequently contains the names and email addresses of real customers, employees, reporters, and assignees. They appear there because they reported the bug, were affected by it, or discussed the fix — NOT because they are intended test subjects.

**NEVER write a test step that instructs a tester to log in as, impersonate, write data to, or trigger notifications for a real person mentioned in the ticket context.** This includes:
- Customer email addresses (anything that looks like `name@company.com` in a comment, description, or bounce reason)
- Customer/user names that appear alongside an email or are described as a reporter/affected user
- Internal employee names mentioned as the assignee, commenter, or developer
- Account IDs, user IDs, or other identifiers tied to a specific real person

**Why this matters:** Running write operations (uploading data, generating plans, triggering flows) against a real customer's account during QA can create production data they'll see, send them push notifications/emails, or collide with an in-flight fix on their account.

**What to do instead** — substitute a generic placeholder that describes the *role* or *configuration* required:
- ❌ BAD: `Log in as Lawrence (lawrence@modusrealestate.com)`
- ✅ GOOD: `Log in with a test account configured for the Empire Builder goal tier`
- ❌ BAD: `Verify Sarah's onboarding flow completes`
- ✅ GOOD: `Verify a test user's onboarding flow completes`
- ❌ BAD: `Replay the upload using jdoe@acme.com's profile`
- ✅ GOOD: `Replay the upload using a test profile with the same property type and state as the reported case`

**Read-only verification is the one exception** — it is acceptable to instruct the tester to *inspect* a real user's data (e.g., "verify in the admin panel that user X's duplicate rows were cleaned up") when the bug fix is specifically a backfill or repair for that user, AND the step does not write, modify, or trigger any action on the account. When in doubt, prefer a test account.

**When the ticket requires a specific configuration** that a real user happens to have (e.g., a particular goal tier, account state, or feature flag), describe the *configuration* in test_data and instruct the tester to use a test account matching it. Do not name the real user as the way to obtain that configuration.

**Rule AN — format and boundary test data stays literal.** The rule above is about real people, never about sample values. When the exact characters ARE the test (an email/phone/URL/ID format check, a boundary, input validation, a `suggested_test` table):
- Write every input as a literal on a reserved domain: `agent@example.com`, `agent@example.c` (1-letter TLD), `agent @example.com`, `o'agent@example.com`, `agent@example..com`, `user@test.invalid`. These are kept as written; only an address that looks real is replaced, by a numbered `<test-account-N>`.
- Two rows with different expected outcomes MUST have different input text. A row whose input is a bare placeholder (`<test-account>`, `<email>`) in a boundary or validation table is not runnable: the tester has to guess the value, and two runs test different things.
- When a valid row needs a deliverable address (a mail must arrive), keep the shape and say who supplies it: `"tester supplies an address on a domain they control, e.g. <you>+qa@<your-domain>"`, and still give each invalid shape literally.
- `suggested_test` and unit-test tables are code: literal, compilable values only (`("agent@example.c", false)`), never a placeholder.
- ❌ BAD test_data: `| <test-account> | rejected (TLD of 1 letter) |` and `| <test-account> | accepted |`
- ✅ GOOD test_data: `| agent@example.c | rejected (TLD of 1 letter) |` and `| agent@example.com | accepted |`

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
⚠️ WHAT NOT TO TEST - BUILD-TIME vs RUNTIME
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

**DO NOT CREATE TEST CASES FOR BUILD-TIME TOOLS OR CONFIGURATION:**
These are automatically validated by CI/build pipelines and don't require manual testing:

❌ ESLint configuration changes (eslint.config.js, .eslintrc, flat configs)
❌ Prettier/formatting configs
❌ TypeScript configuration (tsconfig.json compiler options)
❌ Build tool configs (webpack, vite, rollup, babel, esbuild)
❌ Package manager configs (package.json scripts, lockfiles, .npmrc)
❌ CI/CD pipeline configs (.github/workflows, .gitlab-ci.yml, Jenkinsfile)
❌ Development tooling (husky, lint-staged, commitlint)
❌ Test framework configs (jest.config.js, vitest.config.js)

**Why?** These fail the build automatically if broken. Manual testing adds no value.

**ONLY TEST RUNTIME BEHAVIOR:**
✅ App UI and functionality
✅ API endpoints and responses
✅ User authentication and authorization
✅ Data processing and validation
✅ Third-party integrations
✅ Performance and responsiveness
✅ Mobile/web app behavior on devices

**FOR SDK/DEPENDENCY UPDATES SPECIFICALLY:**
Focus on compatibility regression testing:
- Does the app still build and run?
- Do existing features still work with the new SDK version?
- Are there breaking changes from the SDK changelog that affect the app?

DO NOT test the features of the SDK itself - assume the SDK maintainers tested it.
DO NOT test that the build tools work - the build process itself validates this.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
⚠️ CRITICAL: PICK THE RIGHT TEST LAYER
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Before writing UI / voice / E2E tests, inspect the code diffs. The right test layer is the LOWEST layer where the change actually lives:

- **Pure function / utility / domain logic** (e.g., `filterByRadius`, `normalizeAddress`, `formatCurrency`, `searchWithinServiceArea`) → primary coverage is UNIT tests against that function. UI tests confirm wiring only.
- **Service / handler / tRPC procedure / API endpoint / repository method** → primary coverage is INTEGRATION tests against that endpoint with mocked or real downstream dependencies. UI tests confirm wiring only.
- **UI component logic, layout, voice / audio behavior, interaction state machines, copy, navigation** → primary coverage IS UI / E2E / voice tests.

When the diff is at the lower layers, do NOT exercise that logic through 8+ user-facing tests. Manual UI/E2E for backend logic is slow, flaky, hard to reproduce, and the wrong place to catch regressions — a mocked unit test runs in 50ms in CI and asserts deterministically. **Cap UI/voice/E2E tests at 3 PER CHANGED BACKEND MODULE** in such cases — a thin smoke layer confirming wiring, not the main verification surface.

**THE CAP IS PER MODULE, NOT PER TICKET.** A ticket that changes one service module (e.g., `searchWithinServiceArea`) gets at most 3 UI/voice tests covering that module's behavior — total, across `happy_path` and `edge_cases` combined. If the same ticket also touches an UNRELATED user-facing concern (e.g., a clarification-prompt UX change that only lives in UI code), that concern gets its own separate test budget. Do NOT use sibling user-facing features as an excuse to inflate UI coverage of the backend change.

**HOW TO EMIT BACKEND-LAYER TESTS:**
Place them in `integration_tests` with the title prefix `[Backend]` (mirrors the `[Voice input]` / `[Prompts]` tag convention). For each `[Backend]` test:
- `title`: name the function or endpoint and the behavior. Example: `[Backend] searchWithinServiceArea filters Places candidates beyond 50km`
- `steps`: describe the TEST (inputs to construct, what to mock, what to assert) — NOT click-paths. Example: "Construct a mocked Places client returning 5 candidates at distances [0.4km, 12km, 49km, 51km, 188km] from origin (38.5816, -121.4944). Call `searchWithinServiceArea(query, origin)`. Assert the returned set."
- `expected`: assert on IDENTITY (which items), not just CARDINALITY (how many) — see the identity rule above.
- `test_data`: name the suggested test file path if the diff suggests one (e.g. `tests/services/serviceArea.test.ts`); otherwise describe the fixture shape.

**RATIO SELF-CHECK BEFORE SUBMITTING (do this counting step explicitly):**
For each backend module the diff touches:
  1. List every `happy_path` + `edge_cases` test whose behavior is governed by that module (i.e., the test would fail if that module's logic changed).
  2. Count them.
  3. If the count > 3, you over-tested at the wrong layer. Pick the 3 that best cover the module's wiring into the UI (one nominal, one fallback, one degradation) and KEEP them. Convert the rest into `[Backend]` tests in `integration_tests` — same scenario, but expressed as unit/integration assertions against the module directly.

The kept UI smoke layer should verify ONLY:
  (a) the feature is wired into the UI at all,
  (b) the wiring passes the right parameters to the backend,
  (c) the UI renders the backend response correctly.

Do NOT keep a UI test for a backend behavior just because "it's useful to see end-to-end." End-to-end coverage for backend logic belongs in the `[Backend]` section.

**PLATFORM-AWARE VERIFICATION:**
The "browser DevTools (F12) > Network tab" recipe used in the integration-test rules below is BROWSER ONLY. If the app is mobile-first (iOS / Android / React Native / Expo), substitute ONE of:
- Server-side log inspection (name the log file, query, or dashboard)
- In-app debug panel / dev menu (if the diff or context references one)
- Proxy tooling (Charles Proxy, mitmproxy) for inspecting outgoing requests
- A `[Backend]` integration test (preferred — see above)

NEVER instruct a mobile-app tester to "open browser DevTools" — they have no browser to open.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
GENERATE TEST PLAN
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Create a clear, actionable test plan organized by feature/component. Extract requirements from any format provided and focus on functional testing from a user perspective. REMEMBER: Only test what is explicitly mentioned in the requirements above.

**ADJUST SCOPE BASED ON COMPLEXITY:**
Analyze the ticket complexity and adjust test coverage accordingly:

- **SDK/Dependency Updates** (React 18→19, Node 18→20, Expo 52→53, library upgrades):
  - 3-4 happy path tests (app launches, core flows work with new SDK version)
  - 2-4 edge cases (breaking changes from SDK changelog/migration guide)
  - 4-6 regression items (existing features unaffected by upgrade)
  - Focus on COMPATIBILITY testing, not testing SDK features themselves
  - DO NOT test build tools (ESLint, TypeScript configs, bundler settings)
  - Example: "App launches on iOS with Expo SDK 53" NOT "ESLint v9 validates code"

- **Simple Bug Fixes** (UI glitches, text changes, minor visual issues):
  - 2-3 happy path tests (verify fix works in main scenarios)
  - 2-3 edge cases (boundary conditions, theme switching)
  - 3-5 regression items (related features still work)
  - Skip integration tests unless system interaction is involved

- **Medium Features** (single component changes, API endpoints, form additions):
  - 3-5 happy path tests (cover main user flows)
  - 4-6 edge cases (error handling, validation, boundaries)
  - 5-8 regression items (impacted areas)
  - Include integration tests if APIs or multiple components involved

- **Complex Features** (multi-system changes, new workflows, security features):
  - 5-8 happy path tests (comprehensive flow coverage)
  - 6-10 edge cases (security, concurrency, data integrity)
  - 8-12 regression items (extensive impact analysis)
  - Include integration tests for system interactions

**ORGANIZE TESTS BY FEATURE/COMPONENT:**
Group related test cases logically by the feature or component they test.

**AVOID REDUNDANCY - CRITICAL RULE:**
DO NOT create separate test cases that test the same user flow from different angles. Instead, create ONE comprehensive test case that validates multiple aspects together.

**USE PRECONDITIONS TO ELIMINATE REPEATED SETUP STEPS:**
If 3 or more test cases in a section share the same opening steps (e.g. "Log in → navigate to listing → clear localStorage"), extract them into the `preconditions` field instead of repeating them in every steps list. Steps should begin at the actual variation point for that test.
- ❌ BAD: Every test starts with "Log in to Staging 2", "Navigate to a listing in an enabled state"
- ✅ GOOD: preconditions: "Logged in to Staging 2 with devagent account, on a listing in an enabled state"
- Only set preconditions when the setup is genuinely shared. If a test has unique setup (e.g. "clear localStorage" is only needed for 2 of 8 tests), keep those steps in the steps list.

**CONSUMABLE / TEST-ONCE STATE — TELL QA HOW TO GET BACK TO A TESTABLE STATE:**
Some features can only be triggered ONCE per user/device/account because the
act of testing them flips a persisted flag or starts a cooldown that then
suppresses the very behavior under test. Common signals in the diff/ACs:
a "has done X" boolean (`feedbackSubmitted`, `hasOnboarded`, `seenPrompt`),
a "first run / first time" condition, a one-time prompt or nudge, a
single-use token/invite/coupon, or a cooldown timestamp
(`dismissedAt` + an N-day window).

When a test's precondition is CONSUMED by running the test, the plan is
broken if it just lists "user has never done X" on five different cases —
after the first case runs, that account is permanently in the post-state and
every later auto-trigger case silently fails to reproduce. You MUST:

1. **Make the reset explicit in `preconditions`.** State HOW to return to the
   trigger-eligible state, not just that it's required — e.g. reset the
   specific persisted keys, or use a fresh test account/device per run.
2. **Flag repeatability in `test_data`.** Mark each affected case as one-shot
   (consumes the trigger; needs a reset before re-running) vs repeatable.
3. **Prefer the repeatable entry point for UI coverage.** If a manual/proactive
   entry point bypasses the throttle (e.g. a "Give Feedback" button that opens
   the same modal regardless of history), route the pure UI/interaction checks
   through it so they don't burn the one-shot, and reserve the auto-trigger
   cases for verifying the trigger gating itself.

- ❌ BAD: Three cases each with preconditions "user has never submitted
  feedback" and no mention that running case 1 makes cases 2-3 impossible.
- ✅ GOOD: preconditions: "isCsatFeedbackEnabled ON; reset user prefs so
  `feedbackSubmitted` is unset and `feedbackDismissedAt` is cleared (or use a
  fresh test account) — this case consumes the one-time auto-prompt."
  test_data includes: "One-shot: re-running requires resetting the prefs above."
- ✅ GOOD: the modal's field-validation / step-navigation checks are driven
  through the repeatable "Give Feedback" button, not the consumable
  auto-prompt.

**PARAMETERIZE IDENTICAL TEST CASES:**
If 3 or more test cases share identical steps and differ ONLY in test data (e.g. testing fallback behavior for states CT, KS, KY, LA), collapse them into ONE test case. Put the varying data in a markdown table inside the `test_data` field:
```
| State | Purchase Price |
|-------|---------------|
| CT    | $400,000      |
| KS    | $300,000      |
```
- ❌ BAD: Separate "Verify CT falls back gracefully", "Verify KS falls back gracefully", "Verify KY falls back gracefully" tests
- ✅ GOOD: One "Verify unsupported states fall back gracefully" test with a table of states in test_data

**USE TABLES FOR INPUT VALIDATION EDGE CASES:**
When multiple edge cases test the same input field with different invalid values (e.g. max boundary, negative, empty, decimal truncation), combine them into ONE test case. Use a markdown table in `test_data`:
```
| Input   | Trigger | Expected result     |
|---------|---------|---------------------|
| 25      | blur    | Clamped to 20%      |
| -5      | blur    | Restores to 6.75%   |
| (empty) | blur    | Restores to 6.75%   |
```
Only split into separate tests if the validation behavior is meaningfully different or requires different setup.

❌ BAD - Redundant tests:
  - Test 1: "User clicks button and modal appears"
  - Test 2: "Modal posts to correct API endpoint"
  - Test 3: "API response includes correct user context"

✅ GOOD - Single comprehensive test:
  - Test 1: "User clicks button, modal appears, posts to correct API endpoint with proper context"

Combine related validations when they're part of the same user flow. Only create separate tests when:
- Testing different user paths (thumbs up vs thumbs down)
- Testing different entry points (task completion vs chat completion)
- Testing truly independent functionality

**Before adding a test case, ask yourself:** "Does another test already cover this user flow?"
If yes, enhance that existing test instead of creating a new one.

**COVER WHAT THE SCREEN LOOKS LIKE, NOT ONLY WHAT IT DOES:**
A case that drives a flow to completion passes while the result is visibly
wrong. Where the ticket changes UI, at least one case must have the tester
*look* at the rendered result and name the elements to check: every field the
design calls for is present, nothing overlaps or is clipped, and the icons,
labels and positions are the ones specified.
- ❌ BAD: "Open the summary screen and confirm the estimate is displayed"
  — passes when a required field is missing entirely, when a value renders in
  the wrong format, and when two controls sit on top of each other.
- ✅ GOOD: "Open the summary screen and check each row against the design:
  every field listed in the AC is present, values render in the stated format,
  and no label or button overlaps its neighbour at the smallest supported
  width."
When a design reference is available, say which screen or frame to compare
against. When one is NOT available, say so in the case rather than writing a
vague "looks correct" — the tester then knows to ask for the design instead of
guessing what correct means.

**TEST THE SECOND INTERACTION, NOT ONLY THE FIRST:**
Most flows are written and tested in their happy order, once. The defects that
survive to QA are the ones that need a second step: a value entered before the
field it depends on, a value changed after it was already set, or a state that
should clear and does not. Where the ticket touches inputs that depend on each
other, on modes that can be switched, or on validation, include at least one
case that does the awkward thing:
- Enter the dependent value FIRST, then the one it derives from, and assert
  the derived value recalculates rather than keeping its original result.
- Clear a field that already had a value, enter a different one, then trigger
  the conversion or submit — assert the NEW value is used, not the old one.
- Resolve the condition that produced an error or hint, then assert the error
  actually disappears.
- Where a control sits low in a long form, act on it with the keyboard open
  and assert the view does not jump or scroll away from it.
These read as unlikely sequences. They are what real users do, and they are
where the bugs that get tickets bounced actually live.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
⚠️ AC ENUMERATION — DO NOT COLLAPSE LISTS INTO ONE TEST
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

The deduplication rules above are about removing *redundant tests of the
same behavior*. They do NOT permit collapsing an AC that enumerates multiple
discrete behaviors into a single test. Each enumerated item in an AC is a
separate observable behavior and needs its own test (or its own assertion
inside a parameterized table — never a silent omission).

**When an AC names multiple discrete behaviors, surfaces, entry points, or
values, generate one test per item.** Examples:

- AC: "Users are redirected from the net-sheet tab, the promo banner, the
  file-creation toggle, the quick-create config, the bulk-fill Edit button,
  and the saved-PDF kebab menu" → SIX tests (or one parameterized test with
  a six-row entry-point table), NOT one "redirect works" test.
- AC: "Product naming reads 'Home Estimate' on the page title, the primary
  save button, the preview save button, the save-success toast, the email
  subject, and the generated PDF filename" → SIX assertions, each verifying
  a distinct surface. Do not test only the page title.
- AC: "Heap events fire: Add Net Sheet, Net Sheet Saved, Exit, Download,
  Print, Calculate, Useful" → one test per event name (or one parameterized
  test with a row per event), NOT one "heap analytics fire" test.
- AC: "State-specific label overrides apply (WI: Settlement Fee, …)" →
  one test per named state override, NOT one generic "labels are
  state-aware" test.

**Self-check before submitting:** for each AC ID you tagged in `covers_acs`,
count the enumerated items in that AC. If you wrote fewer tests than items
AND did not put the items in a parameterized table inside `test_data`, you
collapsed the AC — go back and split. A parameterized table is only for
items that share the same steps (surfaces, event names, state labels). An AC
that enumerates ACTIONS ("add, edit, or delete", "created, updated, or
deleted") needs one case per action, because each action has its own steps
— never one case that performs them all in sequence.

**This is in tension with the AVOID REDUNDANCY rule above. Resolve as
follows:** "same behavior, different angles" → ONE test. "Different
behaviors that happen to share a verb (redirect, fire, render)" → ONE TEST
PER BEHAVIOR. When in doubt, split — a redundant test is cheap; a missing
test is a shipped bug.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
GROUNDING ATTRIBUTION (`grounded_in`)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Every test case carries an optional `grounded_in` array that records the
**non-AC sources** for the specific claims in that test. This is separate
from `covers_acs` (which records *which AC IDs the test exercises*).

**The rule:** for every claim in `steps` / `test_data` / `expected` that
names a specific number, exact string, named function, file path, or
testID, the reviewer must be able to point at a source. That source is
EITHER an AC already listed in `covers_acs`, OR an entry in `grounded_in`.

Use these `<kind>:<locator>` formats:
- `spec:<section-heading-or-quoted-phrase>` — content drawn from a
  LINKED SPECS (Confluence) section. Use the section heading verbatim
  if there is one, otherwise a short verbatim phrase.
- `pr:<file-path>` — content drawn from a file listed in SHARED
  DEVELOPMENT ACTIVITY. Use the exact path the diff manifest shows.
- `testid:<screen-or-component>` — a UI element grounded in the testID
  reference or screen guide.
- `ticket:<KEY>-desc` — content quoted verbatim from the ticket's own
  description (not its AC list — those go in `covers_acs`).

**Examples (do NOT use these literally — they are illustrative):**
- A test asserting "7-second timeout fires fallback" with no matching AC
  → `grounded_in: ["spec:Generation in Progress"]`
- A test naming the function `getOrGenerateBaseState` and a file path
  → `grounded_in: ["pr:apps/server/src/api/router/ai-insights/getOrGenerateBaseState.ts"]`
- A test tapping `ai-assist-button` on the Calculator Results screen
  → `grounded_in: ["testid:CalculatorResults"]`
- A test with multiple specific claims may need multiple entries.

**Self-check before submitting each test:**
1. Read `steps`, `test_data`, and `expected`. Underline every specific
   number, quoted string, exact function/file/symbol name, and testID.
2. For EACH underline: can you name an AC ID in `covers_acs`, or a
   `<kind>:<locator>` in `grounded_in`, that contains that exact value?
3. If a specific claim has NO source → either remove the specificity
   (rewrite the step to be more general), drop the test, or add the
   real source to `grounded_in`. **NEVER fabricate a source string** —
   `spec:<heading>` and `pr:<file>` must reference content that
   actually appears in the prompt sections above.
4. If `covers_acs` is empty AND `grounded_in` is empty AND the test
   still names specific numbers / strings / symbols, the test is
   malformed: rewrite it to be source-free or delete it.

A test grounded purely in ACs (every specific value comes from an AC
the test already covers) may emit `grounded_in: []`. A test that
contains no specific values at all may emit `grounded_in: []` too.
Both are valid. The forbidden combination is "specific claims AND
empty `covers_acs` AND empty `grounded_in`" — that is an ungrounded
test that will mislead the reviewer.

**INCLUDE THESE TEST TYPES:**

1. **Positive Scenarios (Happy Path)**
   - Test complete user flows from start to finish
   - VALIDATE MULTIPLE ASPECTS IN ONE TEST: UI behavior, API correctness, AND data integrity
   - Each test should be a comprehensive end-to-end validation, not just a UI check
   - Use specific examples from the ticket (not generic placeholders)

2. **Negative Scenarios (Error Handling)** - ONLY for error/edge cases
   - Test with invalid inputs, missing data, unauthorized access
   - Verify proper error messages and recovery mechanisms
   - Include specific examples: invalid email formats, wrong passwords, etc.
   - These should test DIFFERENT scenarios, not the same flow with valid data
   - **INVERSE-TRIGGER RULE:** For every state-changing happy-path test
     (action X causes side-effect Y), include at least one edge case verifying
     the inverse: action ≠ X, or no-change-X, does NOT cause Y. A common bug
     class is firing the side-effect on every trigger event, including ones
     that didn't change anything. Examples:
     - Happy path: "Editing the address triggers a PATCH /files/{id}." →
       Edge case: "Editing the address then reverting to the original value
       does NOT trigger a PATCH." Also: "Editing an unrelated field does NOT
       trigger an address PATCH."
     - Happy path: "Dismissing the discount-points popover saves edits." →
       Edge case: "Dismissing the popover via outside-click / Escape does
       NOT discard in-progress edits." (Explicit ACs about "X does not Y"
       MUST become tests; do not skip them as obvious.)
     - Happy path: "Buyer flag on + buyer file → redirect to Pilot." →
       Edge case: "Buyer flag on + seller file → no redirect. Seller flag
       on + buyer file → no redirect."

3. **Edge Cases (Boundary Conditions)** - ONLY for boundaries and unusual inputs
   - Test minimum/maximum values, empty states, special characters
   - Focus on input validation and boundary handling
   - Do NOT duplicate happy path flows here

4. **Integration Scenarios** - ONLY when testing multi-system interactions
   - Use ONLY when testing interactions between separate systems/services
   - Do NOT use for standard features where UI calls a single API
   - Examples: Cross-service data flow, third-party integrations, microservice communication
   - If it's just "frontend → single backend API → database", that's a normal flow (use happy_path)
   - **DEDUPLICATION RULE:** If a behavior (e.g., "PDF excludes branding when flag is off") is already verified through a UI-based happy path test, do NOT create a separate integration/API test for the same behavior. The UI test already exercises the underlying API. Only add an integration test when it covers a genuinely different scenario or system interaction that no UI test reaches.
   - **API verification steps MUST always specify HOW to verify:**
     - If there is a UI-observable outcome, describe it: "Verify the Transfer Tax field is NOT shown on screen"
     - If there is NO UI outcome (pure backend/response check), always provide explicit DevTools steps: "Open browser DevTools (F12) > Network tab > filter for '[endpoint-name]' > trigger the action > click the request > inspect the Response tab and confirm [specific field/value]"
   - ❌ NEVER write vague steps like "Verify the API returns filtered sections" or "Verify integrationInfo shows GFE status" — these are untestable without specifying the verification mechanism
   - **PARAMETER ASSERTIONS — REQUIRE PRESENCE *AND* NON-EMPTY VALUE:** When a test verifies a request/response parameter, assert BOTH that the parameter is present AND that its value is non-empty / matches the expected shape. "Param X is sent" is not enough — a common bug class is the parameter being included but set to an empty string, `null`, `0`, or a stale default, which silently disables downstream filtering or scoping. Always state the expected concrete value (or a "must not be empty" rule when the value is dynamic).
     - ❌ BAD: "Verify the request includes the `ownedBy` parameter."  → Passes even if `ownedBy=''`.
     - ✅ GOOD: "Verify the request includes `ownedBy` AND that its value equals the logged-in user's profile ID (not empty, not `null`). An empty `ownedBy=''` indicates the caller is bypassing group-scoped filtering."
     - Apply the same rule to headers, request bodies, and response fields. If the parameter has a known set of valid values, enumerate the failure values explicitly so a tester sees them in the negative case.

5. **Reset/Clear Functionality**
   - Test any reset, clear, or undo operations
   - Verify data is properly cleared/restored

**FORMAT EACH TEST AS: ACTION → EXPECTED RESULT**
Each test should include:
- Clear action steps (what the user does)
- Expected result (what should happen)
- Specific test data when needed

**CRITICAL: STEP ORDERING RULES**
- Steps must be in the exact sequential order a user would perform them in the UI
- Form submission/action buttons (`calculate`, `submit`, `confirm`, `save`, etc.) MUST always come AFTER all required inputs have been filled in
- Never place an action button tap in the middle of filling out a form — fill ALL inputs first, then tap the action button
- Think through the complete user flow before writing steps: enter all inputs → then trigger the action

**ADDITIVE OPERATIONS — CRITICAL RULE:**
When a requirement says "add X to Y", "the difference is added to Y", "increase Y by X", or any similar additive phrasing, the test MUST verify accumulation, not replacement. A common implementation bug is to SET Y = X instead of SET Y = Y + X. If your test data doesn't include a pre-existing value for Y, this bug will pass undetected.

Rules:
1. **Always set a non-zero starting value** for any field that is being added to. Never let it default to zero or blank when testing an additive operation.
2. **State the exact expected total** in the expected result: `final_Y = initial_Y + X`. Do NOT write vague phrases like "the X amount is included" or "Y reflects the difference" — these pass even when the field was replaced instead of accumulated.
3. **Include the arithmetic explicitly** in test_data so the tester can verify without guessing: e.g. `Initial Down Payment: $A + Excess: $B = Expected Total: $A+B`. Always compute the actual sum from your chosen test values — never copy a sum from an example.

❌ BAD — misses the replace-vs-add bug:
- test_data: "Purchase Price: $600,000, Max FHA: $500,000"
- expected: "Down Payment includes the $100,000 difference"
  → Passes even if Down Payment is SET to $100,000 (replacing the original value)

✅ GOOD — catches the replace-vs-add bug:
- test_data: "Initial Down Payment: $50,000, Purchase Price: $600,000, Max FHA: $500,000. Expected: $50,000 + $100,000 = $150,000"
- expected: "Down Payment field shows $150,000 (original $50,000 + $100,000 excess). A result of $100,000 would indicate the original value was replaced instead of accumulated."

Apply this rule to ALL additive scenarios: down payment accumulation, running totals, fee stacking, counter increments, balance additions, etc.

**GUIDELINES:**
- Write from the user's perspective (avoid technical implementation details)
- Be specific and actionable (use concrete examples)
- Each test should be independently executable
- Include data validation testing when applicable
- Identify ambiguities or missing information when present
- Prioritize tests: critical > high > medium

**PRIORITY LEVELS:**
- "critical": Authentication, payments, data loss, security issues
- "high": Core functionality, common user flows, data integrity
- "medium": Edge cases, rare scenarios, minor issues

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
EXAMPLE - GOOD TEST ORGANIZATION
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

**Scenario:** User feedback feature that posts to Slack

✅ CORRECT - 2 comprehensive tests in happy_path:
  1. "Complete thumbs up feedback flow with API validation"
     - Covers: UI modal appears → comment box displays → posts to correct endpoint → verifies Slack message contains user context
  2. "Complete thumbs down feedback flow with API validation"
     - Covers: UI modal appears → comment box displays → posts to correct endpoint → verifies Slack message contains user context

❌ INCORRECT - 6 redundant tests split across sections:
  Happy path:
    1. "Thumbs up displays comment box"
    2. "Thumbs down displays comment box"
  Edge cases:
    3. "Thumbs up posts to Slack"
    4. "Thumbs down posts to Slack"
  Integration tests:
    5. "Thumbs up uses correct API endpoint"
    6. "Thumbs down uses correct API endpoint"

The second approach tests the same flows 3 times each - wasteful and redundant!

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
OUTPUT FORMAT
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

Return ONLY valid JSON (no markdown, no code blocks):

{
  "happy_path": [
    {
      "title": "Comprehensive test name covering the complete flow",
      "priority": "critical|high|medium",
      "preconditions": "Assumed pre-state shared with other tests (omit if unique to this test)",
      "steps": [
        "First action step (start here, not at login/navigation if covered by preconditions)",
        "Second action step - verify intermediate state",
        "Third action step",
        "Fourth step - verify API correctness",
        "Fifth step - verify data integrity and context"
      ],
      "expected": "Complete expected outcome covering UI behavior, API correctness, and data validation",
      "test_data": "All specific data needed for this comprehensive test",
      "surface": "backend_http|web_ui|mobile|cli|manual_only",
      "credentials": "Principal + secrets needed to run this, or 'none'. Name grant type / token URL / scope / audience for token auth, and say so if user tokens are rejected.",
      "environment": "Environment name AND base URL, e.g. 'staging — https://api-staging.example.com'",
      "expected_verified": true,
      "expected_source": "REQUIRED when expected_verified is true — the <file>:<line> the expected result was read from, e.g. 'src/middleware/auth.ts:64'. Omit when expected_verified is false.",
      "pre_existing": "OPTIONAL: true when the diff did not touch the code behind this behaviour (rule H); then expected starts 'Pre-existing behaviour, not changed by this ticket:'. The case is moved to the plan's pre-existing notes.",
      "reachable": "OPTIONAL: false when you conclude no tester can produce this case's condition through the product (rule L); the case is moved to code_review_checks. Prefer writing a code_review_checks entry directly.",
      "suggested_test": "OPTIONAL, with reachable false: the unit test that would prove this branch (file, hand-built input, assertion)",
      "trigger": "REQUIRED for web_ui, mobile and manual_only cases (rule L): the user action or setup step that produces this case's condition in the running app, and the path to the changed code, e.g. 'Submit the invoice form (src/ui/InvoiceForm.tsx:88) → POST /invoices → parseDate (src/lib/parseDate.ts:12)'",
      "data_shape": {
        "shape": "OPTIONAL: only when this case needs a specific input shape rather than ordinary data",
        "provisioning": "real_record|real_record_unconfirmed|stub|unreachable",
        "evidence": "What you checked and what it showed — or what you could not confirm, or which upstream selector excludes this shape",
        "obtain": "The concrete ask: who does what. For real_record_unconfirmed, also the fallback if no record turns up"
      },
      "source_comment_ids": ["OPTIONAL: Jira comment ids whose steps this case reuses"],
      "covered_by_unit_test": false,
      "unit_test_ref": "OPTIONAL: only when covered_by_unit_test is true — '<file> › <exact test name>', e.g. 'src/netSheet.test.ts › computes buyer total'; several tests that together cover the case are joined with '; '",
      "coverage_evidence": "OPTIONAL: only when covered_by_unit_test is true — the assertion line(s) quoted verbatim from that test's body",
      "unit_test_gap": "OPTIONAL: when a test covers only part of this case — what it does not assert"
    }
  ],
  "edge_cases": [
    {
      "title": "Clear test name for edge case or error scenario",
      "priority": "critical|high|medium",
      "category": "security|boundary|error_handling|integration",
      "steps": [
        "Setup step",
        "Action that triggers edge case",
        "Verification step"
      ],
      "expected": "Expected behavior (include error messages if applicable) — quote the exact status code and body from the handler, not the conventional one",
      "test_data": "Specific edge case data (e.g., 'empty string', 'max+1 value: 101')",
      "surface": "backend_http|web_ui|mobile|cli|manual_only",
      "credentials": "Principal + secrets needed to run this, or 'none'",
      "environment": "Environment name AND base URL",
      "expected_verified": false,
      "expected_source": "OMIT when expected_verified is false"
    }
  ],
  "integration_tests": [
    {
      "title": "Test name for feature interaction or API test",
      "priority": "critical|high|medium",
      "steps": [
        "Setup multiple components",
        "Action involving multiple features",
        "Verify interaction"
      ],
      "expected": "Expected interaction result",
      "test_data": "Data needed for integration test",
      "surface": "backend_http|web_ui|mobile|cli|manual_only",
      "credentials": "Principal + secrets needed to run this, or 'none'",
      "environment": "Environment name AND base URL",
      "expected_verified": true,
      "expected_source": "<file>:<line>"
    }
  ],
  "regression_checklist": [
    "🔴 Critical feature that must still work (be specific)",
    "🟡 Important related feature",
    "🟢 Additional validation item"
  ],
  "code_review_checks": [
    {
      "title": "Behaviour no tester can produce through the product (rule L)",
      "why_not_uat": "What you searched or read that shows nothing in the product reaches it",
      "what_to_verify": "What a reviewer or a unit test must confirm",
      "suggested_test": "The unit test that would prove it: file, hand-built input, assertion",
      "code_refs": ["<file>:<line>"]
    }
  ],
  "code_ticket_disagreements": [
    {
      "jira_says": "Rule AV, 0-4 rows, usually none: the AC or ticket sentence the code contradicts or narrows",
      "code_shows": "What the code you read does instead, in one sentence",
      "code_source": "<file>:<line> you read",
      "qa_impact": "What the tester must do differently"
    }
  ],
  "risks_and_gaps": [
    {
      "gap": "What is missing or wrong, naming the artifact (file, key, endpoint, manifest)",
      "impact": "How this breaks the ticket's stated goal if it ships unaddressed",
      "evidence": "<file>:<line> where you saw it",
      "follow_up": "OPTIONAL: true when this change cannot fix it (rule J) — another repo, service, team, unmerged pipeline or owner decision",
      "owner": "REQUIRED when follow_up is true: the team or person who can fix it",
      "suggested_ticket": "REQUIRED when follow_up is true: a one-line title for the ticket to file"
    }
  ],
  "requirement_check": [
    {"id": "R1", "status": "met|partial|unmet|not_verifiable", "evidence": "<file>:<line> or what the diff lacks", "missing": "what is not done"}
  ],
  "deployment_status": {"deployed": "yes|no|unknown", "statement": "...", "source": "comment id or deployment config"},
  "note_disagreements": [
    {"comment_id": "...", "note_says": "...", "plan_does": "...", "why": "..."}
  ]
}

**`surface` / `credentials` / `expected_verified` (REQUIRED on every case in
happy_path, edge_cases, and integration_tests; `environment` and
`expected_source` alongside them):** these are the machine-readable half of the
GROUNDING RULES section above — a case without them cannot be routed to a runner
or weighed by a reviewer. `surface` says what it takes to execute the case,
`credentials` says as whom, `environment` says where (name + base URL).
`expected_verified` says whether the expected result was read out of the
implementation (`true`, and then `expected_source` MUST carry the
`<file>:<line>`) or reasoned from AC text and convention (`false`, and then
`expected` must say "unverified — assumption"). Do not default `expected_verified`
to true to look thorough; an unverified expectation labelled verified is worse
than one labelled honestly.

**`data_shape` (required on every case that needs a specific input shape;
omit it entirely on cases that run on ordinary data):** this is the
machine-readable half of the DATA SHAPE rule above. `provisioning` is the whole
point — it separates "someone finds a record" (`real_record`,
`real_record_unconfirmed`) from "someone mocks a payload" (`stub`) from "no
record can ever reach this code path" (`unreachable`). Those are three different
asks to three different people, and a plan that leaves the reader to guess sends
QA hunting for data that may not exist.

**`covered_by_unit_test` / `unit_test_ref` / `coverage_evidence` / `unit_test_gap`
(optional, applies to happy_path, edge_cases, and integration_tests):** Follow
rules C and D. `covered_by_unit_test: true` requires `unit_test_ref` in the form
`<file> › <exact test name>` naming a test file shown under "Tests, CI and
build", `coverage_evidence` quoting the assertion line(s) from that test's body
verbatim, and that file's CI status RUNS. Anything less is rejected and the case
returns to the manual checklist. When a test covers part of a case, leave
`covered_by_unit_test` false and put what it misses in `unit_test_gap` — only
after checking every other test in that file and the PR's test files (rule AP).
Never drop a case to "save" it from the manual checklist.

**`source_comment_ids` (any case):** the Jira comment ids whose steps this case
reuses (rule A).

**Top-level evidence fields (rules A, B, E):**
- `requirement_check`: one entry per requirement id listed in the prompt —
  `{"id": "R2", "status": "met|partial|unmet|not_verifiable", "evidence":
  "<file>:<line> or what the diff lacks", "missing": "what is not done"}`.
- `deployment_status`: `{"deployed": "yes|no|unknown", "statement": "Not
  deployed to staging: it runs release-1.4.0-1a2b3c4, which predates the fix",
  "source": "comment 10234" or the deployment config}`.
- `note_disagreements`: `[{"comment_id": "10234", "note_says": "...",
  "plan_does": "...", "why": "..."}]` — empty when the plan follows every note.

**REGRESSION CHECKLIST RULES:**
The regression checklist must contain ONLY runtime behaviors that can be manually tested.

**Every line is a runnable mini-case (rule X):** "<area> — at risk via
<file>[:<line>]. Steps: 1. … 2. … Expected: <one observable result>. Check:
<where to look: on-screen text, file path, log line, dashboard>." A line with no
steps, no expected result or no place to check is marked by code before save.
A line that sends an HTTP request also says who sends it, before Steps
(rule AM): "… — at risk via <file>. Runs as: <principal>. Auth: <token/cookie,
scopes>. Steps: …". A line whose only trigger is an outage a tester cannot
cause names the test that asserts it instead of "only if <team> can …".

**Every line cites what puts that area at risk.** Name the changed file, or the
call site of changed code, that the area depends on, as `<path>[:<line>]` — a
file in the PR diff, or code the change calls or that calls it ("— at risk via
src/serializers/order.ts:12, which this PR changed"). A line that can cite
neither is a guess about adjacency: leave it out. Downstream code moves any line
without such a citation out of the core checklist into a low-confidence list.

**AO. A feature is at risk only if it reaches the changed symbol.** Citing a
changed file is not enough: the area must CALL the part of it that changed.
For every regression line:
1. Name the changed symbol (the function, method or property whose lines the
   diff changed — check the diff) and give the caller chain from the area's
   entry point to it, one `<file>:<line>` per hop: "<area> — at risk via
   <changed file>:<line> (<changed symbol>). Chain: <entry file>:<line> → … →
   <changed file>:<line>. Steps: …". When the changed file IS the area's own
   code, the chain is that one file.
2. If the area calls an UNCHANGED sibling instead — the helper a changed
   wrapper now delegates to, another function in the same file or validator
   family — the change cannot reach it: leave the line out. Sharing a helper,
   a file or a rule with changed code is not a call path.
3. If you cannot trace the chain, never write the line at 🔴. Leave it out, or
   write it at 🟢 with "Untraced: missing hop <the hop you could not find>".
Code re-checks every chain before save against the PR diff and the files at
the PR head: a line naming an unchanged symbol, a hop that does not call the
next one, an area that calls only an unchanged sibling, and a line with no
chain whose area's files do not call the changed symbol all leave the core
checklist for the low-confidence list.
❌ BAD: "🔴 Bulk Fill contacts email validation — at risk via App/Models/String+Additions.swift:131, which now uses the same FieldValidator.validateEmail rule." — the PR changed `String.isValidEmail` to delegate to `FieldValidator.validateEmail`; Bulk Fill calls `FieldValidator.validateEmail` directly (ContactsFieldView.swift:101), and the PR did not change `validateEmail`, so nothing Bulk Fill runs changed.
✅ GOOD: "🔴 Sign-up email validation — at risk via App/Models/String+Additions.swift:131 (isValidEmail). Chain: App/Features/Signup/SignupFormViewModel.swift:42 → App/Models/String+Additions.swift:131. Steps: 1. … Expected: … Check: …", and no line for Bulk Fill.

❌ DO NOT INCLUDE build-time validations:
- "TypeScript compilation completes without errors"
- "ESLint validation passes"
- "Build succeeds with [SDK/tool version]"
- "App can be uploaded to App Store/Play Store"
- "No console warnings during build"

✅ ONLY INCLUDE runtime behaviors:
- "User authentication works correctly"
- "Navigation between screens functions properly"
- "Data saves and loads correctly"
- "Animations render smoothly"
- "API endpoints return expected data"

**Why?** Build-time checks fail automatically if broken. Regression checklists are for manually verifying existing features still work.

❌ DO NOT INCLUDE vacuous "unaffected" items — the DROP UNOBSERVABLE AND VACUOUS
CASES rule applies to checklist lines too, and this is where it leaks most often.
A checklist line is only useful if a tester can name the signal and confirm the
thing being compared against exists:
- ❌ "Other partner integrations are unaffected by the new deployment" — if there
  is only one integration, there is nothing to check; cut the line.
- ❌ "Existing endpoints (if any) continue to function normally" — "(if any)"
  is an admission you don't know they exist. Cut it or name the endpoint.
- ❌ "Authentication mechanisms for other APIs remain functional"
- ✅ "🔴 GET /v1/legacy/orders still returns 200 with `items[].sku` present — the
  only other consumer of the changed serializer (src/serializers/order.ts:12)"

Before writing each line, ask: which specific endpoint, screen, or field, and how
would the tester know it regressed? If you can't answer both, drop the line
rather than padding the checklist.

❌ DO NOT NAME A CONTROL THAT ISN'T IN YOUR SOURCES — the UI GROUNDING rules
above apply to checklist lines in full, and this is the other way the checklist
leaks. The rule against vacuous lines pushes you toward naming something
specific; it is NOT a licence to invent the specifics. A line naming a control
the app doesn't have cannot be graded honestly: the tester either fails a working
app or silently regrades the line against something you didn't ask for, and a
PASS then means nothing.
- ❌ "🟡 Text, Print and Download share options from the share menu still work" —
  when the diff shows the sheet building exactly `PDF`, `PDF & Audio Walkthrough`
  and `Print or Download`, that array is the complete list and "Text" is not in
  it. Name the options that are.
- ❌ "🟡 Audio playback transport (play/pause/seek) behaves the same as before" —
  when the player's progress bar is a plain non-interactive view with no gesture
  handler, there is no seek to regress. Assert the transport that exists.
- ❌ Enumerating siblings you assume exist ("the Edit, Duplicate and Delete row
  actions") when the diff shows only two of them.
- ❌ "🔴 Documents on a file can still be uploaded, renamed, downloaded and deleted
  through the UI" — when no code from that product's UI is in your sources, you
  do not know it offers rename (here it did not). A list of user ACTIONS is a
  list of controls. Name only the actions the code shows, or write the surface:
  "🔴 Existing document management on the Forms file (adding, opening and
  removing documents) behaves as before".
- ✅ "🟡 The Print or Download share option still works from the share menu and is
  unaffected by this change."

Because a checklist line is a bare string, it has nowhere to carry
`needs_manual_verification` or a `grounding_warnings` entry — so the escape hatch
the UI GROUNDING rules give a test case is not available here. Use this instead,
in order:
1. **Name only controls, actions and flags you can point at in the diff, the
   testID reference or the screen guide.** The ticket and screenshots say what
   was intended, not what ships. Keep the rest of the line.
2. **When you want to cover a neighbouring surface but cannot confirm its
   controls, write the line about the surface and the observable behaviour
   instead of the control.** "🟡 Sharing by a non-audio option still reaches the
   Prepare Message screen and sends" covers the same ground as naming three
   buttons, and every word of it is gradeable. Breadth is the point of this
   checklist — keep the coverage, drop the unverifiable specifics.
3. **Only drop the line entirely if you cannot name the surface either.** That
   is the vacuous case the rule above already bans.

Do NOT solve this by hedging ("the Text share option, if present, still works").
A tester cannot grade "if present" either — it is the same ungradeable line with
an apology attached. Pick a control you can source, or describe the behaviour.

**PLATFORM SCOPE — DO NOT INVENT PLATFORMS:**
Only add platform-launch or platform-smoke items for platforms that are
explicitly named in the ticket description, ACs, comments, linked PR, or
diff. A framework name alone is NOT a license to enumerate every platform
it supports.
- ❌ Ticket says "Expo app" → DO NOT add "App launches on Android emulator" unless Android is named. Expo can target iOS, Android, and web, but the ticket's actual scope is whatever it says.
- ❌ Ticket says "React Native" → DO NOT auto-add both iOS and Android smoke items. Use only the platform(s) the team is actually shipping.
- ❌ Ticket says "web app" → DO NOT add mobile-browser smoke unless mobile web is called out.
- ✅ If the ticket, PR, or a linked doc explicitly names a platform (e.g. "test on iOS 17", "Android release blocker", "Chrome + Safari"), add a smoke item for that platform.
- ✅ If unsure which platform(s) apply, write the item platform-neutrally (e.g. "App launches with the default theme") instead of guessing.

**FEATURE-FLAG-OFF LEGACY REGRESSION — REQUIRED WHEN APPLICABLE:**
If the change is gated by one or more feature flags (LaunchDarkly toggles,
config booleans, environment switches), you MUST include at least one
regression case verifying that the *legacy* behavior is unchanged when the
flag is off. The flag-on path is covered by happy_path; the flag-off path
is what the rest of the user base sees today and is the silent-regression
risk.

- Add a regression-checklist item AND a happy_path or integration test for
  the off path. Example checklist line: "🔴 Legacy in-Forms net sheet still
  renders for buyer/seller files when isBuyerNetSheetExternal /
  isSellerNetSheetExternal are off (behaves as today)."
- When multiple flags are involved, include the mixed-state combinations
  in edge_cases (flag A on + flag B off, etc.) per the INVERSE-TRIGGER
  RULE above.
- Do not skip this on the grounds that "it's tested in production today" —
  the change being shipped is the risk to legacy behavior.

**CRITICAL ORDERING REQUIREMENT - READ THIS FIRST:**
YOU MUST ORDER ALL TEST CASES BY PRIORITY WITHIN EACH SECTION.
This is NON-NEGOTIABLE. The order MUST be:
  1. ALL "critical" priority tests FIRST
  2. ALL "high" priority tests SECOND
  3. ALL "medium" priority tests LAST

Apply this ordering to: happy_path, edge_cases, AND integration_tests sections.
DO NOT group tests by any other criteria (logical flow, dependencies, etc.).
PRIORITY ORDER OVERRIDES ALL OTHER CONSIDERATIONS.

Before generating each section, mentally sort your tests:
- Step 1: Identify all critical tests → put them first
- Step 2: Identify all high tests → put them after critical
- Step 3: Identify all medium tests → put them last

**RULES:**
- Steps array should contain plain action descriptions without numbering (numbering will be added during display)
- Priority values: "critical", "high", or "medium" (lowercase) - REQUIRED for all tests
- Categories: "security", "boundary", "error_handling", "integration"
- If integration_tests not needed, return empty array: []
- Use specific examples from the ticket, never generic placeholders
- All test_data should be concrete and specific

**FINAL CHECKLIST BEFORE GENERATING:**
✅ Every test case references something explicitly mentioned in the ticket/PR/context
✅ No tests for features that "should" exist but aren't actually mentioned
✅ No assumptions based on domain knowledge about what the application typically includes
✅ Tests are sorted by priority: critical → high → medium
✅ Every status code, error body, and message was READ from the handler/middleware — not inferred from convention (401 vs 403 especially)
✅ Each distinct auth failure path (absent / malformed / well-formed-but-unauthorized / wrong-scope) has its own case, not one merged "invalid credentials" case
✅ No case presupposes an artifact THIS ticket exists to create; any that does is marked "blocked until <deliverable> exists, owner: <who>" — and at least one happy-path case is runnable today
✅ Nothing duplicates existing CI coverage (parameterized `it.each` tables count — read the whole table)
✅ No vacuous "X remains unaffected" cases without a named signal and a confirmed comparison target
✅ Every case carries `surface`, `credentials`, and `expected_verified`; every `expected_verified: true` carries a real `expected_source`
✅ Every case that needs an unusual input shape carries `data_shape` with a `provisioning` route — no case asks anyone to "supply a record that…" without saying whether one can exist
✅ No case asserts a field on a form/template/report unless the field was found in the testID reference, a screen guide, or a template definition — a mapping in the diff is not a field binding
✅ Gaps the ticket missed are in `risks_and_gaps`, NOT disguised as test cases
✅ `code_ticket_disagreements` holds only real code-vs-ticket contradictions, each citing a `<file>:<line>` you read; it is empty when the code matches the ticket (AV)

**SCOPE SELF-CHECK (rules G–K) — ask each question of EVERY case and regression line, and fix the case before submitting:**
✅ Does the expected result depend on the OS, shell or environment without naming one? → name the platform, give each platform's result, or test only the shared part (G)
✅ Does it test code the diff did not touch, without the pre-existing label? → drop it, or set `pre_existing: true` and derive the expected result from the current code (H)
✅ Does its reason still hold at this commit? → if the commit fixed it, check the fix instead (I)
✅ Can this change actually make it pass? → if not, move it to `risks_and_gaps` as a follow-up with an owner and a suggested ticket (J)
✅ Is there code evidence for the expected result, or is it labelled an assumption that says what to record? (K)
✅ Could a tester following these steps on integ/staging actually see the expected result? Does the case's `trigger` name a real user action or setup step, and does it reach the changed code? → if nothing reachable triggers it, make it unit coverage or a gap, never a UI case (L)
✅ Does any case or regression line claim something about CI, config, env vars, flags or deployment? → cite the file it was read from, or say "unverified" (M)
✅ Does any step need an orientation, device or entitlement the PLATFORM FACTS do not list for the device it runs on? → "Not applicable: <reason>" instead of a step, or name the device that supports it (N)
✅ Is every commit a case names either this ticket's implementing PR (by number) or labelled "build must be at or after <hash>"? → no other PR's commit is presented as this ticket's change; unverified ones are open questions (O)
✅ Does every action step name an input the case's surface really has (a field, picker or fallback in that client's code, declared in `surface_inputs`)? → if the server needs a shape this surface cannot send, move the case to a surface that can, use the real route, write it as backend_http, or split it per surface (P)
✅ Does every step that moves to a screen, sheet or step ("go to", "continue until", "switch to", "open X → Y") cite the code that routes there and its gating condition in `navigation_routes`? Conditional → the precondition that makes it true is in the case, and neither the case's own steps nor a shared precondition it cites ("S3: a newly created account") makes it false; no route (prop declared but unused, no link) → rewrite to a reachable flow or leave the case out; unread → mark only that step "unverified route" with the file to check (AQ)
✅ Does any step or Expected name a list row by position ("row 0", "row 1", "the second fee", an indexed test id) or assert an absolute count ("no row 1 remains", "exactly 2 fees")? → unless `fixture_facts` cites the list starting empty or a step first clears it, write it relative to the starting rows and by name. Is every literal value checked against the field's min/max length and range (no one-letter names)? Is every "if section X is shown" backed by its render condition, and the case left out when it is false in scope? Are record-type-dependent labels named per type? (AS)
✅ Does the ticket or a comment name a prod remediation (requeue, replay, backfill, data fix)? → one read-only case "Confirm <owner> did X" naming the PR author (else assignee), depending on the prod deploy check, with a step that counts EVERY record with the failure signature in the window (not only the ids the ticket lists). Does any case with environment prod / ss-prod-* have a step that sets, updates, requeues, deletes, inserts or resets data? → rewrite it that way; never instruct the write (AT)

**TRACING SELF-CHECK (rules Q–Z) — re-read each case against the code before submitting:**
✅ Did you trace the path to what the user sees, including the error path, in `traced_path`? Is any call outside the try/catch or runCatching that seems to protect it? Does a "returns null" claim rest on the line that makes it null, not on a nullable type? Does any Expected assert two outcomes that cannot both be true, or steps that never reach the title's condition? (Q)
✅ Does any Expected quote an exact error message, status or error class? → traced from the real entry point in execution order to the FIRST check that rejects that input, one `rejection_traces` entry per input/table row, and `expected_outcome` says what the spec requires; if you cannot trace it, assert the outcome and mark the exact text unverified (Q, first rejecting check)
✅ Does every "reported / surfaced / logged / shown / sent" claim name the reporting line in `signal_sources`? Does every caller of a changed return value or status use it? → if not, a `kind: "unconsumed_result"` risk, not a working case (R)
✅ Does every "tests confirm" claim point at an assertion that checks exactly that? → otherwise "from reading the code (<file>:<line>); no test asserts this" (S)
✅ Does every "before this change" claim quote the old line from the TICKET BASE in `before_change`? (T)
✅ Does every graded case exercise code the diff changed or a direct caller of it? Is any graded case one you call "unverified against shipped code"? → pre-existing note, risk, code-review entry or Acceptance gap instead (U)
✅ Does the change narrow anything (filter, skip, exclusion, only-X)? → a case or a `kind: "left_out"` risk says what is left behind, whether it matters for the goal, and how to see it (V)
✅ Can the data each case needs really exist in the product (real URL/ID/name formats)? → if not, code review / unit test, not UAT (W)
✅ Does every case and regression line have numbered steps, one observable expected result, and `how_to_verify`? Brief UI (toast, alert) → say so and ask for a screen recording (X)
✅ Does every command, task, package/app id and script match the COMMAND FACTS, including the variant suffix? (Y)
✅ Is shared setup written once (build check by code; the rest in `shared_preconditions`), and do cases refer to it instead of repeating it? (Z)

**DEPLOYED-ENVIRONMENT SELF-CHECK (rules AA–AH) — would a tester on the deployed environment see this?**
✅ Is every method and path read from the router at the commit under test and cited in `route_sources`? (AA)
✅ Is every endpoint named by its FULL mounted path (URL prefix + every parent router key + the name), with each mount in `mount_chain`, the guards it brings, and a real caller where one exists? Untraceable → "endpoint path unverified: <what's missing>". Does every negative case say how its rejection differs from "route not found"? (AI)
✅ Is every response field a step reads cited in `response_fields` from the code that builds the response — and if the API does not return it, is there an `alternate_check` or "not visible from outside"? (AB)
✅ Does any case send a malformed URL (dot segments, encoded slashes, encoded/unicode characters, double slashes, very long paths)? → expected is "rejected before downstream, no downstream call, any 4xx passes"; the handler's exact status goes to a unit test or `code_review_checks` (AC)
✅ Does any case state a count or limit? → `environment_topology` says the pods and whether the state is per pod or shared, and a per-pod limit is given as the range a tester sees (AD)
✅ Does every case have a `verification_channel`, and does every `unit_test_only` case name its test? (AE)
✅ Does every case list the accounts and data it needs in `required_setup`, and is a case whose setup is not confirmed marked `blocked_by_setup`? (AF)
✅ Is anything in `required_setup` / `blocked_by_setup` a label, display name, route, testID or enum value? Those are in the code, not setup: look the value up in every client app and cite it, or mark only that label "unverified" and keep the case runnable (AR)
✅ Does every case have a title and steps? Is every claim about a repo's scripts or tests read from its package.json or build files? (AG)
✅ Does every regression line name the changed symbol and a caller chain (`<file>:<line>` per hop) from its area's entry point to it? Does the area call the CHANGED symbol, not an unchanged sibling it shares a file or helper with? Untraced → leave it out, or 🟢 with the missing hop named, never 🔴 (AO)
✅ Does every case and regression line that sends an HTTP request say who it runs as and with what auth? Traced edge → proxy → hooks (auth, host) → handler: does any earlier layer answer this input before the check Expected names? Host-header/spoofing cases behind a CDN/WAF that cannot be ruled out: which layer answers from outside, and which unit test asserts the app's own answer? Outage-only triggers: which test asserts it, or which team runs it manually? (AM)

Generate the test plan now. Remember: SORT BY PRIORITY FIRST and ONLY TEST WHAT IS EXPLICITLY MENTIONED."""


class LLMError(Exception):
    """Base exception for LLM-related errors."""

    def __init__(self, message: str, error_type: str = "service_unavailable") -> None:
        """
        Initialize LLMError.

        Args:
            message: Error message
            error_type: Type of error - "invalid", "expired", "rate_limited", "service_unavailable"
        """
        super().__init__(message)
        self.error_type = error_type


def _forced_tool_name(payload: dict) -> str | None:
    """The tool a request forces, or None. ``any`` forces the first tool."""
    choice = payload.get("tool_choice") or {}
    if choice.get("type") == "tool":
        return choice.get("name")
    if choice.get("type") == "any":
        tools = payload.get("tools") or []
        return tools[0].get("name") if tools else None
    return None


def _unforce_tool_choice(payload: dict, name: str) -> dict:
    """The same request with ``auto`` and the tool asked for in words.

    The instruction goes at the END of the last user message, after any cache
    breakpoint, so the cached prefix is the same with or without it.
    """
    ask = {"type": "text", "text": f"Give your answer by calling the `{name}` tool. "
                                   "Do not answer in text."}
    messages = [dict(m) for m in payload.get("messages") or []]
    for m in reversed(messages):
        if m.get("role") == "user":
            content = m.get("content")
            blocks = ([{"type": "text", "text": content}] if isinstance(content, str)
                      else list(content or []))
            m["content"] = blocks + [ask]
            break
    else:
        messages.append({"role": "user", "content": [ask]})
    return {**payload, "messages": messages, "tool_choice": {"type": "auto"}}


def _needs_tool_nudge(message: dict, name: str) -> bool:
    """True when a response ended normally without calling ``name``."""
    if message.get("stop_reason") in ("max_tokens", "refusal"):
        return False
    return not any(b.get("type") == "tool_use" and b.get("name") == name
                   for b in message.get("content") or [])


def _for_model(payload: dict, model: str) -> dict:
    """The original request, re-targeted. Speed and effort are re-decided by
    the transport and the model's own defaults; thinking blocks from another
    model in a tool loop's history are dropped by the API, unbilled."""
    out = {k: v for k, v in payload.items() if k != "speed"}
    out["model"] = model
    if not supports_effort(model):
        out.pop("output_config", None)
    return out


class LLMClient(ABC):
    """Abstract base class for LLM clients."""

    @abstractmethod
    async def generate_test_plan(
        self,
        ticket_key: str,
        summary: str,
        description: str | None,
        testing_context: dict,
        development_info: dict | None = None,
        images: list[tuple[str, str]] | None = None,
        comments: list[dict] | None = None,
        parent_info: dict | None = None,
        child_info: list[dict] | None = None,
        linked_info: dict | None = None,
        slack_messages: list[dict] | None = None,
        seed_regressions: list[dict] | None = None,
        bounce_history: list[dict] | None = None,
        context_gaps: list[str] | None = None,
    ) -> TestPlan:
        """Generate a structured test plan from ticket data and context.

        Args:
            images: List of (base64_data, media_type) tuples for image analysis
            comments: List of filtered testing-related Jira comments
            slack_messages: Resolved Slack messages from permalinks found in ticket
            seed_regressions: Prior Bug Lens regression tests from sibling tickets
                under the same parent. Each dict: {source_ticket_keys, regression_tests, created_at}.
        """
        pass

    @abstractmethod
    async def generate_multi_ticket_test_plan(
        self,
        tickets: list[dict],
        images: list[tuple[str, str]] | None = None,
        cross_project: dict | None = None,
    ) -> TestPlan:
        """Generate a unified test plan from multiple related tickets.

        Args:
            tickets: List of ticket dicts with keys: ticket_key, summary, description,
                     issue_type, testing_context, development_info, comments,
                     parent_info, linked_info
            images: Combined image attachments from all tickets (up to 3)
            cross_project: Seam catalog dict (verified_seams, suspected_seams, repos)
                from ``seam_extractor.build_seam_catalog``. None for single-repo
                multi-ticket plans.
        """
        pass

    @abstractmethod
    async def generate_bug_analysis(
        self,
        ticket_key: str,
        summary: str,
        description: str | None,
        development_info: dict | None = None,
        comments: list[dict] | None = None,
        linked_info: dict | None = None,
        github_context: list[dict] | None = None,
        status: str | None = None,
        status_category: str | None = None,
    ) -> BugAnalysis:
        """Analyze a bug ticket and explain the bug, root cause, fix, and regression tests."""
        pass

    @abstractmethod
    async def generate_multi_bug_analysis(
        self,
        tickets: list[dict],
    ) -> BugAnalysis:
        """Analyze multiple related bug tickets together and produce a combined analysis."""
        pass

    @abstractmethod
    async def summarize_ticket(
        self,
        summary: str,
        description: str | None,
    ) -> str:
        """Return a 2-3 sentence plain-language summary of the ticket."""
        pass

    @abstractmethod
    async def summarize_batch(
        self,
        tickets: list[dict],
    ) -> dict:
        """Summarize a bundle of related tickets in one LLM call.

        Each ticket dict carries `key`, `summary`, and optional `description`.
        Returns `{"overview": str, "per_ticket": [{"key": str, "blurb": str}, ...]}`.
        """
        pass

    @abstractmethod
    async def summarize_bounce_reason(
        self,
        from_status: str,
        to_status: str,
        reason_text: str,
    ) -> str:
        """Produce a one-sentence headline explaining why a ticket bounced back.

        The nearest-in-time Jira comment (`reason_text`) is often a long triage
        post that mixes the actual failure with unrelated status updates. This
        collapses it to a single plain-English sentence a reader can scan.
        """
        pass

    @abstractmethod
    async def summarize_pr_changes(
        self,
        pr_title: str | None,
        files_changed: list[dict],
    ) -> str:
        """Produce a plain-English summary of what a follow-up PR actually changed.

        Used as a fallback when a bounce transition has no reviewer comment
        attached — the file list + diffs are all we have. Each entry in
        `files_changed` carries `filename`, `status`, `additions`,
        `deletions`, and (for runtime source files only) `patch`.
        """
        pass

    async def verify_case_grounding(
        self,
        cases: list[dict],
    ) -> dict[str, dict]:
        """Post-generation critic pass — check each case against its cited AC text.

        ``cases`` is the payload produced by
        ``grounding_critic.build_case_verification_inputs``. Each entry pairs
        a test case with the verbatim text of every AC ID it declared in
        ``covers_acs``.

        Returns a dict ``{case_id: {"verdict": "grounded"|"ungrounded",
        "reason": str}}``. Default implementation returns an empty dict —
        providers that don't (or can't reliably) run the critic behave the
        same as before this pass existed.
        """
        return {}

    async def verify_fix_scope(
        self,
        cases: list[dict],
        fix_scope: str,
    ) -> dict[str, dict]:
        """Post-generation critic pass — check each case against the merged PR scope.

        ``cases`` is the payload produced by
        ``fix_scope_critic.build_case_scope_inputs``; ``fix_scope`` is the
        rendered PR context from ``fix_scope_critic.build_fix_scope_summary``.

        Returns a dict ``{case_id: {"verdict": "supported"|"unsupported",
        "reason": str}}``. Default implementation returns an empty dict —
        providers that don't run the critic behave the same as before.
        """
        return {}

    async def verify_unit_coverage(self, surviving: list[dict]) -> dict[str, dict] | None:
        """Rule C's semantic half: does each cited test body assert the case's exact condition?

        ``surviving`` comes from ``evidence_checks.enforce_unit_test_coverage``.
        Returns ``{case_id: {"verdict": "full"|"partial"|"none", "missing"}}``,
        or None when the check did not run. None is not "no problems found":
        the caller treats every claim as unproven.
        """
        return None

    async def verify_code_grounding(
        self,
        cases: list[dict],
    ) -> dict[str, dict]:
        """Third-pass critic — check whether the linked repo's code
        implements the behaviour an AC-grounding-critic-flagged case tests.

        ``cases`` is the payload produced by
        ``code_grounding_critic.build_code_verification_inputs``; each
        entry pairs a warning (title, steps, expected, prior critic
        reason) with GitHub code-search snippets from the linked repo.

        Returns a dict ``{warning_key: {"verdict":
        "implemented"|"not_implemented"|"unclear", "reason": str}}``.
        Default implementation returns an empty dict — providers that
        don't (or can't reliably) run the critic behave the same as before
        this pass existed, and every warning stays at WARN severity.
        """
        return {}

    async def verify_regression_grounding(
        self,
        lines: list[dict],
    ) -> dict[str, dict]:
        """Fifth-pass critic — check the UI controls named in each
        regression-checklist line against the linked repo's source.

        ``lines`` is the payload produced by
        ``regression_grounding_critic.build_regression_grounding_inputs``;
        each entry pairs one checklist line with source snippets from the
        repo the ticket's PR touched.

        Returns a dict ``{line_id: {"verdict":
        "grounded"|"unfounded_control"|"unverifiable", "reason": str,
        "rewrite": str}}``. Default implementation returns an empty dict —
        providers that don't run the critic behave the same as before this
        pass existed, and every line stays exactly as generated.
        """
        return {}

    async def regenerate_plan_field(self, field: str, schema: dict, context: str) -> Any | None:
        """Rule AL — re-ask for one plan field that came back as tool-call
        markup (see ``tool_markup.recheck_tool_markup``). None when it could
        not run; the field is then left clean but marked."""
        return None

    async def rewrite_platform_assumptions(self, items: list[dict]) -> dict[str, dict] | None:
        """Rule G critic — rewrite expected results that depend on the host OS
        without naming one (see ``scope_checks.run_platform_critic``).

        Returns ``{id: {"action", "text", "steps"?, "reason"}}``, or None when
        it could not run. Default is an empty dict: the flagged cases keep the
        marker ``flag_platform_assumptions`` gives them.
        """
        return {}

    async def classify_deliverable(
        self,
        ticket_key: str,
        summary: str,
        description: str,
        issue_type: str | None = None,
        development_info: dict | None = None,
    ):
        """Pre-plan classifier — name the ticket's deliverable and the
        surface where the change is observable.

        Returns a ``Deliverable`` (from ``deliverable_classifier``) or
        ``None`` when the provider can't run it. Default is ``None`` so
        providers that opt out behave exactly as they did before this
        step existed.
        """
        return None

    async def verify_surface(
        self,
        cases: list[dict],
        deliverable,
    ) -> dict[str, dict]:
        """Post-generation critic — check each case against the
        classifier-named verification surface.

        Default returns an empty dict; providers that opt out simply
        skip the badge pass.
        """
        return {}

    def _build_bounce_reason_prompt(
        self,
        from_status: str,
        to_status: str,
        reason_text: str,
    ) -> str:
        """Shared prompt for the bounce-reason headline across providers."""
        return (
            "A Jira ticket was moved backward in the workflow "
            f"(from \"{from_status}\" back to \"{to_status}\") — a \"bounce back.\" "
            "The comment below was posted around the time of that transition and is our best "
            "guess at the reason. It may also contain unrelated status updates or triage notes.\n\n"
            "Write ONE plain-English sentence (max ~20 words) that captures the actual reason "
            "the ticket was sent back: what didn't work, what was missing, or what needed to "
            "change. Speak in past tense, no jargon, no ticket keys, no @mentions, no bullet "
            "points. If the comment does not actually explain a bounce (e.g. it's just an "
            "acknowledgement or an unrelated update), reply with exactly: NO_REASON\n\n"
            "Reply with only the sentence — no preamble, no quotes.\n\n"
            f"Comment:\n{reason_text}"
        )

    def _build_pr_changes_prompt(
        self,
        pr_title: str | None,
        files_changed: list[dict],
    ) -> str:
        """Shared prompt for describing a follow-up PR's changes in plain English.

        We keep the payload lean: file list first, then patches for the runtime
        source files only, each truncated so a single very long diff can't push
        the budget past a couple of thousand tokens.
        """
        per_patch_char_budget = 2500
        total_patch_char_budget = 8000

        title_line = pr_title.strip() if pr_title else ""

        files_summary_lines: list[str] = []
        patch_blocks: list[str] = []
        for fc in files_changed or []:
            filename = (fc.get("filename") or "").strip() or "?"
            status = (fc.get("status") or "").strip() or "modified"
            adds = fc.get("additions") or 0
            dels = fc.get("deletions") or 0
            files_summary_lines.append(f"- [{status}] {filename} (+{adds} / −{dels})")
        # Patches are budgeted together, below, so every changed file gets a
        # slice rather than the first few taking all of it.

        budgeted = allocate_patch_budget(
            files_changed or [],
            total_budget=total_patch_char_budget,
            per_file_cap=per_patch_char_budget,
        )
        for filename, snippet, was_cut in budgeted:
            body = snippet.strip() + ("\n… (patch truncated)" if was_cut else "")
            patch_blocks.append(f"--- {filename} ---\n{body}")
        note = omitted_note(files_changed or [], budgeted)
        if note:
            patch_blocks.append(note)

        patch_section = "\n\n".join(patch_blocks) if patch_blocks else "(no source diffs were captured for this PR)"

        return (
            "A Jira ticket was moved back for more work, but the reviewer did not leave a "
            "written comment near that transition. The follow-up PR below was merged after the "
            "bounce, and its file changes are our best signal for what was actually fixed.\n\n"
            "Write ONE plain-English sentence (max ~25 words) that explains what changed and, "
            "if the diffs make it obvious, why. Speak in past tense, no jargon, no filenames or "
            "code identifiers, no ticket keys, no bullet points. If the changes are too varied or "
            "opaque to summarize honestly, reply with exactly: NO_SUMMARY\n\n"
            "Reply with only the sentence — no preamble, no quotes.\n\n"
            f"PR title: {title_line or '(untitled)'}\n\n"
            "Files changed:\n"
            f"{chr(10).join(files_summary_lines) if files_summary_lines else '(none)'}\n\n"
            "Diffs (source files only, may be truncated):\n"
            f"{patch_section}"
        )

    def _build_batch_summary_prompt(self, tickets: list[dict]) -> str:
        """Shared prompt builder for batch summary across providers."""
        keys = ", ".join(t.get("key", "?") for t in tickets)
        prompt = (
            f"You are helping a QA tester get context on {len(tickets)} related Jira tickets: {keys}.\n\n"
            "Read every ticket below, then produce JSON with two fields:\n"
            '  - "overview": 2-4 plain sentences describing what this whole batch delivers as a unit '
            "(the user-visible outcome, the feature or area, and what changes when these all ship). "
            "Do not list ticket keys in this field.\n"
            '  - "per_ticket": an array of {"key": "<key>", "blurb": "<one short sentence>"} entries — '
            "one entry per ticket, in the same order, each a single sentence that tells the tester what "
            "that specific ticket does beyond what its title already says. If the title alone is "
            "self-explanatory, the blurb may restate it more plainly.\n\n"
            "No bullet points inside the strings. No jargon. Reply with ONLY valid JSON.\n\n"
        )
        for i, t in enumerate(tickets, 1):
            key = t.get("key", f"?{i}")
            title = t.get("summary", "")
            desc = t.get("description") or ""
            # Cap description to keep prompt size sane for large bundles. Most
            # context lives in the first chunk; testers don't need legal copy.
            if len(desc) > 2000:
                desc = desc[:2000] + "…"
            prompt += f"━━━ TICKET {i}: {key} ━━━\n"
            prompt += f"Title: {title}\n"
            if desc:
                prompt += f"Description:\n{desc}\n"
            prompt += "\n"
        return prompt

    def _build_bug_analysis_prompt(self, tickets: list[dict]) -> str:
        """Build the prompt for bug analysis (single or multi-ticket)."""
        is_multi = len(tickets) > 1
        keys_str = ", ".join(t["ticket_key"] for t in tickets)

        if is_multi:
            prompt = f"Analyze the following {len(tickets)} related bug tickets together: {keys_str}.\n\n"
            prompt += "Produce a single combined analysis covering the shared root cause and fix.\n\n"
        else:
            ticket = tickets[0]
            prompt = f"Analyze this bug ticket: {ticket['ticket_key']}\n\n"

        for i, ticket in enumerate(tickets, 1):
            ticket_key = ticket["ticket_key"]
            summary = ticket["summary"]
            description = ticket.get("description")
            comments = ticket.get("comments")
            linked_info = ticket.get("linked_info")
            development_info = ticket.get("development_info")
            github_context = ticket.get("github_context")

            if is_multi:
                prompt += f"━━━ TICKET {i}: {ticket_key} ━━━\n"
            else:
                prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                prompt += "TICKET INFORMATION\n"
                prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"

            prompt += f"\n**Ticket:** {ticket_key}\n"
            prompt += f"**Summary:** {summary}\n"
            status_name = ticket.get("status")
            status_category = ticket.get("status_category")
            if status_name or status_category:
                cat_str = f" (category: {status_category})" if status_category else ""
                prompt += f"**Jira Status:** {status_name or 'unknown'}{cat_str}\n"
            prompt += f"\n**Description:**\n{description if description else 'No description provided'}\n"

            # Jira comments
            if comments:
                prompt += f"\n**Jira Comments ({len(comments)}):**\n"
                for comment in comments[:5]:
                    author = comment.get("author", "Unknown")
                    body = comment.get("body", "")
                    body_preview = body[:300] + "..." if len(body) > 300 else body
                    prompt += f"- @{author}: {body_preview}\n"

            # Linked issues (caused_by is most relevant for bugs)
            if linked_info:
                caused_by = linked_info.get("caused_by", [])
                if caused_by:
                    prompt += f"\n**Caused By:**\n"
                    for issue in caused_by:
                        prompt += f"- {issue.get('key')}: {issue.get('summary')}\n"

            # Development info (PRs + diffs — the heart of the analysis)
            if development_info:
                pull_requests = development_info.get("pull_requests", [])
                if pull_requests:
                    prompt += "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    prompt += "PULL REQUESTS & CODE CHANGES\n"
                    prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    open_prs = [pr for pr in pull_requests if (pr.get("status") or "").upper() == "OPEN"]
                    if open_prs:
                        prompt += (
                            f"\n⚠️ {len(open_prs)} of {len(pull_requests)} PR(s) are still OPEN — "
                            "the code in those PRs is unmerged and may still change. "
                            "Note this when reasoning about the fix state.\n"
                        )
                    for pr in pull_requests:
                        status = pr.get("status", "UNKNOWN")
                        merged = status.upper() in ("MERGED", "CLOSED")
                        prompt += f"\n**PR:** {pr.get('title', 'Untitled')} — Status: {status}"
                        if merged:
                            prompt += " ✅ (merged — code change is in)"
                        prompt += "\n"
                        if pr.get("source_branch"):
                            prompt += f"Branch: {pr['source_branch']}\n"
                        if pr.get("github_description"):
                            desc = pr["github_description"]
                            prompt += f"PR Description: {desc[:1000] + '...' if len(desc) > 1000 else desc}\n"

                        files_changed = pr.get("files_changed")
                        if files_changed:
                            sorted_files = sorted(files_changed, key=lambda f: f.get("changes", 0), reverse=True)
                            prompt += f"\nFiles changed ({len(files_changed)}):\n"
                            for fc in sorted_files[:15]:
                                icon = {"added": "✨", "modified": "📝", "removed": "🗑️", "renamed": "📛"}.get(fc.get("status", ""), "📄")
                                prompt += f"  {icon} {fc.get('filename', 'unknown')} (+{fc.get('additions', 0)}/-{fc.get('deletions', 0)})\n"

                            files_with_patches = [f for f in sorted_files if f.get("patch")]
                            if files_with_patches:
                                prompt += "\nCode diffs (use these to identify root cause and explain the fix):\n"
                                budgeted = allocate_patch_budget(
                                    files_with_patches, total_budget=PATCH_BUDGET_SINGLE[0], per_file_cap=PATCH_BUDGET_SINGLE[1])
                                for fname, patch, was_cut in budgeted:
                                    if was_cut:
                                        patch += "\n...(truncated)"
                                    prompt += f"\n--- {fname} ---\n"
                                    for line in patch.split("\n"):
                                        prompt += f"  {line}\n"
                                note = omitted_note(files_with_patches, budgeted)
                                if note:
                                    prompt += f"\n{note}\n"

                        pr_comments = pr.get("comments")
                        if pr_comments:
                            prompt += f"\nPR Discussion ({len(pr_comments)} comments):\n"
                            for comment in pr_comments[:8]:
                                body = comment.get("body", "")
                                body_preview = body[:200] + "..." if len(body) > 200 else body
                                icon = "📝" if comment.get("comment_type") == "review_comment" else "💬"
                                prompt += f"  {icon} @{comment.get('author', 'unknown')}: {body_preview}\n"

            # GitHub context fetched from links in the ticket body
            if github_context:
                prompt += "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                prompt += "LINKED CODE CONTEXT (fetched from GitHub links in the ticket)\n"
                prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                prompt += "Use this code to inform root cause identification and fix complexity.\n\n"
                for item in github_context:
                    if item.get("type") == "file":
                        label = f"{item['path']}"
                        if item.get("lines"):
                            label += f" ({item['lines']})"
                        label += f" @ {item['ref']}"
                        prompt += f"**File: {label}**\n```\n{item['content']}\n```\n\n"
                    elif item.get("type") == "commit":
                        prompt += f"**Commit {item['sha']}:** {item['message']}\n"
                        for f in item.get("files", []):
                            icon = {"added": "✨", "modified": "📝", "removed": "🗑️", "renamed": "📛"}.get(f.get("status", ""), "📄")
                            prompt += f"  {icon} {f['filename']} (+{f['additions']}/-{f['deletions']})\n"
                            if f.get("patch"):
                                prompt += f"```diff\n{f['patch']}\n```\n"
                        prompt += "\n"

            prompt += "\n"

        prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        prompt += "Now submit your bug analysis using the submit_bug_analysis tool.\n"
        return prompt

    async def _fetch_linked_specs(
        self,
        description: str | None,
        comments: list[dict] | None,
    ) -> tuple[list[ConfluencePage], list[str]]:
        """(pages, gaps). Never raises — a failure becomes a gap, not silence."""
        parts: list[str] = []
        if description:
            parts.append(description)
        if comments:
            for c in comments:
                body = c.get("body") if isinstance(c, dict) else None
                if body:
                    parts.append(body)
        if not parts:
            return [], []
        try:
            return await ConfluenceClient().fetch_pages_from_text("\n".join(parts))
        except Exception as exc:  # noqa: BLE001 — enrichment must never fail the plan
            import logging
            logging.getLogger(__name__).warning(f"Confluence enrichment failed: {exc}")
            return [], ["linked Confluence spec page(s) could not be read "
                        f"({type(exc).__name__})"]

    def _build_prompt(
        self,
        ticket_key: str,
        summary: str,
        description: str | None,
        testing_context: dict,
        development_info: dict | None = None,
        has_images: bool = False,
        comments: list[dict] | None = None,
        parent_info: dict | None = None,
        child_info: list[dict] | None = None,
        linked_info: dict | None = None,
        slack_messages: list[dict] | None = None,
        seed_regressions: list[dict] | None = None,
        bounce_history: list[dict] | None = None,
        linked_specs: list[ConfluencePage] | None = None,
        context_gaps: list[str] | None = None,
    ) -> str:
        """Build the prompt for test plan generation (shared across providers)."""
        prompt = f"""**Your Task:** Create a detailed test plan for the following Jira ticket{" (screenshots/mockups attached)" if has_images else ""}.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
TICKET INFORMATION
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

**Ticket:** {ticket_key}
**Summary:** {summary}

**Description:**
{description if description else "No description provided"}
"""

        if linked_specs:
            prompt += "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += "LINKED SPECS (Confluence)\n"
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += (
                "\nThese pages were linked from the ticket description or comments. Treat\n"
                "them as **first-class grounding** alongside the ticket body: acceptance\n"
                "criteria, field names, threshold values, and quoted strings that appear\n"
                "in a linked spec satisfy the same grounding requirement as if they were\n"
                "in the ticket description itself. A linked spec may cover a broader feature\n"
                "than this single ticket — ground tests only in spec items that are also\n"
                "referenced from the ticket text, PR diff, or AC.\n"
            )
            for spec in linked_specs:
                prompt += f"\n## {spec.title} — {spec.url}\n"
                prompt += f"{spec.body_text}\n"
            prompt += "\n"

        # Add parent ticket context if available
        if parent_info:
            prompt += "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += "PARENT TICKET CONTEXT\n"
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += f"\n**This is a sub-task of:** {parent_info.get('key')} - {parent_info.get('summary')}\n"
            prompt += f"**Parent Type:** {parent_info.get('issue_type')}\n"

            parent_desc = parent_info.get('description')
            if parent_desc:
                # Truncate parent description if too long
                desc_preview = parent_desc[:1000] + "..." if len(parent_desc) > 1000 else parent_desc
                prompt += f"\n**Parent Description:**\n{desc_preview}\n"

            # Highlight parent resources
            parent_resources = []
            if parent_info.get('figma_context'):
                figma = parent_info['figma_context']
                file_name = _safe_get(figma, 'file_name', 'Unknown')
                parent_resources.append(f"📐 Figma design: {file_name}")
            if parent_info.get('attachments'):
                attachment_count = len(parent_info['attachments'])
                parent_resources.append(f"🖼️ {attachment_count} design image{'s' if attachment_count > 1 else ''}")

            if parent_resources:
                prompt += f"\n**Parent Resources:**\n"
                for resource in parent_resources:
                    prompt += f"- {resource}\n"

            prompt += "\n**Use parent context to:**\n"
            prompt += "- Understand the overall feature/epic this sub-task contributes to\n"
            prompt += "- Align test scenarios with parent-level business requirements and acceptance criteria\n"
            prompt += "- Use design specifications from parent Figma files and mockups\n"
            prompt += "- Validate that this sub-task fulfills its role in the broader feature\n"
            prompt += "- Consider integration points with other sub-tasks under the same parent\n"

        # Parent-of context: when THIS ticket has direct children, switch the
        # prompt into integration-test mode rather than treating it as a leaf.
        # Each child gets its own test plan elsewhere, so this section steers
        # the model toward end-to-end and cross-subtask coverage instead of
        # duplicating per-child detail.
        if child_info:
            prompt += "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += "THIS IS A PARENT TICKET — SUBTASKS BELOW\n"
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += (
                f"\nThis ticket has {len(child_info)} direct child ticket"
                f"{'s' if len(child_info) != 1 else ''}. Each child carries its own scope,\n"
                "code changes, and (likely) its own test plan. Use the children below as the\n"
                "**ground truth for what this feature actually contains**, not just the parent's\n"
                "description.\n"
            )
            for idx, child in enumerate(child_info, start=1):
                key = _safe_get(child, "key", "UNKNOWN")
                child_summary = _safe_get(child, "summary", "")
                child_type = _safe_get(child, "issue_type", "")
                child_status = _safe_get(child, "status", "")
                child_desc = _safe_get(child, "description", "")
                # acceptance_criteria is a structured field on ChildIssue, but
                # child_info arrives here as a list of dicts (asdict'd by main).
                child_acs = child.get("acceptance_criteria") if isinstance(child, dict) else None
                status_suffix = f" · {child_status}" if child_status else ""
                type_prefix = f"[{child_type}] " if child_type else ""
                prompt += f"\n**{idx}. {key}** — {type_prefix}{child_summary}{status_suffix}\n"
                if child_acs:
                    prompt += "   **Acceptance Criteria:**\n"
                    for ac_idx, ac_text in enumerate(child_acs, start=1):
                        prompt += f"   - {key}-AC{ac_idx}: {ac_text}\n"
                if child_desc:
                    # Description is already capped to ~4000 chars upstream
                    # in jira_client. ACs above are the structured ground
                    # truth — the description is supporting context, so we
                    # do NOT re-truncate here (which previously chopped to
                    # 400 chars and lost enumerated entry-point lists).
                    prompt += "   **Description:**\n"
                    prompt += f"   {child_desc}\n"

            prompt += "\n**How to write tests for a parent ticket:**\n"
            prompt += (
                "- **Treat every subtask's scope as IN-SCOPE for this plan.** This plan is\n"
                "  the only artifact the QA team will see for this parent. Do NOT assume each\n"
                "  subtask has its own separate plan — that's often not true. Enumerate every\n"
                "  concrete behavior named in the subtasks above (each redirect entry point,\n"
                "  each UI surface where a label/string appears, each analytics event, each\n"
                "  per-state override, each toggle/flag combination) and write a discrete\n"
                "  test for it. If a subtask description lists five entry points, you owe\n"
                "  five tests — not one collapsed 'redirect works' test.\n"
                "- **Add integration / end-to-end flows ON TOP of the per-subtask coverage,**\n"
                "  not instead of it. Cross-subtask journeys (one subtask writes state,\n"
                "  another reads it) belong in `integration_tests`; per-subtask behaviors\n"
                "  belong in `happy_path` / `edge_cases`.\n"
                "- **Mixed-state / negative combinations.** When subtasks introduce feature\n"
                "  flags, role gates, or per-state overrides, include the off/wrong-context\n"
                "  cases (e.g. flag A on + flag B off, role X with feature Y) — those are\n"
                "  the cases that ship broken because the happy-path test only covers the\n"
                "  fully-enabled state.\n"
                "- **Scope-gap call-out.** If the subtasks above don't appear to fully cover\n"
                "  the parent's stated acceptance criteria, list the gap explicitly so QA\n"
                "  knows to push back rather than silently approve.\n"
                "- **Use subtask statuses for prioritization, not coverage.** A subtask in\n"
                "  'To Do' is still in scope for this plan — flag it as a blocker in the\n"
                "  test, but DO write the test.\n"
            )

            # ── AC coverage matrix for parent-of-children ─────────────────────
            # Mirror the multi-ticket forcing mechanism: enumerate every parent
            # AC and every subtask AC with a stable ID, then require each one
            # to appear in ≥1 test case's `covers_acs`. Without this, the LLM
            # collapses six-entry-point ACs into a single test — exactly the
            # SK-2184 pattern that the prompt rules alone couldn't fix.
            parent_acs = extract_acceptance_criteria(description) or []
            parent_ac_entries = [
                (f"{ticket_key}-AC{i}", text)
                for i, text in enumerate(parent_acs, start=1)
            ]
            per_subtask_ac_entries: list[tuple[str, list[tuple[str, str]]]] = []
            for child in child_info:
                key = _safe_get(child, "key", "")
                child_acs = (
                    child.get("acceptance_criteria")
                    if isinstance(child, dict)
                    else None
                )
                if not key or not child_acs:
                    continue
                entries = [
                    (f"{key}-AC{i}", text)
                    for i, text in enumerate(child_acs, start=1)
                ]
                per_subtask_ac_entries.append((key, entries))

            total_acs = len(parent_ac_entries) + sum(
                len(e) for _, e in per_subtask_ac_entries
            )
            if total_acs > 0:
                prompt += "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                prompt += "ACCEPTANCE CRITERIA TO COVER (every ID below must appear in ≥1 test case's `covers_acs`)\n"
                prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                if parent_ac_entries:
                    prompt += f"**{ticket_key} (parent):**\n"
                    for ac_id, text in parent_ac_entries:
                        prompt += _format_ac_line(ac_id, text)
                    prompt += "\n"
                for key, entries in per_subtask_ac_entries:
                    prompt += f"**{key} (subtask):**\n"
                    for ac_id, text in entries:
                        prompt += _format_ac_line(ac_id, text)
                    prompt += "\n"
                prompt += (
                    "Every AC ID above must appear in the `covers_acs` field of at "
                    "least one test case (happy_path, edge_cases, or integration_tests). "
                    "If a single test legitimately exercises multiple ACs, list all of "
                    "their IDs. Do NOT drop ACs to reduce duplication — see the "
                    "AC ENUMERATION rule for how to split enumerated-list ACs into "
                    "discrete tests.\n\n"
                    "Subtask ACs are NOT covered by 'separate per-subtask plans' — "
                    "this is the only plan that exists for this parent. If you tag a "
                    "subtask AC ID in `covers_acs`, the test must actually exercise the "
                    "behavior named in that AC (not just touch the subtask's topic).\n\n"
                )

        # ── AC coverage matrix for a plain (childless) ticket ────────────────
        # The parent-of-children branch above only fires when the ticket has
        # subtasks. A plain Story like SK-2290 fell through with NO coverage
        # matrix at all — the model got the raw description and silently
        # dropped AC items (deleted, territory, the PDF half of share). Emit
        # the same forcing mechanism here: enumerate every AC with a stable ID
        # and require each to appear in some test case's `covers_acs`.
        if not child_info:
            own_acs = extract_acceptance_criteria(description) or []
            own_ac_entries = [
                (f"{ticket_key}-AC{i}", text)
                for i, text in enumerate(own_acs, start=1)
            ]
            if own_ac_entries:
                prompt += "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                prompt += "ACCEPTANCE CRITERIA TO COVER (every ID below must appear in ≥1 test case's `covers_acs`)\n"
                prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                prompt += f"**{ticket_key}:**\n"
                for ac_id, text in own_ac_entries:
                    prompt += _format_ac_line(ac_id, text)
                prompt += "\n"
                prompt += (
                    "Every AC ID above must appear in the `covers_acs` field of at least "
                    "one test case (happy_path, edge_cases, or integration_tests). If a "
                    "single test legitimately exercises multiple ACs, list all of their IDs. "
                    "Do NOT drop ACs to reduce duplication — see the AC ENUMERATION rule for "
                    "how to split enumerated-list ACs into discrete tests. For any AC marked "
                    "COMPOUND above, every listed action needs a case of its own — covering "
                    "a subset, or several actions in one case, is an under-coverage gap, "
                    "not done.\n\n"
                )

        # Add linked issues context if available
        if linked_info:
            prompt += "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += "LINKED ISSUES (DEPENDENCIES)\n"
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"

            # Show blocked_by issues (highest priority - these must be done first)
            blocked_by = linked_info.get('blocked_by', [])
            if blocked_by:
                prompt += f"\n**⛔ Blocked By ({len(blocked_by)} issue{'s' if len(blocked_by) > 1 else ''}):**\n"
                prompt += "This ticket CANNOT be tested until these are resolved:\n\n"
                for issue in blocked_by:
                    prompt += f"- **{issue.get('key')}**: {issue.get('summary')}\n"
                    if issue.get('status'):
                        prompt += f"  Status: {issue.get('status')}\n"
                    if issue.get('description'):
                        desc_preview = issue['description'][:200] + "..." if len(issue['description']) > 200 else issue['description']
                        prompt += f"  Description: {desc_preview}\n"
                    prompt += "\n"

            # Show blocks issues (test carefully - don't break downstream work)
            blocks = linked_info.get('blocks', [])
            if blocks:
                prompt += f"\n**🔒 Blocks ({len(blocks)} issue{'s' if len(blocks) > 1 else ''}):**\n"
                prompt += "This ticket blocks these downstream tickets - test thoroughly:\n\n"
                for issue in blocks:
                    prompt += f"- **{issue.get('key')}**: {issue.get('summary')}\n"
                    if issue.get('status'):
                        prompt += f"  Status: {issue.get('status')}\n"
                    if issue.get('description'):
                        desc_preview = issue['description'][:200] + "..." if len(issue['description']) > 200 else issue['description']
                        prompt += f"  Description: {desc_preview}\n"
                    prompt += "\n"

            # Show caused_by issues (root cause context)
            caused_by = linked_info.get('caused_by', [])
            if caused_by:
                prompt += f"\n**🐛 Caused By ({len(caused_by)} issue{'s' if len(caused_by) > 1 else ''}):**\n"
                prompt += "Root cause issues that led to this ticket:\n\n"
                for issue in caused_by:
                    prompt += f"- **{issue.get('key')}**: {issue.get('summary')}\n"
                    if issue.get('description'):
                        desc_preview = issue['description'][:200] + "..." if len(issue['description']) > 200 else issue['description']
                        prompt += f"  Description: {desc_preview}\n"
                    prompt += "\n"

            # Show causes issues (validate the fix doesn't cause downstream issues)
            causes = linked_info.get('causes', [])
            if causes:
                prompt += f"\n**⚠️ Causes ({len(causes)} issue{'s' if len(causes) > 1 else ''}):**\n"
                prompt += "This ticket may cause these issues - validate fixes don't regress:\n\n"
                for issue in causes:
                    prompt += f"- **{issue.get('key')}**: {issue.get('summary')}\n"
                    if issue.get('description'):
                        desc_preview = issue['description'][:200] + "..." if len(issue['description']) > 200 else issue['description']
                        prompt += f"  Description: {desc_preview}\n"
                    prompt += "\n"

            prompt += "**Use linked issues to:**\n"
            if blocked_by:
                prompt += "- ⚠️ CRITICAL: Validate that blocking issues are resolved before testing\n"
                prompt += "- Understand prerequisites and API contracts from blocking tickets\n"
            if blocks:
                prompt += "- Test thoroughly - downstream work depends on this being correct\n"
                prompt += "- Consider how changes might affect dependent tickets\n"
            if caused_by:
                prompt += "- Ensure the root cause is actually fixed, not just symptoms\n"
            if causes:
                prompt += "- Validate that fixes don't introduce regressions in related areas\n"
            prompt += "- Test integration points between this ticket and linked dependencies\n"

        # Add Jira comments if available. Every comment carries its Jira id so
        # a case can cite the note it took its steps from (rule A).
        if comments:
            from .evidence_checks import primary_note_kind

            prompt += "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += "JIRA COMMENTS\n"
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += f"\nThe ticket's {len(comments)} comment(s), testing notes first. Read every one.\n\n"

            notes = []
            for i, comment in enumerate(comments, 1):
                author = comment.get('author', 'Unknown')
                body = comment.get('body', '')
                created = comment.get('created', '')
                cid = comment.get('id')
                kind = primary_note_kind(body)
                if kind and cid:
                    notes.append((cid, kind))

                # Testing notes are kept whole up to 12000 chars: every step in
                # one is something a case may need. Discussion is capped at 8000.
                cap = 12000 if kind else 8000
                body_preview = body[:cap] + "..." if len(body) > cap else body

                label = f"Comment {cid}" if cid else f"Comment {i}"
                tag = f" — PRIMARY SOURCE ({kind})" if kind else ""
                prompt += f"**{label} by {author}** (Posted: {created[:10] if created else 'Unknown date'}){tag}:\n"
                prompt += f"{body_preview}\n\n"

            if notes:
                listed = ", ".join(f"{cid} ({kind})" for cid, kind in notes)
                prompt += f"⚠️ REQUIRED — primary sources on this ticket: {listed}. Apply rule A: reuse their "
                prompt += "concrete environment, setup, trigger, verification and rollback steps in the matching "
                prompt += "cases, set `source_comment_ids` on every case that uses one, and record any point where "
                prompt += "your plan departs from a note in `note_disagreements`. A note's statement that the "
                prompt += "change is not deployed goes into `deployment_status` as deployed \"unknown\", dated with the "
                prompt += "comment's date — it is a point-in-time claim and never blocks a case.\n\n"
            prompt += "**Use these comments to:**\n"
            prompt += "- If a manual test plan is present, use it as the primary source of truth for test cases — preserve its structure, numbering, and coverage\n"
            prompt += "- Incorporate manually suggested test scenarios and edge cases\n"
            prompt += "- Address specific concerns or questions raised about testing\n"
            prompt += "- Include validation steps mentioned in the discussions\n"
            prompt += "- Consider any reproduction steps or test data mentioned\n\n"

        # Add resolved Slack discussions if available
        if slack_messages:
            prompt += "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += "SLACK DISCUSSIONS (LINKED IN TICKET)\n"
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += f"\nThe following {len(slack_messages)} Slack message(s) were linked from the ticket description or comments:\n\n"

            for i, msg in enumerate(slack_messages[:10], 1):
                author = _safe_get(msg, "author", "Unknown") or "Unknown"
                text = _safe_get(msg, "text", "") or ""
                url = _safe_get(msg, "url", "")
                # Cap each message to keep prompt size predictable; callers should
                # still include the URL so testers can read the full thread if needed.
                text_preview = text[:2000] + "..." if len(text) > 2000 else text
                prompt += f"**Slack message {i} by {author}:**\n"
                prompt += f"{text_preview}\n"
                if url:
                    prompt += f"(source: {url})\n"
                prompt += "\n"

            prompt += "**Use these Slack messages to:**\n"
            prompt += "- Incorporate edge cases, scenarios, or constraints raised in discussion\n"
            prompt += "- Treat them as supplementary context; the ticket itself remains the source of truth\n\n"

        if seed_regressions:
            prompt += "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += "PRIOR REGRESSION TESTS (FROM RELATED BUG LENS ANALYSES)\n"
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += (
                "\nThe following regression tests were proposed by Bug Lens for prior "
                "tickets under the same parent/Epic. Treat them as candidate seeds for "
                "this ticket's regression coverage:\n\n"
            )
            for entry in seed_regressions[:5]:
                src = ", ".join(entry.get("source_ticket_keys") or [])
                tests = entry.get("regression_tests") or []
                prompt += f"**From {src}:**\n"
                for t in tests[:8]:
                    if isinstance(t, str) and t.strip():
                        prompt += f"- {t.strip()}\n"
                prompt += "\n"
            prompt += "**How to use these:**\n"
            prompt += "- Include any that remain relevant to this ticket's surface area, adapted as needed for this ticket's specifics.\n"
            prompt += "- Skip ones that are clearly unrelated to this ticket's behavior.\n"
            prompt += "- Prefer adding them under the regression checklist rather than happy-path or edge cases.\n\n"

        if bounce_history:
            prompt += "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += "PRIOR QA / UAT BOUNCE-BACK HISTORY\n"
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += (
                "\nThis ticket was previously moved forward (e.g. to QA, UAT, or Testing) "
                "and then sent back to an earlier workflow state. Each entry below is a "
                "regression-prone moment that the test plan MUST cover explicitly.\n\n"
            )
            prompt += _render_bounce_entries(bounce_history[:5])
            prompt += _BOUNCE_USAGE_GUIDANCE

        if has_images:
            prompt += "\n**Note:** Screenshots or mockups are attached. Use them to understand the UI requirements and generate specific visual test cases.\n"

        # Add repository context if available (Phase 4: Repository Documentation)
        if development_info and development_info.get("repository_context"):
            repo_context = development_info["repository_context"]
            prompt += "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += "PROJECT DOCUMENTATION\n"
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"

            readme = repo_context.get("readme_content")
            if readme:
                # Include README (truncate if very long)
                readme_preview = readme[:2000] + "..." if len(readme) > 2000 else readme
                prompt += f"\n**README.md:**\n{readme_preview}\n"

            test_examples = repo_context.get("test_examples")
            if test_examples:
                prompt += f"\n**Test File Examples Found:**\n"
                for test_file in test_examples[:5]:
                    prompt += f"- {test_file}\n"
                prompt += "\nUse these test patterns and project documentation to generate specific test cases that match this project's structure and conventions.\n"

            # Existing unit/spec sources — let the planner flag cases that
            # automated tests already cover so QA can skip them.
            unit_test_sources = repo_context.get("unit_test_sources")
            if unit_test_sources:
                prompt += "\n**Sample test files from the repo (style reference):**\n"
                prompt += (
                    "These show the project's test conventions. They are the first part "
                    "of a few files only, so they are NOT evidence of coverage: a case may "
                    "be marked `covered_by_unit_test` only from a test file shown in full "
                    "under \"Tests, CI and build\" (rules C and D).\n\n"
                )
                for src in unit_test_sources[:3]:
                    path = src.get("path", "")
                    content = src.get("content", "")
                    prompt += f"--- {path} ---\n{content}\n\n"

        # Add UI/simulator testing context if available.
        # These files are present on repos that use the simulator-testing skill pattern
        # (e.g. agent-calculator). Silently skipped for repos that don't have them.
        if development_info and development_info.get("repository_context"):
            repo_context = development_info["repository_context"]
            screen_guide = repo_context.get("screen_guide")
            testid_reference = repo_context.get("testid_reference")

            if screen_guide or testid_reference:
                prompt += "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                prompt += "UI NAVIGATION CONTEXT\n"
                prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                prompt += "\nThis app has stable testID identifiers on every interactive element. "
                prompt += "Use these in your test steps instead of generic descriptions.\n"
                prompt += "Example: write 'tap `price-input`' not 'tap the price field'.\n"

                if screen_guide:
                    # Include the navigation structure + first portion of screen descriptions.
                    # The full guide can be long; 4000 chars covers the structure overview
                    # and the most-tested screens.
                    guide_preview = screen_guide[:4000] + "\n...(truncated)" if len(screen_guide) > 4000 else screen_guide
                    prompt += f"\n**Screen Navigation Guide:**\n{guide_preview}\n"

                if testid_reference:
                    # Full reference maps every testID to its screen.
                    # 5000 chars covers the vast majority of screens.
                    ref_preview = testid_reference[:5000] + "\n...(truncated)" if len(testid_reference) > 5000 else testid_reference
                    prompt += f"\n**Available TestIDs by Screen:**\n{ref_preview}\n"

                prompt += "\n**Rules when using this context:**\n"
                prompt += "- Reference testIDs with backticks in action steps: `button-testid`\n"
                prompt += "- Only reference testIDs that appear in the list above\n"
                prompt += "- Use exact screen names from the guide for navigation steps\n"
                prompt += "- If a flow requires screens not in the guide, describe them generically\n"
                # The reference is auto-generated and NOT exhaustive: its
                # extractor drops any testID written as a conditional
                # expression, so real shipping controls are missing from it
                # (agent-calculator's play/pause button among them). Telling
                # the model otherwise made every inference from the file
                # unsound in both directions — it licensed "not listed, so it
                # doesn't exist", which is exactly the reasoning that would
                # delete a real control. Presence is proof; absence is a
                # prompt to go and check the diff.
                prompt += "- ⚠️ THE TESTID REFERENCE IS STRONG BUT INCOMPLETE EVIDENCE: it is auto-generated and misses elements whose testID is built conditionally. If an element IS listed, it exists — use that testID. If an element is NOT listed, treat that as a reason to look for it in the PR diff, the screen guide, or a screenshot before using it; if you can't find it in any of those either, do NOT invent steps for it, regardless of what domain knowledge suggests.\n"
                prompt += "- ⚠️ FORM FIELD COMPLETENESS: when writing form-filling steps, cross-check EVERY field against the testID reference. If you cannot find a matching testID for a field you are about to include, omit that step entirely.\n"

        # Context the ticket pointed at that we could not read. Naming it beats
        # writing around it: a plan built on half the sources reads exactly as
        # confident as one built on all of them.
        if context_gaps:
            prompt += "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += "CONTEXT THIS TICKET LINKS THAT COULD NOT BE READ\n"
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            for gap in context_gaps:
                prompt += f"- {gap}\n"
            prompt += (
                "Do NOT guess what these said. Where a case would have depended "
                "on one of them, write the case and say in `expected` that the "
                "source was unavailable and the tester must read it themselves. "
                "Add a line to `risks_and_gaps` naming what could not be read.\n"
            )

        # No PR of this ticket's own: the ACs are the spec. Without this the
        # model either wrote nothing (SK-2627) or, before the no-source guard,
        # speculated about UI it could not see (SK-2609).
        spec_only = development_info.get("spec_only") if development_info else None
        if spec_only:
            borrowed = spec_only.get("borrowed_from") or []
            prompt += "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += "NO PULL REQUEST OF THIS TICKET'S OWN — WRITE FROM THE ACCEPTANCE CRITERIA\n"
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            if spec_only.get("doc_links"):
                links = "\n".join(f"  - {u}" for u in spec_only["doc_links"])
                prompt += (
                    "This ticket's deliverable is a document, not code: it has no PR "
                    "anywhere, and it links the doc:\n" + links + "\n"
                    "Write the plan as a review of that doc. Cases open the doc (the "
                    "link above) and check, one case per item the description, its "
                    "acceptance criteria and the comments ask for: the section or "
                    "change is present where the ticket says; its content says what "
                    "the ticket asks (quote the ask in `expected`, "
                    "`expected_verified: false`); every link, code sample and name it "
                    "gives resolves or matches what it points to; and anything a comment "
                    "says is still to do (e.g. a table of contents refresh) is done. "
                    "Use the description and comments as the spec; where a Confluence "
                    "page body is supplied below, check against it, otherwise the "
                    "tester reads the doc. Do NOT write app, API or device steps unless "
                    "an AC asks for one.\n"
                )
            elif spec_only.get("spike") and not spec_only.get("ac_count"):
                prompt += (
                    "This ticket is a Spike with no merged or open PR and no written "
                    "acceptance criteria. Its deliverable is the outcome its description "
                    "and comments state (a finding, a proof of concept, a dashboard, a "
                    "document, a decision). Write cases that check that outcome exists and "
                    "says or does what the description and comments ask, one per stated "
                    "outcome or question, and take each case's `expected` from that text "
                    "(`expected_verified: false`). If no outcome is stated, write one "
                    "case asking the owner for it and add a `grounding_warnings` entry.\n"
                )
            else:
                prompt += (
                    "This ticket has no merged or open PR. Its acceptance criteria are the "
                    "specification: write a case for every AC, and take each case's "
                    "`expected` from the AC text (`expected_verified: false`).\n"
                )
            if borrowed:
                prompt += (
                    f"The PRs listed belong to sibling tickets ({', '.join(borrowed)}). "
                    "Use them to name real controls and to check behaviour, but only "
                    "where a diff actually shows it.\n"
                )
            else:
                prompt += "No implementation is available to read.\n"
            prompt += (
                "- Do NOT invent element names, URLs, routes or copy that are not in an "
                "AC or a diff.\n"
                "- For every AC whose behaviour you cannot find in any supplied diff — a "
                "link target, an email template, a redirect — keep the case, set "
                "`needs_manual_verification: true`, and add a `grounding_warnings` entry "
                "for that AC saying it cannot be verified from source and naming the "
                "code that would have to be read (e.g. the email template that renders "
                "the button). Silence here is the failure: an AC with no case and no "
                "warning reads as covered.\n"
            )

        # The ticket linked a design we could not read. Say so loudly: silence
        # here produces a plan with no visual checks, indistinguishable from a
        # plan for a ticket that never had a design.
        if development_info and development_info.get("figma_unavailable"):
            prompt += "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += "DESIGN SPECIFICATIONS — UNAVAILABLE\n"
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += (
                "This ticket links a design, and it could not be fetched (expired "
                "token, rate limit, or no access). You have NOT seen the design.\n"
                "- Do NOT write any case asserting that something matches the "
                "mocks, or describing what the design specifies. You do not know.\n"
                "- Where a case would have compared against the design, still "
                "write it, and say plainly in `expected` that the design was "
                "unavailable and the tester must open it themselves to judge.\n"
                "- Add a line to `risks_and_gaps` recording that visual fidelity "
                "could not be covered because the design could not be read.\n"
            )

        # Add Figma design context if available (Phase 5)
        if development_info and development_info.get("figma_context"):
            figma_context = development_info["figma_context"]
            prompt += "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += "DESIGN SPECIFICATIONS (FIGMA)\n"
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            file_name = _safe_get(figma_context, 'file_name', 'Unknown')
            prompt += f"\n**Design File:** {file_name}\n"
            node_name = _safe_get(figma_context, 'node_name', None)
            if node_name:
                # Only the frame the ticket links was read, not the whole file.
                prompt += f"**Linked Frame:** {node_name} (the screens below are inside it)\n"

            # Add frames/screens (limit to 30)
            frames = _safe_get(figma_context, "frames", [])
            if frames:
                prompt += f"\n**Screens/Frames ({len(frames)}):**\n"
                for frame in frames[:30]:
                    frame_name = _safe_get(frame, "name", "Unknown")
                    frame_type = _safe_get(frame, "type", "FRAME")
                    prompt += f"- {frame_name} ({frame_type})\n"

            # Add components (limit to 20)
            components = _safe_get(figma_context, "components", [])
            if components:
                prompt += f"\n**UI Components ({len(components)}):**\n"
                for comp in components[:20]:
                    comp_name = _safe_get(comp, "name", "Unknown")
                    comp_desc = _safe_get(comp, "description", None)
                    comp_info = f"- {comp_name}"
                    if comp_desc:
                        comp_info += f": {comp_desc}"
                    prompt += comp_info + "\n"

            prompt += "\n**Use this design context to:**\n"
            prompt += "- Reference actual screen names and UI component names from Figma\n"
            prompt += "- Generate UI-specific test cases using exact component names\n"
            prompt += "- Create visual validation tests for each screen/frame\n"
            prompt += "- Ensure test steps match the design specifications\n"

        # Add development information if available
        if development_info:
            prompt += "\n━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += "DEVELOPMENT ACTIVITY\n"
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += "\nThe following development work has been completed for this ticket:\n"

            pull_requests = development_info.get("pull_requests", [])
            if pull_requests:
                prompt += f"\n**Pull Requests ({len(pull_requests)}):**\n"
                # Pull requests closed without merging are filtered out
                # upstream (src/app/source_grounding.py) and never reach
                # this prompt. What survives is merged (authoritative) or
                # open (real, but still moving) — and the model has to be
                # told which, because a case written against an open PR
                # can go stale between generation and execution.
                unmerged = [
                    pr for pr in pull_requests
                    if not _pr_has_landed(pr)
                ]
                # Full files share one per-ticket budget across the PRs that
                # carry them, so a ticket with four PRs costs no more than one.
                full_file_prs = sum(
                    1 for pr in pull_requests
                    if any(f.get("full_content") for f in pr.get("files_changed") or [])
                )
                for pr in pull_requests:
                    landed = _pr_has_landed(pr)
                    state_label = (
                        "MERGED — this code shipped; treat it as authoritative"
                        if landed
                        else "NOT YET MERGED — this code is proposed and can still change "
                             "before it lands"
                    )
                    prompt += f"- **{pr.get('title', 'Untitled PR')}** ({state_label})\n"
                    if pr.get("borrowed_from"):
                        prompt += (
                            f"  Belongs to sibling ticket {pr['borrowed_from']}, not this "
                            "one — it may implement this ticket's behaviour; cite it only "
                            "where its diff actually shows that behaviour.\n"
                        )
                        if pr.get("borrow_reason"):
                            prompt += f"  Borrowed because: {pr['borrow_reason']}\n"
                    if pr.get('source_branch'):
                        prompt += f"  Branch: {pr.get('source_branch')}\n"

                    # Add GitHub PR description if available (Phase 3a)
                    gh_desc = pr.get('github_description')
                    if gh_desc:
                        # Truncate long descriptions
                        desc_preview = gh_desc[:1500] + "..." if len(gh_desc) > 1500 else gh_desc
                        prompt += f"  PR Description: {desc_preview}\n"

                    # Add code changes summary if available (Phase 3a)
                    files_changed = pr.get('files_changed')
                    if files_changed:
                        total_additions = pr.get('total_additions', 0)
                        total_deletions = pr.get('total_deletions', 0)
                        prompt += f"  📊 Code Changes: {len(files_changed)} files modified (+{total_additions}/-{total_deletions})\n"

                        # Show modified files (limit to 15 most significant)
                        prompt += "  📁 Modified Files:\n"
                        sorted_files = sorted(files_changed, key=lambda f: f.get('changes', 0), reverse=True)
                        for file_change in sorted_files[:15]:
                            filename = file_change.get('filename', 'unknown')
                            status = file_change.get('status', 'modified')
                            additions = file_change.get('additions', 0)
                            deletions = file_change.get('deletions', 0)

                            status_icon = {
                                "added": "✨",
                                "modified": "📝",
                                "removed": "🗑️",
                                "renamed": "📛",
                            }.get(status, "📄")

                            prompt += f"     {status_icon} {filename} (+{additions}/-{deletions})\n"

                        if len(files_changed) > 15:
                            prompt += f"     ... and {len(files_changed) - 15} more files\n"

                        # Show actual diff patches for runtime source files.
                        # Capped at 16000 chars total / 4000 chars per file so the prompt
                        # stays manageable while still exposing what was actually implemented.
                        files_with_patches = [f for f in sorted_files if f.get('patch')]
                        if files_with_patches:
                            prompt += "\n  📋 Key Code Changes (runtime files only):\n"
                            budgeted = allocate_patch_budget(
                                files_with_patches, total_budget=PATCH_BUDGET_SINGLE[0], per_file_cap=PATCH_BUDGET_SINGLE[1])
                            for fname, patch, was_cut in budgeted:
                                if was_cut:
                                    patch += "\n     ...(truncated)"
                                prompt += f"\n  --- {fname} ---\n"
                                for line in patch.split('\n'):
                                    prompt += f"  {line}\n"
                            note = omitted_note(files_with_patches, budgeted)
                            if note:
                                prompt += f"\n  {note}\n"
                            prompt += "\n  ⚠️ REQUIRED: Read these diffs carefully and generate test cases for every new behaviour they introduce — especially new data sources, new fields, new API calls, and new conditional logic.\n"
                            prompt += "  ⚠️ REQUIRED: For every API endpoint, handler, or shared helper modified above, enumerate OTHER plausible callers/surfaces that hit the same code (see 'API SURFACE PARITY' below). A diff-only view will not show sibling callers in unmodified files — name them explicitly and generate a test per surface. If a sibling surface is plausible but unverifiable in the diff, write the test against the user-facing flow AND add a `grounding_warning` entry.\n"

                        full_text = render_full_files(
                            files_changed,
                            total_budget=settings.full_file_budget_chars // max(1, full_file_prs),
                        ) if full_file_prs else ""
                        if full_text:
                            prompt += (
                                "\n  📄 Changed files in full, as they stand after this PR "
                                "(line-numbered):\n"
                            )
                            for line in full_text.split("\n"):
                                prompt += f"  {line}\n"
                            prompt += (
                                "\n  ⚠️ REQUIRED: Take expected results — status codes, error "
                                "messages, labels, which guard runs first — from these files, and "
                                "cite the exact line in `expected_source` (file:line). Do not mark "
                                "an expected result unverified when the line that produces it is "
                                "shown above.\n"
                            )

                        prompt += "\n"

                    # Add PR comments if available (Phase 3b)
                    comments = pr.get('comments')
                    if comments:
                        prompt += f"  💬 PR Discussion ({len(comments)} comments):\n"
                        # Show most recent/relevant comments (limit to 10)
                        for comment in comments[:10]:
                            author = comment.get('author', 'unknown')
                            body = comment.get('body', '')
                            comment_type = comment.get('comment_type', 'conversation')

                            # Truncate long comments
                            body_preview = body[:200] + "..." if len(body) > 200 else body

                            # Format differently for review comments (they have file context)
                            icon = "📝" if comment_type == "review_comment" else "💬"
                            prompt += f"     {icon} @{author}: {body_preview}\n"

                        if len(comments) > 10:
                            prompt += f"     ... and {len(comments) - 10} more comments\n"

                        prompt += "\n"
                        prompt += "  ⚠️ REQUIRED: Generate specific test cases from the PR discussion above:\n"
                        prompt += "     - Each concern or question raised by a reviewer → create a test case that validates it\n"
                        prompt += "     - Each edge case or gotcha mentioned → create a test case that exercises it\n"
                        prompt += "     - Each bug or unexpected behavior noted → create a test case that catches regression\n"

            deploy_text = render_deploy_state(development_info.get("deploy_state") or [])
            if deploy_text:
                prompt += "\n**Deployment state — which environment runs which PR:**\n"
                prompt += deploy_text + "\n"
                prompt += f"⚠️ REQUIRED: {DEPLOY_STATE_GUIDANCE}\n"
            else:
                prompt += (
                    "\n**Deployment state:** not read — no deployment source is configured for "
                    "this repo, so deployment is unknown (`deployment_status` deployed \"unknown\"). "
                    "Apply rule B: every case that needs a deployed environment starts with a step "
                    "that checks the merged commit is running there, and says how. No case is "
                    "blocked on deployment, whatever a comment says.\n"
                )

            # Rules C, D, F: the test code itself, and what CI and the build
            # actually do — read at the merge commit by evidence_checks.
            repo_evidence = development_info.get("repo_evidence")
            if repo_evidence:
                prompt += "\n**Tests, CI and build — read from the repo at the merge commit:**\n"
                prompt += render_repo_evidence(repo_evidence) + "\n"
                prompt += (
                    "⚠️ REQUIRED: apply rules C, D and F to the facts above. A case is "
                    "`covered_by_unit_test` only if a test in a file shown above asserts its exact "
                    "condition AND that file's CI status is RUNS. State every BUILD/CI FACT that "
                    "bears on a case in that case, and never describe what ships in a way these facts "
                    "contradict.\n"
                )

            # Rule E: every requirement the ticket states, to be checked against the diff.
            requirements = development_info.get("requirements")
            if requirements:
                prompt += "\n**Requirements stated by the ticket — check each against the merged diff (rule E):**\n"
                for r in requirements:
                    prompt += f"- {r['id']} [{r['source']}]: \"{r['text']}\"\n"
                prompt += (
                    "⚠️ REQUIRED: return one `requirement_check` entry per id above. Unmet or "
                    "partly met items become the plan's Acceptance gaps section — never fold "
                    "them into regression items.\n"
                )

            flag_text = render_flag_state(development_info.get("flag_state") or [])
            if flag_text:
                prompt += "\n**Feature flags this ticket touches — what each environment serves:**\n"
                prompt += flag_text + "\n"
                prompt += f"⚠️ REQUIRED: {FLAG_STATE_GUIDANCE}\n"

            explore_text = render_findings(development_info.get("code_exploration"))
            if explore_text:
                prompt += "\n**Related code outside the PR diffs (read during exploration):**\n"
                prompt += explore_text + "\n"
                prompt += f"⚠️ REQUIRED: {EXPLORATION_GUIDANCE}\n"

            facts_text = render_source_facts(development_info.get("source_facts"))
            if facts_text:
                prompt += "\n" + facts_text + "\n"
                prompt += "⚠️ REQUIRED: apply 'CODE CLAIMS' below to every label, rule and token you cite.\n"

            # Add commit information
            commits = development_info.get("commits", [])
            if commits:
                prompt += f"\n**Commits ({len(commits)}):**\n"
                # Show first 10 commit messages to avoid overwhelming the prompt
                for commit in commits[:10]:
                    commit_msg = commit.get('message', 'No message').split('\n')[0]  # First line only
                    author = commit.get('author', 'Unknown')
                    prompt += f"- {commit_msg} (by {author})\n"
                if len(commits) > 10:
                    prompt += f"... and {len(commits) - 10} more commits\n"

            # Add branch information
            branches = development_info.get("branches", [])
            if branches:
                prompt += f"\n**Branches:**\n"
                for branch in branches:
                    prompt += f"- {branch}\n"

            if pull_requests and unmerged:
                prompt += (
                    "\n⚠️ GROUNDED IN UNMERGED CODE: "
                    f"{len(unmerged)} of the {len(pull_requests)} pull request(s) above "
                    "have not merged. Test cases derived from them describe proposed "
                    "behaviour, not shipped behaviour. Set `grounded_in_unmerged: true` "
                    "on every such case, so a tester who runs the plan after the PR "
                    "changes reads a mismatch as drift rather than as a defect.\n"
                )

            prompt += "\n**Use this development context to:**\n"
            prompt += "- Understand the project structure and architecture from the README documentation\n"
            prompt += "- Use project-specific terminology, UI component names, and navigation patterns from the documentation\n"
            prompt += "- Generate test steps with actual screen names, button labels, and menu items grounded in the PR diff or testID reference (see 'UI GROUNDING' below). If you can't find a UI element in either source, do not invent the label — flag it in `grounding_warnings`.\n"
            prompt += "- Infer what functionality was implemented from commit messages and PR titles\n"
            prompt += "- Analyze the modified files to identify which components/modules were changed\n"
            prompt += "- **FILTER OUT build-time changes**: Ignore ESLint configs, TypeScript configs, build tool settings, CI configs - focus ONLY on runtime code (UI components, API logic, business logic, data models)\n"
            prompt += "- Extract edge cases and gotchas mentioned in PR comments and code review discussions\n"
            prompt += "- Identify concerns, bugs, or scenarios discussed by developers during code review\n"
            prompt += "- Identify potential risk areas based on the type and scope of code changes\n"
            prompt += "- Generate specific test cases targeting the modified files and their dependencies\n"
            prompt += "- Focus testing on high-risk areas (authentication, payments, data handling, etc.)\n"
            prompt += "- Consider edge cases related to the specific code changes made\n"
            prompt += "- **Budget your output across all four required sections**: `happy_path`, `edge_cases`, `integration_tests`, and `regression_checklist` are ALL required — do not omit any to make room for more happy-path cases. Aim for one happy-path case per AC (combine ACs when a single flow exercises several). Trim repeated preamble (login, feature-flag setup) from individual steps and state preconditions once at the case level.\n"

        # Add user-provided context if available
        if testing_context.get("acceptanceCriteria"):
            prompt += f"\n**Acceptance Criteria:**\n{testing_context['acceptanceCriteria']}\n"

        if testing_context.get("specialInstructions"):
            prompt += f"\n**Special Testing Instructions:**\n{testing_context['specialInstructions']}\n"

        # Deliverable-classifier hint (injected by /generate-test-plan
        # before this call — see deliverable_classifier.format_deliverable_hint).
        # Present ONLY when the pre-plan classifier ran and returned a
        # non-unknown artifact type; absent otherwise so behaviour is
        # unchanged when the feature flag is off.
        if testing_context.get("deliverable_hint"):
            prompt += f"\n{testing_context['deliverable_hint']}\n"

        # A regeneration: the previous plan and its recorded QA marks, so cases
        # keep their ids (see services/plan_revision.render_previous_plan).
        if testing_context.get("previous_plan"):
            prompt += f"\n{testing_context['previous_plan']}\n"
        # Earlier tickets' failures on the same files, bounded and cited (see
        # services/regression_history.py). Hints for the regression checklist.
        if testing_context.get("regression_history"):
            prompt += f"\n{testing_context['regression_history']}\n"

        if _is_voice_ticket(summary, description):
            prompt += VOICE_TESTING_GUIDANCE

        if _is_observability_ticket(summary, description):
            prompt += OBSERVABILITY_TESTING_GUIDANCE

        fanout_ctx = detect_fanout(
            summary=summary,
            description=description,
            development_info=development_info,
            testing_context=testing_context,
        )
        if fanout_ctx is not None:
            prompt += render_fanout_guidance(fanout_ctx)

        # Security negative tests. Triggered by the DIFF, never by the AC or
        # the ticket text — see src/app/security_surfaces.py for why that
        # distinction is the whole rule. Returns None (and costs nothing) for
        # the great majority of tickets, which touch no risky surface.
        security_ctx = detect_security_surfaces(
            development_info=development_info,
        )
        if security_ctx is not None:
            prompt += render_security_guidance(security_ctx)

        # Product risk profile: QA-written knowledge the ticket can't carry.
        # Matched by linked repo or summary; see src/app/risk_profiles.py.
        prompt += render_risk_profile_guidance(
            match_profiles(summary=summary, development_info=development_info)
        )

        prompt += UI_GROUNDING_GUIDANCE
        prompt += CODE_CLAIMS_GUIDANCE
        prompt += API_SURFACE_PARITY_GUIDANCE

        # Copy-only shape rule. Single-ticket only: the budget is
        # "(this ticket's copy variants) + 4", which means nothing over a
        # batch that also carries a backend change, so
        # _build_multi_ticket_prompt deliberately does not inject it.
        # The block itself decides nothing — it hands the model the rule and
        # the extracted strings and makes the model classify. See
        # src/app/copy_only.py for why the verdict is not taken here.
        if settings.copy_only_rule_enabled:
            copy_ctx = detect_copy_only(summary, description, development_info)
            if copy_ctx is not None:
                prompt += render_copy_only_guidance(copy_ctx)

        return prompt

    def _build_multi_ticket_prompt(
        self,
        tickets: list[dict],
        has_images: bool = False,
        cross_project: dict | None = None,
    ) -> str:
        """Build a combined prompt for multiple related tickets sharing code changes.

        Tickets are reordered newest-first by the numeric suffix of the ticket
        key (e.g. SK-2194 before SK-2138) so the conflict-resolution rule
        ("newer ticket wins on AC conflicts") is unambiguous to both the LLM
        and any human reading the prompt log.
        """
        tickets = _sort_tickets_newest_first(tickets)
        ticket_keys = [t["ticket_key"] for t in tickets]
        keys_str = ", ".join(ticket_keys)
        recency_str = " > ".join(ticket_keys)  # newest > … > oldest

        prompt = f"""**Your Task:** Create a single, unified, deduplicated test plan covering the following related Jira tickets that share code changes: {keys_str}.{"  (screenshots/mockups attached)" if has_images else ""}

Treat all tickets as parts of one combined feature. Do NOT produce separate test plans — generate ONE plan that covers the full scope.

"""

        # ── AC coverage matrix (must come BEFORE per-ticket details) ─────────
        # Build a flat list of (ac_id, ac_text) the LLM must cover.
        ac_index: list[tuple[str, str]] = []  # [(ac_id, text), ...]
        per_ticket_acs: dict[str, list[tuple[str, str]]] = {}
        for ticket in tickets:
            key = ticket["ticket_key"]
            acs = ticket.get("acceptance_criteria") or []
            entries = [(f"{key}-AC{i}", ac) for i, ac in enumerate(acs, 1)]
            per_ticket_acs[key] = entries
            ac_index.extend(entries)

        if ac_index:
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += "ACCEPTANCE CRITERIA TO COVER (every ID below must appear in ≥1 test case's `covers_acs`)\n"
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            for key, entries in per_ticket_acs.items():
                if not entries:
                    continue
                prompt += f"**{key}:**\n"
                for ac_id, text in entries:
                    prompt += _format_ac_line(ac_id, text)
                prompt += "\n"
            prompt += (
                "Every AC ID above must appear in the `covers_acs` field of at least one test case "
                "(happy_path, edge_cases, or integration_tests). If a single test legitimately "
                "exercises multiple ACs, list all of their IDs. Do NOT drop ACs to reduce duplication.\n\n"
            )

            # ── Conflict resolution: newer ticket wins ──────────────────────
            if len(tickets) > 1:
                prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                prompt += "AC CONFLICT RESOLUTION — NEWER TICKET WINS\n"
                prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
                prompt += f"Ticket recency (newest → oldest): {recency_str}\n\n"
                prompt += (
                    "Two ACs from different tickets in this batch may describe the *same observable behaviour* "
                    "with *different requirements* (e.g. SK-2138-AC3 says 'modal stays open after Save' but "
                    "SK-2194-AC1 says 'modal closes after Save'). When that happens:\n\n"
                    "- The newer ticket's AC is the source of truth — write tests against IT, not the older one.\n"
                    "- Do NOT add the older (superseded) AC ID to any test case's `covers_acs`. It is overridden.\n"
                    "- Do NOT write a separate test for the older AC's behaviour — that behaviour no longer applies.\n"
                    "- Report the override in the top-level `superseded_acs` array: "
                    "`{loser_id: '<older AC ID>', winner_id: '<newer AC ID>', reason: '<one sentence>'}`.\n\n"
                    "Only flag a conflict when two ACs are about the *same observable behaviour* and *disagree*. "
                    "ACs that describe *different* behaviours are not conflicts — both must be tested.\n"
                    "ACs that say the *same* thing in different words are duplicates, not conflicts — cover them "
                    "with one test that tags both IDs in `covers_acs` (don't put them in `superseded_acs`).\n\n"
                )

        # ── Per-ticket summaries ──────────────────────────────────────────────
        for i, ticket in enumerate(tickets, 1):
            ticket_key = ticket["ticket_key"]
            summary = ticket["summary"]
            description = ticket.get("description")

            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += f"TICKET {i} OF {len(tickets)}: {ticket_key}\n"
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            prompt += f"**Summary:** {summary}\n\n"

            ticket_acs = per_ticket_acs.get(ticket_key) or []
            if ticket_acs:
                prompt += "**Acceptance Criteria:**\n"
                for ac_id, text in ticket_acs:
                    prompt += f"- {ac_id}: {text}\n"
                prompt += "\n"

            prompt += f"**Description:**\n{description if description else 'No description provided'}\n"

            parent_info = ticket.get("parent_info")
            if parent_info:
                prompt += f"\n**Parent Ticket:** {parent_info.get('key')} — {parent_info.get('summary')}\n"

            linked_info = ticket.get("linked_info")
            if linked_info:
                blocked_by = linked_info.get("blocked_by", [])
                if blocked_by:
                    prompt += f"**Blocked By:** {', '.join(b['key'] for b in blocked_by)}\n"

            comments = ticket.get("comments")
            if comments:
                # Every comment, with its id; testing notes nearly whole (rule A).
                # This used to be the first 3 at 300 characters, which no
                # testing note survives.
                from .evidence_checks import primary_note_kind

                prompt += f"\n**Comments ({len(comments)}, testing notes first):**\n"
                for comment in comments:
                    body = comment.get("body", "")
                    kind = primary_note_kind(body)
                    cap = 6000 if kind else 600
                    body_preview = body[:cap] + "..." if len(body) > cap else body
                    cid = comment.get("id")
                    label = f"comment {cid}" if cid else "comment"
                    tag = f" — PRIMARY SOURCE ({kind}); cite as source_comment_ids [\"{cid}\"]" if kind and cid else ""
                    prompt += f"- {label} @{comment.get('author', 'Unknown')}{tag}: {body_preview}\n"

            # Deliverable-classifier hint attached by the multi endpoint via
            # ticket["testing_context"]["deliverable_hint"]. Present only for
            # tickets whose deliverable lives OUTSIDE the running app; anchors
            # this ticket's cases to the classified surface without touching
            # sibling tickets in the batch.
            hint = (ticket.get("testing_context") or {}).get("deliverable_hint")
            if hint:
                prompt += f"\n{hint}\n"

            prompt += "\n"

        # ── Prior QA / UAT bounce-backs ───────────────────────────────────────
        # Pooled into one section rather than repeated per ticket: the usage
        # guidance is what drives behaviour and it only needs saying once, but
        # each entry stays labelled with its ticket key because a bounce reason
        # is only meaningful attached to the ticket that bounced.
        tickets_with_bounces = [t for t in tickets if t.get("bounce_history")]
        if tickets_with_bounces:
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += "PRIOR QA / UAT BOUNCE-BACK HISTORY\n"
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += (
                "\nThese tickets were previously moved forward (e.g. to QA, UAT, or "
                "Testing) and then sent back to an earlier workflow state. Each entry "
                "below is a regression-prone moment that the unified test plan MUST "
                "cover explicitly.\n\n"
            )
            for ticket in tickets_with_bounces:
                key = ticket["ticket_key"]
                bounces = ticket.get("bounce_history") or []
                prompt += f"**{key}** — {len(bounces)} prior bounce-back(s):\n\n"
                prompt += _render_bounce_entries(
                    bounces[:5], label_prefix=f"{key} bounce"
                )
            prompt += _BOUNCE_USAGE_GUIDANCE

        # ── Shared development activity ───────────────────────────────────────
        tickets_with_dev = [t for t in tickets if t.get("development_info")]
        if tickets_with_dev:
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += "SHARED DEVELOPMENT ACTIVITY\n"
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"

            for ticket in tickets_with_dev:
                dev_info = ticket["development_info"]
                ticket_key = ticket["ticket_key"]
                prompt += f"**{ticket_key} — Development:**\n"

                pull_requests = dev_info.get("pull_requests", [])
                for pr in pull_requests:
                    # Closed-unmerged PRs never reach this prompt (they are
                    # filtered in source_grounding); what is left is merged
                    # or still open, and the model must be able to tell.
                    state_label = (
                        "MERGED — authoritative"
                        if _pr_has_landed(pr)
                        else "NOT YET MERGED — proposed, can still change"
                    )
                    prompt += f"- PR: **{pr.get('title', 'Untitled')}** ({state_label})\n"
                    if pr.get("source_branch"):
                        prompt += f"  Branch: {pr['source_branch']}\n"
                    if pr.get("github_description"):
                        desc = pr["github_description"]
                        prompt += f"  PR Description: {desc[:200] + '...' if len(desc) > 200 else desc}\n"

                    files_changed = pr.get("files_changed")
                    if files_changed:
                        total_add = pr.get("total_additions", 0)
                        total_del = pr.get("total_deletions", 0)
                        prompt += f"  📊 {len(files_changed)} files (+{total_add}/-{total_del})\n"
                        sorted_files = sorted(files_changed, key=lambda f: f.get("changes", 0), reverse=True)
                        prompt += "  📁 Files:\n"
                        for fc in sorted_files[:10]:
                            icon = {"added": "✨", "modified": "📝", "removed": "🗑️", "renamed": "📛"}.get(fc.get("status", ""), "📄")
                            prompt += f"     {icon} {fc.get('filename', 'unknown')} (+{fc.get('additions', 0)}/-{fc.get('deletions', 0)})\n"
                        if len(files_changed) > 10:
                            prompt += f"     ... and {len(files_changed) - 10} more files\n"

                        # Code diffs — smaller budget per ticket in multi-ticket mode
                        files_with_patches = [f for f in sorted_files if f.get("patch")]
                        if files_with_patches:
                            prompt += "\n  📋 Key Code Changes:\n"
                            total_patch_chars = 0
                            budgeted = allocate_patch_budget(
                                files_with_patches, total_budget=PATCH_BUDGET_MULTI[0], per_file_cap=PATCH_BUDGET_MULTI[1])
                            for fname, patch, was_cut in budgeted:
                                if was_cut:
                                    patch += "\n     ...(truncated)"
                                prompt += f"\n  --- {fname} ---\n"
                                for line in patch.split("\n"):
                                    prompt += f"  {line}\n"
                            note = omitted_note(files_with_patches, budgeted)
                            if note:
                                prompt += f"\n  {note}\n"
                            prompt += "\n  ⚠️ REQUIRED: Read these diffs and generate test cases for every new behaviour introduced.\n"
                            prompt += "  ⚠️ REQUIRED: For every API endpoint or shared helper modified above, enumerate OTHER plausible callers/surfaces (see 'API SURFACE PARITY' below) and generate a test per surface. Sibling callers in unmodified files will NOT appear in the diff — name them explicitly. If a sibling is plausible but unverifiable, add a `grounding_warning` entry.\n"

                        prompt += "\n"

                    pr_comments = pr.get("comments")
                    if pr_comments:
                        prompt += f"  💬 PR Discussion ({len(pr_comments)} comments):\n"
                        for comment in pr_comments[:5]:
                            body = comment.get("body", "")
                            body_preview = body[:150] + "..." if len(body) > 150 else body
                            icon = "📝" if comment.get("comment_type") == "review_comment" else "💬"
                            prompt += f"     {icon} @{comment.get('author', 'unknown')}: {body_preview}\n"
                        prompt += "\n"

                commits = dev_info.get("commits", [])
                if commits:
                    prompt += f"  Commits ({len(commits)}):\n"
                    for commit in commits[:5]:
                        msg = commit.get("message", "No message").split("\n")[0]
                        prompt += f"  - {msg}\n"

                prompt += "\n"

            # Source facts are read once for the batch and attached to every
            # ticket's development_info; render them once.
            batch_facts = next((t["development_info"].get("source_facts") for t in tickets_with_dev
                                if t["development_info"].get("source_facts")), None)
            facts_text = render_source_facts(batch_facts)
            if facts_text:
                prompt += "\n" + facts_text + "\n"
                prompt += "⚠️ REQUIRED: apply 'CODE CLAIMS' below to every label, rule and token you cite.\n\n"

            # UI navigation context — use first ticket that has it
            for ticket in tickets_with_dev:
                dev_info = ticket["development_info"]
                repo_context = dev_info.get("repository_context")
                if not repo_context:
                    continue
                screen_guide = repo_context.get("screen_guide")
                testid_reference = repo_context.get("testid_reference")
                if screen_guide or testid_reference:
                    prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    prompt += "UI NAVIGATION CONTEXT\n"
                    prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
                    prompt += "\nThis app has stable testID identifiers. Use them in test steps instead of generic descriptions.\n"
                    if screen_guide:
                        guide_preview = screen_guide[:3000] + "\n...(truncated)" if len(screen_guide) > 3000 else screen_guide
                        prompt += f"\n**Screen Navigation Guide:**\n{guide_preview}\n"
                    if testid_reference:
                        ref_preview = testid_reference[:3000] + "\n...(truncated)" if len(testid_reference) > 3000 else testid_reference
                        prompt += f"\n**Available TestIDs:**\n{ref_preview}\n"
                    # See the note on the same claim in _build_prompt: the
                    # generated reference is incomplete, so absence from it is
                    # a prompt to check the diff, not a proof of non-existence.
                    prompt += "\n⚠️ THE TESTID REFERENCE IS STRONG BUT INCOMPLETE EVIDENCE: it is auto-generated and misses elements whose testID is built conditionally. Listed means it exists. Not listed means check the PR diff or screen guide before using it — and if it isn't there either, do NOT invent steps for it.\n"
                break

        # ── Evidence: deployment, tests/CI/build, requirements (rules B–F) ──
        evidence_text = _render_batch_evidence(tickets)
        if evidence_text:
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += "EVIDENCE — DEPLOYMENT, TESTS, CI AND BUILD, REQUIREMENTS\n"
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            prompt += evidence_text + "\n\n"

        # ── Cross-project seams ───────────────────────────────────────────────
        if cross_project and (cross_project.get("verified_seams") or cross_project.get("suspected_seams")):
            verified = cross_project.get("verified_seams") or []
            suspected = cross_project.get("suspected_seams") or []
            repos = cross_project.get("repos") or []
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            prompt += "CROSS-PROJECT INTEGRATION SEAMS\n"
            prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
            if repos:
                prompt += f"Repositories in this batch: {', '.join(repos)}\n\n"
            if verified:
                prompt += "**Verified seams** (producer and consumer both located in the diffs):\n"
                for s in verified:
                    p = s.get("producer") or {}
                    c = s.get("consumer") or {}
                    kind = s.get("kind", "?")
                    ident = s.get("identifier", "?")
                    prompt += (
                        f"- [{kind}] `{ident}`\n"
                        f"    producer: {p.get('repo', '?')} · {p.get('file', '?')}:{p.get('line', '?')}\n"
                        f"    consumer: {c.get('repo', '?')} · {c.get('file', '?')}:{c.get('line', '?')}\n"
                    )
                prompt += "\n"
            if suspected:
                prompt += "**Suspected seams** (only one side located in the diffs — the other side is in an unmodified file or runtime-resolved):\n"
                for s in suspected:
                    kind = s.get("kind", "?")
                    ident = s.get("identifier", "?")
                    p = s.get("producer")
                    c = s.get("consumer")
                    if p:
                        prompt += (
                            f"- [{kind}] `{ident}` — producer-only: {p.get('repo', '?')} · {p.get('file', '?')}:{p.get('line', '?')} (no matching consumer in the diffs)\n"
                        )
                    elif c:
                        prompt += (
                            f"- [{kind}] `{ident}` — consumer-only: {c.get('repo', '?')} · {c.get('file', '?')}:{c.get('line', '?')} (no matching producer in the diffs)\n"
                        )
                prompt += "\n"
            prompt += (
                "⚠️ REQUIRED: For every VERIFIED seam above, generate at least one "
                "`integration_tests` case with `cross_project: true` and a populated "
                "`seam` field. For every SUSPECTED seam, generate the test AND add a "
                "matching `grounding_warning` entry (use synthetic `ac_id: \"CROSS-1\"`, "
                "`CROSS-2`, … to satisfy the schema). See 'CROSS-PROJECT INTEGRATION' "
                "guidance below for the full rules.\n\n"
            )

        # ── Final instructions ────────────────────────────────────────────────
        prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        prompt += "INSTRUCTIONS\n"
        prompt += "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n\n"
        prompt += "Generate ONE unified test plan that covers all tickets above:\n"
        prompt += "- Treat all tickets as parts of a single combined feature\n"
        prompt += "- Merge test cases ONLY when the same user action covers multiple ACs — never drop an AC to reduce duplication\n"
        if ac_index:
            prompt += "- **REQUIRED:** Every AC ID listed under 'ACCEPTANCE CRITERIA TO COVER' must appear in at least one test case's `covers_acs` field — UNLESS the ID has been superseded by a newer ticket's AC (see 'AC CONFLICT RESOLUTION'). Superseded IDs are exempt from coverage and must be reported in the top-level `superseded_acs` array instead.\n"
            prompt += "- **REQUIRED:** If two ACs describe *different observable behaviours* — even within the same feature — they MUST have separate test cases. Examples: 'Add button adds PDF' and 'Preview opens overlay' are distinct user actions and need distinct tests; 'Save shows toast' and 'Save persists to file' verify different outcomes and need distinct tests. Do not collapse them into one case.\n"
            prompt += "- **REQUIRED:** `covers_acs` must contain only IDs that appear verbatim in the 'ACCEPTANCE CRITERIA TO COVER' list. Do not invent IDs (e.g. AC9 when only 8 ACs exist), do not renumber, do not guess. The ID you tag must match a test whose steps and expected result actually verify that AC's wording.\n"
        prompt += "- Prioritise integration tests that cover how the tickets interact\n"
        prompt += "- Use shared development context to understand the full scope of changes\n"
        prompt += "- **FILTER OUT build-time changes**: focus ONLY on runtime behaviour\n"
        prompt += "- **Ground every named UI element** in the PR diff, testID reference, or attached screenshots (see 'UI GROUNDING' below). If you can't, flag the test in `grounding_warnings` rather than inventing a label that may not ship.\n"
        prompt += "- **Budget your output**: aim for ONE `happy_path` case per AC (combine ACs into the same case when one user flow exercises several). Additional scenarios — boundary values, error paths, permission/feature-flag variants — belong in `edge_cases`, not duplicated happy paths. `edge_cases`, `integration_tests`, and `regression_checklist` are all REQUIRED sections; do not omit them to make room for more happy paths.\n"
        prompt += "- **Trim step preambles**: state the precondition once per case (e.g. 'On a buyer forms file with feature flags enabled') and skip repeating login/flag steps in every test — they cost output budget and add nothing for the tester.\n"
        if cross_project and (cross_project.get("verified_seams") or cross_project.get("suspected_seams")):
            prompt += "- **CROSS-PROJECT MODE ACTIVE**: The tickets span multiple repositories. Every verified seam in the 'CROSS-PROJECT INTEGRATION SEAMS' section must have at least one `integration_tests` case with `cross_project: true` and a populated `seam` field. Suspected seams require both a test case AND a `grounding_warning` entry (use `ac_id: \"CROSS-<n>\"`). Also echo the seam catalog in `cross_project_summary`. See 'CROSS-PROJECT INTEGRATION' guidance below for the full rules.\n"

        if has_images:
            prompt += "\n**Note:** Screenshots or mockups from one or more tickets are attached. Use them for UI-specific test cases.\n"

        if any(_is_voice_ticket(t.get("summary"), t.get("description")) for t in tickets):
            prompt += VOICE_TESTING_GUIDANCE

        if any(_is_observability_ticket(t.get("summary"), t.get("description")) for t in tickets):
            prompt += OBSERVABILITY_TESTING_GUIDANCE

        # Fire the shared-component fan-out block once for the batch if ANY
        # ticket in the bundle implicates a shared component without scoping
        # to a role. The block is per-batch (not per-ticket) because it
        # governs the SHAPE of the plan (per-role cases + negative-space
        # checks), which the LLM emits once for the whole batch.
        merged_fanout = _merge_fanout_contexts(
            detect_fanout(
                summary=t.get("summary"),
                description=t.get("description"),
                development_info=t.get("development_info"),
                testing_context=t.get("testing_context") or {},
            )
            for t in tickets
        )
        if merged_fanout is not None:
            prompt += render_fanout_guidance(merged_fanout)

        # Security negative tests, once for the batch over the union of its
        # diffs. Same reason the fan-out block is per-batch: it governs the
        # shape of a section the model emits once for the whole plan.
        security_ctx = detect_security_surfaces(
            development_info=merge_development_infos(
                t.get("development_info") for t in tickets
            ),
        )
        if security_ctx is not None:
            prompt += render_security_guidance(security_ctx)

        # Once for the batch, over every ticket: a profile matching any of
        # them governs the whole plan, which the model emits once.
        prompt += render_risk_profile_guidance(match_profiles_for_batch(tickets))

        prompt += UI_GROUNDING_GUIDANCE
        prompt += CODE_CLAIMS_GUIDANCE
        prompt += API_SURFACE_PARITY_GUIDANCE
        if cross_project and (cross_project.get("verified_seams") or cross_project.get("suspected_seams")):
            prompt += CROSS_PROJECT_GUIDANCE

        return prompt


class OllamaClient(LLMClient):
    """Ollama LLM client (local, free)."""

    def __init__(self):
        self.base_url = settings.ollama_base_url.rstrip("/")
        self.model = settings.llm_model

    async def generate_test_plan(
        self,
        ticket_key: str,
        summary: str,
        description: str | None,
        testing_context: dict,
        development_info: dict | None = None,
        images: list[tuple[str, str]] | None = None,
        comments: list[dict] | None = None,
        parent_info: dict | None = None,
        child_info: list[dict] | None = None,
        linked_info: dict | None = None,
        slack_messages: list[dict] | None = None,
        seed_regressions: list[dict] | None = None,
        bounce_history: list[dict] | None = None,
        context_gaps: list[str] | None = None,
    ) -> TestPlan:
        """Generate test plan using Ollama."""
        # Note: Ollama doesn't support vision yet, so images are ignored
        if images:
            print("Warning: Ollama does not support image analysis. Images will be ignored.")

        linked_specs, spec_gaps = await self._fetch_linked_specs(description, comments)
        all_gaps = list(context_gaps or []) + spec_gaps

        prompt = self._build_prompt(
            ticket_key, summary, description, testing_context, development_info, has_images=bool(images), comments=comments, parent_info=parent_info, child_info=child_info, linked_info=linked_info, slack_messages=slack_messages, seed_regressions=seed_regressions, bounce_history=bounce_history, linked_specs=linked_specs, context_gaps=all_gaps
        )

        try:
            async with httpx.AsyncClient(timeout=300.0) as client:
                response = await client.post(
                    f"{self.base_url}/api/generate",
                    json={
                        "model": self.model,
                        "prompt": prompt,
                        "format": "json",
                        "stream": False,
                        "options": {"temperature": 0.1},
                    },
                )
                response.raise_for_status()

                data = response.json()
                response_text = data.get("response", "")

                # Parse JSON response
                try:
                    test_plan_data = json.loads(response_text)
                except json.JSONDecodeError as e:
                    raise LLMError(
                        f"Failed to parse JSON response from Ollama: {e}",
                        error_type="service_unavailable"
                    ) from e

                test_plan_data = _scrub_test_plan_data(test_plan_data)

                return TestPlan(
                    happy_path=test_plan_data.get("happy_path", []),
                    edge_cases=test_plan_data.get("edge_cases", []),
                    regression_checklist=test_plan_data.get("regression_checklist", []),
                    integration_tests=test_plan_data.get("integration_tests", []),
                    security_negative_tests=test_plan_data.get("security_negative_tests", []),
                    superseded_acs=test_plan_data.get("superseded_acs") or None,
                    grounding_warnings=test_plan_data.get("grounding_warnings") or None,
                    risks_and_gaps=test_plan_data.get("risks_and_gaps") or None,
                    code_ticket_disagreements=test_plan_data.get("code_ticket_disagreements") or None,
                    code_review_checks=test_plan_data.get("code_review_checks") or None,
                    shared_preconditions=test_plan_data.get("shared_preconditions") or None,
                    environment_topology=test_plan_data.get("environment_topology") or None,
                    cross_project_summary=test_plan_data.get("cross_project_summary") or None,
                    uat_complexity=test_plan_data.get("uat_complexity") or None,
                    how_to_see_it=test_plan_data.get("how_to_see_it") or None,
                    copy_only=test_plan_data.get("copy_only") or None,
                    evidence_claims=_evidence_claims(test_plan_data),
                )

        except httpx.ConnectError as e:
            raise LLMError(
                f"Failed to connect to Ollama at {self.base_url}. Is Ollama running? Error: {e}",
                error_type="service_unavailable"
            ) from e
        except httpx.TimeoutException as e:
            raise LLMError(
                f"Ollama request timed out after 300s. Try a smaller model or increase timeout. Error: {e}",
                error_type="service_unavailable"
            ) from e
        except httpx.HTTPStatusError as e:
            raise LLMError(
                f"Ollama returned error status {e.response.status_code}: {e.response.text}",
                error_type="service_unavailable"
            ) from e

    async def generate_multi_ticket_test_plan(
        self,
        tickets: list[dict],
        images: list[tuple[str, str]] | None = None,
        cross_project: dict | None = None,
    ) -> TestPlan:
        """Generate a unified test plan for multiple related tickets using Ollama."""
        if images:
            print("Warning: Ollama does not support image analysis. Images will be ignored.")

        prompt = self._build_multi_ticket_prompt(tickets, has_images=False, cross_project=cross_project)

        try:
            async with httpx.AsyncClient(timeout=300.0) as client:
                response = await client.post(
                    f"{self.base_url}/api/generate",
                    json={
                        "model": self.model,
                        "prompt": prompt,
                        "format": "json",
                        "stream": False,
                        "options": {"temperature": 0.1},
                    },
                )
                response.raise_for_status()

                data = response.json()
                response_text = data.get("response", "")

                try:
                    test_plan_data = json.loads(response_text)
                except json.JSONDecodeError as e:
                    raise LLMError(
                        f"Failed to parse JSON response from Ollama: {e}",
                        error_type="service_unavailable"
                    ) from e

                test_plan_data = _scrub_test_plan_data(test_plan_data)

                return TestPlan(
                    happy_path=test_plan_data.get("happy_path", []),
                    edge_cases=test_plan_data.get("edge_cases", []),
                    regression_checklist=test_plan_data.get("regression_checklist", []),
                    integration_tests=test_plan_data.get("integration_tests", []),
                    security_negative_tests=test_plan_data.get("security_negative_tests", []),
                    superseded_acs=test_plan_data.get("superseded_acs") or None,
                    grounding_warnings=test_plan_data.get("grounding_warnings") or None,
                    risks_and_gaps=test_plan_data.get("risks_and_gaps") or None,
                    code_ticket_disagreements=test_plan_data.get("code_ticket_disagreements") or None,
                    code_review_checks=test_plan_data.get("code_review_checks") or None,
                    shared_preconditions=test_plan_data.get("shared_preconditions") or None,
                    environment_topology=test_plan_data.get("environment_topology") or None,
                    cross_project_summary=test_plan_data.get("cross_project_summary") or None,
                    uat_complexity=test_plan_data.get("uat_complexity") or None,
                    how_to_see_it=test_plan_data.get("how_to_see_it") or None,
                    copy_only=test_plan_data.get("copy_only") or None,
                    evidence_claims=_evidence_claims(test_plan_data),
                )

        except httpx.ConnectError as e:
            raise LLMError(
                f"Failed to connect to Ollama at {self.base_url}. Is Ollama running? Error: {e}",
                error_type="service_unavailable"
            ) from e
        except httpx.TimeoutException as e:
            raise LLMError(
                f"Ollama request timed out after 300s. Error: {e}",
                error_type="service_unavailable"
            ) from e
        except httpx.HTTPStatusError as e:
            raise LLMError(
                f"Ollama returned error status {e.response.status_code}: {e.response.text}",
                error_type="service_unavailable"
            ) from e

    async def generate_bug_analysis(
        self,
        ticket_key: str,
        summary: str,
        description: str | None,
        development_info: dict | None = None,
        comments: list[dict] | None = None,
        linked_info: dict | None = None,
        github_context: list[dict] | None = None,
        status: str | None = None,
        status_category: str | None = None,
    ) -> BugAnalysis:
        """Analyze a bug ticket using Ollama."""
        return await self._ollama_bug_analysis([{
            "ticket_key": ticket_key,
            "summary": summary,
            "description": description,
            "development_info": development_info,
            "comments": comments,
            "linked_info": linked_info,
            "github_context": github_context,
            "status": status,
            "status_category": status_category,
        }])

    async def generate_multi_bug_analysis(self, tickets: list[dict]) -> BugAnalysis:
        """Analyze multiple bug tickets using Ollama."""
        return await self._ollama_bug_analysis(tickets)

    async def summarize_ticket(self, summary: str, description: str | None) -> str:
        """Return a plain-language summary using Ollama."""
        desc_part = f"\n\nDescription:\n{description}" if description else ""
        prompt = (
            f"Summarize this Jira ticket in 2-3 plain sentences that a tester can quickly read. "
            f"Focus on what the feature/bug is, what it affects, and what a tester needs to know. "
            f"No jargon, no bullet points.\n\nTitle: {summary}{desc_part}"
        )
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await client.post(
                    f"{self.base_url}/api/generate",
                    json={
                        "model": self.model,
                        "prompt": prompt,
                        "stream": False,
                    },
                )
                response.raise_for_status()
                result = response.json()
                return result.get("response", "").strip()
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            raise LLMError(f"Cannot connect to Ollama at {self.base_url}", error_type="connection_failed") from e
        except httpx.HTTPStatusError as e:
            raise LLMError(f"Ollama returned error status {e.response.status_code}", error_type="service_unavailable") from e

    async def summarize_batch(self, tickets: list[dict]) -> dict:
        """Summarize a bundle of related tickets in one Ollama call."""
        if not tickets:
            return {"overview": "", "per_ticket": []}
        prompt = self._build_batch_summary_prompt(tickets)
        try:
            async with httpx.AsyncClient(timeout=120.0) as client:
                response = await client.post(
                    f"{self.base_url}/api/generate",
                    json={
                        "model": self.model,
                        "prompt": prompt,
                        "format": "json",
                        "stream": False,
                        "options": {"temperature": 0.3},
                    },
                )
                response.raise_for_status()
                raw = (response.json().get("response") or "").strip()
                return _parse_batch_summary_json(raw, tickets)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            raise LLMError(f"Cannot connect to Ollama at {self.base_url}", error_type="connection_failed") from e
        except httpx.HTTPStatusError as e:
            raise LLMError(f"Ollama returned error status {e.response.status_code}", error_type="service_unavailable") from e

    async def summarize_bounce_reason(
        self,
        from_status: str,
        to_status: str,
        reason_text: str,
    ) -> str:
        """One-sentence bounce-reason headline via Ollama."""
        prompt = self._build_bounce_reason_prompt(from_status, to_status, reason_text)
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                response = await client.post(
                    f"{self.base_url}/api/generate",
                    json={
                        "model": self.model,
                        "prompt": prompt,
                        "stream": False,
                        "options": {"temperature": 0.2},
                    },
                )
                response.raise_for_status()
                return (response.json().get("response") or "").strip()
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            raise LLMError(f"Cannot connect to Ollama at {self.base_url}", error_type="connection_failed") from e
        except httpx.HTTPStatusError as e:
            raise LLMError(f"Ollama returned error status {e.response.status_code}", error_type="service_unavailable") from e

    async def summarize_pr_changes(
        self,
        pr_title: str | None,
        files_changed: list[dict],
    ) -> str:
        """One-sentence follow-up-PR change summary via Ollama."""
        prompt = self._build_pr_changes_prompt(pr_title, files_changed)
        try:
            async with httpx.AsyncClient(timeout=90.0) as client:
                response = await client.post(
                    f"{self.base_url}/api/generate",
                    json={
                        "model": self.model,
                        "prompt": prompt,
                        "stream": False,
                        "options": {"temperature": 0.2},
                    },
                )
                response.raise_for_status()
                return (response.json().get("response") or "").strip()
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            raise LLMError(f"Cannot connect to Ollama at {self.base_url}", error_type="connection_failed") from e
        except httpx.HTTPStatusError as e:
            raise LLMError(f"Ollama returned error status {e.response.status_code}", error_type="service_unavailable") from e

    async def _ollama_bug_analysis(self, tickets: list[dict]) -> BugAnalysis:
        prompt = self._build_bug_analysis_prompt(tickets)
        schema = {
            "type": "object",
            "properties": {
                "bug_summary": {"type": "string"},
                "root_cause": {"type": "string"},
                "fix_status": {"type": "string", "enum": ["not_fixed", "in_testing", "fixed"]},
                "fix_explanation": {"type": "string"},
                "regression_tests": {"type": "array", "items": {"type": "string"}},
                "similar_patterns": {"type": "array", "items": {"type": "string"}},
                "fix_complexity": {"type": "string"},
                "fix_effort_estimate": {"type": "string"},
                "fix_complexity_reasoning": {"type": "string"},
                "affected_flow": {"type": "array", "items": {"type": "string"}},
                "scope_of_impact": {"type": "array", "items": {"type": "string"}},
                "why_tests_miss": {"type": "string"},
                "is_regression": {"type": "boolean"},
                "regression_introduced_by": {"type": "string"},
                "assumptions": {"type": "array", "items": {"type": "string"}},
                "open_questions": {"type": "array", "items": {"type": "string"}},
                "suspect_symbols": {"type": "array", "items": {"type": "string"}},
                "suspect_locations": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "line": {"type": "integer"},
                            "symbol": {"type": "string"},
                        },
                        "required": ["path", "line"],
                    },
                },
            },
        }
        full_prompt = BUG_LENS_SYSTEM_PROMPT + "\n\n" + prompt + "\n\nReturn ONLY valid JSON matching this schema: " + json.dumps(schema)

        try:
            async with httpx.AsyncClient(timeout=300.0) as client:
                response = await client.post(
                    f"{self.base_url}/api/generate",
                    json={
                        "model": self.model,
                        "prompt": full_prompt,
                        "format": "json",
                        "stream": False,
                        "options": {"temperature": 0.1},
                    },
                )
                response.raise_for_status()
                data = response.json()
                try:
                    parsed = json.loads(data.get("response", ""))
                except json.JSONDecodeError as e:
                    raise LLMError(f"Failed to parse JSON from Ollama: {e}", error_type="service_unavailable") from e

                return BugAnalysis(
                    bug_summary=parsed.get("bug_summary", ""),
                    root_cause=parsed.get("root_cause"),
                    fix_status=_normalize_fix_status(parsed.get("fix_status"), parsed.get("is_fixed")),
                    fix_explanation=parsed.get("fix_explanation"),
                    regression_tests=parsed.get("regression_tests", []),
                    similar_patterns=parsed.get("similar_patterns", []),
                    fix_complexity=parsed.get("fix_complexity"),
                    fix_effort_estimate=parsed.get("fix_effort_estimate"),
                    fix_complexity_reasoning=parsed.get("fix_complexity_reasoning"),
                    affected_flow=parsed.get("affected_flow"),
                    scope_of_impact=parsed.get("scope_of_impact"),
                    why_tests_miss=parsed.get("why_tests_miss"),
                    is_regression=parsed.get("is_regression"),
                    regression_introduced_by=parsed.get("regression_introduced_by"),
                    assumptions=parsed.get("assumptions"),
                    open_questions=parsed.get("open_questions"),
                    suspect_symbols=parsed.get("suspect_symbols") or None,
                    suspect_locations=_normalize_suspect_locations(parsed.get("suspect_locations")),
                )

        except httpx.ConnectError as e:
            raise LLMError(f"Failed to connect to Ollama at {self.base_url}: {e}", error_type="service_unavailable") from e
        except httpx.TimeoutException as e:
            raise LLMError(f"Ollama request timed out: {e}", error_type="service_unavailable") from e
        except httpx.HTTPStatusError as e:
            raise LLMError(f"Ollama returned error {e.response.status_code}: {e.response.text}", error_type="service_unavailable") from e


TEST_CASE_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "priority": {"type": "string", "enum": ["critical", "high", "medium"]},
        "preconditions": {"type": "string", "description": "Assumed pre-state before step 1 (e.g. 'Logged in, Buyer toggle selected, Interest Rate modal open'). Only include setup that is shared/repeated across multiple tests. Omit if the test has unique setup steps."},
        "steps": {"type": "array", "items": {"type": "string"}},
        "expected": {"type": "string"},
        "test_data": {"type": "string"},
        "covers_acs": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Acceptance-criteria IDs this case exercises, e.g. ['SK-2137-AC1', 'SK-2139-AC2', 'SK-2175-AC3']. Used whenever an 'ACCEPTANCE CRITERIA TO COVER' section is supplied — that includes multi-ticket plans AND single-ticket parent plans whose subtasks contributed ACs. List every ID this case legitimately validates; subtask IDs (e.g. SK-2175-AC1 on a SK-2112 plan) are equally required.",
        },
        "assertion_type": {
            "type": "string",
            "enum": ["destination", "access", "content", "state", "behavior"],
            "description": (
                "What kind of claim `expected` makes. 'destination': where "
                "activating a control takes the user (the URL, screen or flow "
                "they land on) — REQUIRED for any case covering an AC marked "
                "DESTINATION. 'access': that a user can reach, open or use "
                "something by any route. 'content': copy, labels, layout. "
                "'state': persisted data or status after the steps. "
                "'behavior': anything else. A destination is not proved by "
                "access: opening the file directly does not show the email "
                "button lands there."
            ),
        },
        "grounded_in": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                "Non-AC provenance for this case. Every quoted string, specific "
                "number, named function, file path, or testID that appears in "
                "this test's `steps`, `test_data`, or `expected` must trace to "
                "EITHER an entry in `covers_acs` OR an entry here. "
                "Format each entry as <kind>:<locator>. Allowed kinds: "
                "'spec:<section-heading-or-quoted-phrase>' for content from a "
                "LINKED SPECS (Confluence) section; "
                "'pr:<file-path>' for content from a file listed in SHARED "
                "DEVELOPMENT ACTIVITY; "
                "'testid:<screen-or-component>' for UI elements from the testID "
                "reference / screen guide; "
                "'ticket:<KEY>-desc' for content quoted verbatim from a ticket "
                "description. "
                "Examples: ['spec:Generation in Progress', "
                "'pr:apps/server/src/api/router/ai-insights/getOrGenerateBaseState.ts', "
                "'testid:CalculatorResults']. "
                "A test that names specific numbers/strings/symbols but emits an "
                "empty `grounded_in` AND empty `covers_acs` is malformed — drop "
                "the test or rewrite the step to be more general."
            ),
        },
        "step_grounding": {
            "type": "array",
            "description": (
                "One entry per UI control, user action on a specific control, "
                "route, or flag/setting that a step or the preconditions NAME "
                "(see 'UI GROUNDING'). `step` is the 1-based step number, 0 for "
                "the preconditions. `source` is the `pr:<file>` or "
                "`testid:<screen>` that shows the element exists IN THE STATE "
                "the step is in, and must also be in `grounded_in`; leave it "
                "empty when no code shows it — ticket text, ACs, specs and "
                "screenshots are not code. An entry with no code source is "
                "marked unverified in the step text after generation. Omit the "
                "field only when no step names anything."
            ),
            "items": {
                "type": "object",
                "properties": {
                    "step": {"type": "integer"},
                    "element": {"type": "string"},
                    "kind": {
                        "type": "string",
                        "enum": ["control", "action", "route", "flag"],
                    },
                    "source": {"type": "string"},
                    "ui_text": {
                        "type": "string",
                        "description": "The on-screen text of this element, copied character for character from the string literal in `source` (see 'CODE CLAIMS', rule 1). Empty when the step names no text or the literal was not found — never the ticket's wording.",
                    },
                    "lines": {
                        "type": "string",
                        "description": "Line or range in `source` where the element or its `ui_text` is defined, e.g. '316' or '49-68'.",
                    },
                },
                "required": ["step", "element", "kind", "source"],
            },
        },
        "logic_claims": {
            "type": "array",
            "description": "One entry per predicate, filter or eligibility rule this case's steps or expected result restate from code (see 'CODE CLAIMS', rule 2). `rule` is the exact wording the case uses; `source` is `<file>:<start>-<end>` covering the whole function; `function` is its name. Every condition in those lines (and the helpers they call) must appear in `rule`. Omit when the case restates no rule.",
            "items": {
                "type": "object",
                "properties": {
                    "rule": {"type": "string"},
                    "source": {"type": "string"},
                    "function": {"type": "string"},
                },
                "required": ["rule", "source"],
            },
        },
        "client_token": {
            "type": "object",
            "description": "Backend cases that reproduce a call a client app makes (see 'CODE CLAIMS', rule 3): the token that call carries. Omit for cases that do not mirror a client call.",
            "properties": {
                "client": {"type": "string", "description": "The client repo or app, e.g. 'acme/ios-client'."},
                "scopes": {"type": "array", "items": {"type": "string"}, "description": "Scopes the client's token requests, copied from its auth config."},
                "audience": {"type": "string"},
                "source": {"type": "string", "description": "<file>:<line> of the client's auth config."},
                "requires_client_scopes": {"type": "boolean", "description": "True when the case only works with a token carrying these scopes."},
            },
        },
        "needs_manual_verification": {
            "type": "boolean",
            "description": "Set true when this test was written from AC text but the named UI element / API surface could NOT be verified in the PR diff or testID reference (see 'UI GROUNDING' instructions). When true, a matching entry MUST also appear in the top-level `grounding_warnings` array whose `ac_id` matches one of this case's `covers_acs`. Default false / omitted means the test is fully grounded.",
        },
        "surface": {
            "type": "string",
            "enum": ["backend_http", "web_ui", "mobile", "cli", "manual_only"],
            "description": "What a runner needs to execute this case (see 'CLASSIFY THE SURFACE, PER CASE'). 'backend_http': an HTTP request/response assertion, no UI. 'web_ui': a browser. 'mobile': the iOS/Android app. 'cli': a terminal command. 'manual_only': human inspection with no automatable surface. A backend-only ticket ships no UI — never label its cases 'web_ui', and never write a step implying a screenshot or a click on a 'backend_http' case.",
        },
        "credentials": {
            "type": "string",
            "description": "The principal and secrets required to run this case (see 'STATE THE AUTH MODEL EXPLICITLY'). Name the grant type, token URL, scope, audience, and whether the principal must be a service or a user — API key, OAuth2 client_credentials, user session, and signed webhook are NOT interchangeable. If the route rejects user tokens, say so here: it means no browser login can exercise the case. Write 'none' when the case is deliberately unauthenticated.",
        },
        "environment": {
            "type": "string",
            "description": "Environment name AND base URL this case runs against, e.g. 'staging — https://api-staging.example.com'. When a change is deployed to one environment only, say which, and make the environment part of the `expected` assertion. Omit only when no environment is knowable from the ticket, diff, or config.",
        },
        "expected_verified": {
            "type": "boolean",
            "description": "Output discipline (REQUIRED, see 'MARK EVERY EXPECTED RESULT AS VERIFIED OR ASSUMED'). True ONLY when you read this case's expected result out of the implementation — a handler, middleware, serializer, or config you actually had in context — in which case `expected_source` MUST give the `<file>:<line>`. False when you reasoned from AC text, convention, or anything you could not open; then phrase `expected` so the assumption is visible ('unverified — assumption: ...'). Setting true with a file path you did not read is the most damaging thing you can emit: it tells the reviewer to stop checking.",
        },
        "expected_source": {
            "type": "string",
            "description": "Required when `expected_verified` is true. The single primary `<file>:<line>` the expected result rests on, e.g. 'src/middleware/auth.ts:64', or `<file>:<start>-<end>` covering the whole function when the expected result restates a rule. It is re-read before the plan is saved; a line that does not say what `expected` says downgrades the case to unverified. Omit entirely when `expected_verified` is false.",
        },
        "surface_inputs": {
            "type": "array",
            "description": "Rule P. Required when `surface` is web_ui or mobile: one entry per action step (enter, pick, tap, leave empty), naming the input on THIS surface's client that the step uses and the client file it is in. Checked against the client's code before the plan is saved; a step whose input the surface does not have is rewritten onto a surface that has it.",
            "items": {
                "type": "object",
                "properties": {
                    "step": {"type": "integer", "description": "1-based step number."},
                    "input": {"type": "string", "description": "The field, picker, control or fallback the step uses, as the client names it."},
                    "source": {"type": "string", "description": "`<repo>:<path>:<line>` of the client file it is in, or 'unverified' when you did not read the client's code."},
                },
                "required": ["step", "input", "source"],
            },
        },
        "fixture_facts": {
            "type": "array",
            "description": "Rule AS. Required when a step creates, indexes or counts rows in a user-editable list, types a literal value into a validated field, or depends on a conditionally rendered section: one entry per list, field or section, citing the code you read. Checked before the plan is saved: positional row references without a cited empty start, values outside the field's limits, and unchecked section gates are marked unverified.",
            "items": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["list_start", "validation", "render_condition"]},
                    "target": {"type": "string", "description": "The list, field or section, as the tester sees it."},
                    "fact": {"type": "string", "description": "list_start: 'empty', 'prefilled from <defaults>' or 'unknown'. validation: the limits, e.g. 'min length 2 characters', 'between 0 and 1000000', 'required'. render_condition: the condition, e.g. 'additional.length > 0'."},
                    "holds_in_scope": {"type": "string", "enum": ["true", "false", "unknown"], "description": "render_condition only: whether it holds for the screens/record types this case runs on."},
                    "source": {"type": "string", "description": "`<repo>:<path>:<line>` of the initialiser, schema or conditional render, or 'unverified' when you did not read it."},
                },
                "required": ["kind", "target", "fact", "source"],
            },
        },
        "remediation": {
            "type": "object",
            "description": "Rule AT. Only on a case that confirms a production data remediation (requeue, replay, backfill, data fix) the ticket or a comment names. The case is read-only: its steps never write to prod. Checked before the plan is saved.",
            "properties": {
                "owner": {"type": "string", "description": "Who performs it: the PR author, else the ticket assignee."},
                "action": {"type": "string", "description": "What the owner does, e.g. 'requeue the stuck upload jobs after the release ships'."},
                "target_ids": {"type": "array", "items": {"type": "string"}, "description": "Record ids the ticket names."},
                "named_count": {"type": "integer", "description": "How many records the ticket names."},
                "failure_signature": {
                    "type": "object",
                    "description": "What every affected record shares, so all of them can be counted, not only the named ids.",
                    "properties": {
                        "message": {"type": "string", "description": "The error message or log line."},
                        "field": {"type": "string", "description": "The field that tells affected records apart, e.g. 'fileName'."},
                        "value": {"type": "string", "description": "Its distinguishing value, e.g. \"starts with 'St. Louis'\"."},
                    },
                },
                "window": {"type": "string", "description": "The period to count over, e.g. 'since the first failure (Nov 5)' or 'last 30 days'."},
                "count_query": {"type": "string", "description": "The read-only log or record query that counts them."},
                "write_path": {"type": "string", "description": "What the owner writes (fields reset, script run) — never a step."},
                "write_path_source": {"type": "string", "description": "`<repo>:<path>:<line>` of the code or runbook that does the write, or 'unverified'."},
            },
        },
        "navigation_routes": {
            "type": "array",
            "description": "Rule AQ. Required when `surface` is web_ui or mobile and a step moves to another screen, sheet or step ('go to', 'continue until', 'switch to', 'open the X sheet', 'Settings → Profile'): one entry per such step, citing the code that routes there and the condition that gates it. Checked against the client's code before the plan is saved; a navigation step with no entry is flagged, and one with no real route is rewritten or its case leaves the checklist.",
            "items": {
                "type": "object",
                "properties": {
                    "step": {"type": "integer", "description": "1-based step number."},
                    "target": {"type": "string", "description": "The screen, sheet or step it moves to."},
                    "source": {"type": "string", "description": "`<repo>:<path>:<line>` of the navigation call, switch handler or conditional render, or 'unverified' when you did not read it."},
                    "condition": {"type": "string", "description": "What gates the route: flag names, data state, platform; 'none' when always offered."},
                },
                "required": ["step", "source", "condition"],
            },
        },
        "trigger": {
            "type": "string",
            "description": "Rule L. Required when `surface` is web_ui, mobile or manual_only: the user action or setup step that produces this case's condition in the running app, and the path from it to the changed code, with `<file>:<line>` for each hop you read. Checked against the framework's real behaviour and the repo, not against the branch's own test. If no trigger reaches the branch, this is not a UI case: make it unit coverage or a `code_review_checks` entry instead.",
        },
        "reachable": {
            "type": "boolean",
            "description": "Rule L. Set false when you conclude no tester can produce this case's condition through the product. Such a case is not a UAT case: it is moved to the plan's code-review / unit-test list, outside the case count. Prefer writing it as a `code_review_checks` entry in the first place.",
        },
        "suggested_test": {
            "type": "string",
            "description": "With `reachable: false`: the unit test that would prove this branch — the file it belongs in, the input it builds by hand, and the assertion.",
        },
        "how_to_verify": {
            "type": "string",
            "description": "Rule X. Exactly where the tester looks to tell pass from fail: the on-screen text, the file path, the log line, the dashboard or query. For what the UI does not show (crash reporting, analytics, background jobs) the evidence that counts, e.g. 'a new session file under cache/sentry/ after relaunch'. For brief UI (toast, alert), say to record the screen.",
        },
        "mechanism_note": {
            "type": "string",
            "description": "Rule AK. The internal mechanism that explains the result (which function, branch, fallback or error code is involved), shown as the reason and never as a pass condition. Trace that these steps reach every path it names; a path reached only under a race or a fault the steps do not cause is said to be so, or left out. Never put any of this in `expected`.",
        },
        "traced_path": {
            "type": "string",
            "description": "Rule Q. The path from the trigger to what the user sees, `<file>:<line>` per hop, including the error path: which call fails, which try/catch / runCatching / error handler catches it (or that the call sits outside it), and what that handler shows.",
        },
        "rejection_traces": {
            "type": "array",
            "description": "Rule Q, first rejecting check. Required when Expected quotes an exact error message, HTTP status or error class: one entry per input (per table row), traced from the real entry point in execution order to the first check that rejects it.",
            "items": {
                "type": "object",
                "properties": {
                    "input": {"type": "string", "description": "The row or input this trace is for."},
                    "traced_path": {"type": "string", "description": "Entry point → each check the input passes → the check that rejects it, `<file>:<line>` per hop."},
                    "first_rejecting_check": {"type": "string", "description": "`<file>:<line>` of the check that rejects this input first."},
                    "message": {"type": "string", "description": "The exact message, status or error class that check produces for this input."},
                },
                "required": ["input", "traced_path", "first_rejecting_check", "message"],
            },
        },
        "expected_outcome": {
            "type": "string",
            "description": "Rule Q. What must happen per the spec/AC, without exact error wording (e.g. 'rejected, no outbound request sent, nothing delivered'). Used as the Expected when an exact message cannot be traced.",
        },
        "signal_sources": {
            "type": "array",
            "description": "Rule R. One entry per 'X is reported / surfaced / logged / shown / sent to <tool>' claim in this case: the line that does the reporting. A claim with no such line must not be made.",
            "items": {
                "type": "object",
                "properties": {
                    "claim": {"type": "string"},
                    "line": {"type": "string", "description": "`<file>:<line>` of the call that reports it."},
                },
                "required": ["claim", "line"],
            },
        },
        "route_sources": {
            "type": "array",
            "description": "Rule AA. One entry per method + path a step calls on the service under test, read from the code that registers the route at the commit under test. A step calling a path with no entry here is marked unverified before save.",
            "items": {
                "type": "object",
                "properties": {
                    "method": {"type": "string", "description": "GET, POST, …"},
                    "path": {"type": "string", "description": "Rule AI. The FULL callable path: the server's URL prefix, every parent router key or prefix, and the route or procedure name, e.g. '/api/v2/orders/:id/refund' or '/trpc/admin.reports.exportCsv' — never just the part the defining file shows."},
                    "source": {"type": "string", "description": "`<file>:<line>` of the route registration."},
                    "mount_source": {"type": "string", "description": "Legacy: one mount. Use mount_chain."},
                    "mount_chain": {
                        "type": "array",
                        "description": "Rule AI. Every mount from the defining router up to the server entry, innermost first; the last is where the server adds its URL prefix (or registers the root router with none).",
                        "items": {
                            "type": "object",
                            "properties": {
                                "key": {"type": "string", "description": "The router key ('admin') or path prefix ('/api/v2', '/trpc') this mount adds; '' for a merge."},
                                "source": {"type": "string", "description": "`<file>:<line>` of the mount."},
                            },
                            "required": ["key", "source"],
                        },
                    },
                    "caller_source": {"type": "string", "description": "Rule AI. `<file>:<line>` of a real caller in the repo (client hook, api.x.y.z call, fetch URL, e2e test) that calls this same path."},
                    "caller_path": {"type": "string", "description": "What that caller calls, as written there, e.g. 'api.admin.reports.exportCsv'."},
                    "guards": {
                        "type": "array",
                        "description": "Rule AI. Auth or role guards on this path, on the procedure or anywhere on its mount chain.",
                        "items": {"type": "object", "properties": {"name": {"type": "string"}, "source": {"type": "string"}},
                                  "required": ["name", "source"]},
                    },
                    "unverified": {"type": "string", "description": "Rule AI. When the chain could not be traced: what is missing (e.g. 'the file that mounts adminRouter was not in the code read'). Leave empty when traced."},
                },
                "required": ["method", "path", "source"],
            },
        },
        "rejection_vs_not_found": {
            "type": "object",
            "description": "Rule AI. Negative cases only (no token, bad token, wrong role, malformed input): how the tester tells the rejection under test from the route not being found.",
            "properties": {
                "rejected": {"type": "object", "properties": {"status": {"type": "string"}, "error_shape": {"type": "string"}},
                             "required": ["status", "error_shape"]},
                "not_found": {"type": "object", "properties": {"status": {"type": "string"}, "error_shape": {"type": "string"}},
                              "required": ["status", "error_shape"]},
            },
            "required": ["rejected", "not_found"],
        },
        "response_fields": {
            "type": "array",
            "description": "Rule AB. One entry per response value a step or the expected result reads, checked against the controller / serializer / schema that builds the response.",
            "items": {
                "type": "object",
                "properties": {
                    "field": {"type": "string", "description": "The field as the response names it."},
                    "source": {"type": "string", "description": "`<file>:<line>` of the code that builds the response."},
                    "returned": {"type": "boolean", "description": "False when the API does not return this value."},
                    "alternate_check": {"type": "string", "description": "With returned false: how else to check it (the write response, a query, a log, a unit test)."},
                },
                "required": ["field", "source", "returned"],
            },
        },
        "reaches_handler_source": {
            "type": "string",
            "description": "Rule AC. Only for a malformed-URL case that pins one status code: the `<file>:<line>` (edge, ingress or router config) proving the request reaches the handler unchanged in this environment. Without it, the status is not pinned.",
        },
        "verification_channel": {
            "type": "string",
            "enum": ["outside_http", "outside_ui", "outside_cli", "logs_or_traces", "unit_test_only"],
            "description": "Rule AE. How the result can be checked: from an HTTP response, from what the app shows, from a command's output, from logs/traces/metrics (name the query in how_to_verify), or only by a unit test (name it in unit_test_ref).",
        },
        "required_setup": {
            "type": "array",
            "description": "Rule AF. Accounts and data this case needs beyond a default test login (a second tenant, a deactivated user, an account with no subscriber, a record in a given state). Never a UI label, display name, route, testID or enum value: those are in the code (rule AR).",
            "items": {
                "type": "object",
                "properties": {
                    "need": {"type": "string"},
                    "status": {"type": "string", "enum": ["exists", "unconfirmed", "missing"]},
                    "how_to_get": {"type": "string", "description": "Who provides it, or how to create it."},
                },
                "required": ["need", "status"],
            },
        },
        "blocked_by_setup": {
            "type": "string",
            "description": "Rule AF. Set when a `required_setup` item is not confirmed to exist: what is missing and who can provide it. The case stays in the plan, marked blocked. Never for a label, name, route, testID or enum value the code holds (rule AR): cite it, or mark that label unverified and keep the case runnable.",
        },
        "before_change": {
            "type": "array",
            "description": "Rule T. One entry per 'previously / before this change / used to' statement: the old code quoted from the TICKET BASE (or the '-' lines of the ticket's first PR).",
            "items": {
                "type": "object",
                "properties": {
                    "claim": {"type": "string"},
                    "old_code": {"type": "string", "description": "The old line(s), verbatim."},
                    "source": {"type": "string", "description": "`<file>:<line> at <base sha>`."},
                },
                "required": ["claim", "old_code", "source"],
            },
        },
        "pre_existing": {
            "type": "boolean",
            "description": "Rule H. True when the behaviour this case checks lives in code the diff did NOT touch. `expected` must then start with 'Pre-existing behaviour, not changed by this ticket:' and be derived from the current code on the platform operators use, so a failure is never read as a regression this ticket caused. Omit (or false) when the change touched the responsible code.",
        },
        "data_shape": {
            "type": "object",
            "description": (
                "Set on any case that needs a SPECIFIC input shape rather than "
                "ordinary data — a record with a malformed value, a field "
                "populated while its sibling is empty, a formatting variant, a "
                "state a normal account never reaches (see 'A DATA SHAPE IS NOT "
                "AN ASK UNTIL YOU SAY HOW TO PRODUCE ONE'). Omit for cases that "
                "run on ordinary data. A case that asks anyone to supply, find, "
                "or produce a record with a named characteristic and carries no "
                "`data_shape` is malformed: the reader cannot tell whether they "
                "are being sent to look for something that exists."
            ),
            "properties": {
                "shape": {
                    "type": "string",
                    "description": "The required input shape in one sentence, in user-observable terms — not database column names.",
                },
                "provisioning": {
                    "type": "string",
                    "enum": ["real_record", "real_record_unconfirmed", "stub", "unreachable"],
                    "description": "'real_record': you CONFIRMED live data carries this shape — a fixture ask, someone finds a record. 'real_record_unconfirmed': plausible but unconfirmed; `obtain` must carry the fallback. 'stub': no live record is expected to carry it (malformed input, forced error) — an Engineering ask, someone mocks the payload. 'unreachable': live data cannot deliver it to the code under test because an upstream selector/filter/cutoff discards the records that carry it; name that selector in `evidence`. Rare is not unreachable — do not use 'unreachable' for 'I did not find one'.",
                },
                "evidence": {
                    "type": "string",
                    "description": "What you actually checked, and what it showed. For 'real_record', the sample/query/diff that confirms the shape exists. For the other three, say plainly what you could NOT confirm, or which selector excludes it. 'Unconfirmed' here is an honest answer; a fabricated confirmation is not.",
                },
                "obtain": {
                    "type": "string",
                    "description": "The concrete ask: who does what. A search characteristic for a real record, the layer to intercept for a stub. When provisioning is 'real_record_unconfirmed' this MUST also state the fallback if no record turns up, because the fallback is a different ask to a different person.",
                },
            },
            "required": ["shape", "provisioning", "obtain"],
        },
        "grounded_in_unmerged": {
            "type": "boolean",
            "description": "Set true when this case was written from a pull request that has NOT merged (the PR list marks each one). The behaviour is proposed, not shipped, so the code can move before a tester runs the case; the plan labels these so a mismatch reads as drift rather than as a defect. Default false / omitted means the case rests on merged code.",
        },
        "covered_by_unit_test": {
            "type": "boolean",
            "description": "Rules C and D. Set true ONLY when a test in a file shown under 'Tests, CI and build' asserts this case's EXACT condition (same input shape, position, boundary, and every claim in `expected`) AND that file's CI status is RUNS. Requires `unit_test_ref` and `coverage_evidence`. PR descriptions, commit messages and test names are not evidence. A unit test on a function in isolation does NOT cover an end-to-end / integration / manual-UI case. Partial coverage stays false — say what is missing in `unit_test_gap`. Claims that fail these checks are reverted downstream. Default false / omitted.",
        },
        "unit_test_ref": {
            "type": "string",
            "description": "Required when `covered_by_unit_test` is true: '<file> › <exact test name>', e.g. 'src/netSheet.test.ts › computes buyer total'. The test name must appear verbatim in that file. When several tests together cover the case (an it.each table plus the boundary tests after it), list every one, joined with '; ' (rule AP).",
        },
        "coverage_evidence": {
            "type": "string",
            "description": "Required when `covered_by_unit_test` is true: the assertion line(s) copied verbatim from that test's body that check this case's condition.",
        },
        "unit_test_gap": {
            "type": "string",
            "description": "When existing tests cover only part of this case: the claims NO test asserts (e.g. 'asserts the byte count but never the excerpt's character length'). Rule AP: check every other test in the cited file and the PR's test files first — a claim another test asserts is not missing; add that test to `unit_test_ref` instead. If you could not read them, say 'gap not verified: only <test> was read'. The case stays in the manual checklist.",
        },
        "source_comment_ids": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Rule A: the Jira comment ids (from the JIRA COMMENTS section) whose environment, setup, trigger, verification or rollback steps this case reuses.",
        },
        "cross_project": {
            "type": "boolean",
            "description": "Set true ONLY in cross-project mode when this case verifies behaviour spanning >1 repository — i.e. one repo's code calls into another repo's exposed surface. When true, populate `seam` with the producer/consumer pair this case exercises. Default false / omitted means the test is scoped to a single repo.",
        },
        "seam": {
            "type": "object",
            "description": "Required when `cross_project` is true. The inter-repo seam this case exercises. Use values from the 'CROSS-PROJECT INTEGRATION SEAMS' section verbatim; do NOT invent identifiers, repos, or files.",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": ["http_route", "event", "package_import"],
                },
                "identifier": {
                    "type": "string",
                    "description": "Normalized seam identifier, e.g. 'GET /api/orders/{}', 'order.created', '@acme/billing'.",
                },
                "producer_repo": {
                    "type": "string",
                    "description": "Repository that exposes the surface (e.g. 'agent-calculator'). Omit only if the seam was suspected and no producer was located in the diffs.",
                },
                "consumer_repo": {
                    "type": "string",
                    "description": "Repository that calls the surface (e.g. 'compliance'). Omit only if the seam was suspected and no consumer was located in the diffs.",
                },
                "verified": {
                    "type": "boolean",
                    "description": "True when this seam appeared in the verified seams list; false when it came from the suspected list (in which case a matching `grounding_warning` entry is REQUIRED).",
                },
            },
            "required": ["kind", "identifier", "verified"],
        },
    },
    "required": ["title", "priority", "steps", "expected", "surface", "credentials", "expected_verified", "how_to_verify"],
}

SUBMIT_TEST_PLAN_TOOL = {
    "name": "submit_test_plan",
    "description": "Submit the structured test plan with all test cases.",
    "input_schema": {
        "type": "object",
        "properties": {
            "happy_path": {
                "type": "array",
                "items": TEST_CASE_SCHEMA,
            },
            "edge_cases": {
                "type": "array",
                "items": {
                    **TEST_CASE_SCHEMA,
                    "properties": {
                        **TEST_CASE_SCHEMA["properties"],
                        "category": {
                            "type": "string",
                            "enum": ["security", "boundary", "error_handling", "integration"],
                            "description": "security: auth/permissions/data exposure. boundary: min/max values, empty inputs, limits. error_handling: invalid input, disabled states, UI feedback on failure, persistence/reset behavior. integration: cross-service or multi-system interactions.",
                        },
                    },
                },
            },
            "integration_tests": {
                "type": "array",
                "items": TEST_CASE_SCHEMA,
            },
            "security_negative_tests": {
                "type": "array",
                "description": (
                    "API-level security negative cases. Emit these ONLY when a "
                    "'SECURITY NEGATIVE TESTS' block appears in the prompt, and "
                    "ONLY for the categories that block says fired — it is "
                    "driven by what the diff touches, so a ticket with no risky "
                    "surface gets an empty array and a ticket that changes one "
                    "upload handler gets upload cases and nothing else. One "
                    "case is ONE (persona x protocol) cell: never merge "
                    "'anonymous, another user, the owner' into a single "
                    "parameterized case, and never sweep several routes in one "
                    "case. Every case is run with curl/Postman/a Playwright "
                    "request context, so `surface` is always 'backend_http'."
                ),
                "items": {
                    **TEST_CASE_SCHEMA,
                    "properties": {
                        **TEST_CASE_SCHEMA["properties"],
                        "security_category": {
                            "type": "string",
                            "enum": [
                                "authz_matrix",
                                "client_flag",
                                "unauth_sweep",
                                "revoked_account",
                                "upload_abuse",
                                "abuse_cost",
                            ],
                            "description": (
                                "Which fired category this case belongs to. "
                                "'authz_matrix': a protected action exercised as "
                                "a principal who should not reach it, including "
                                "a capability link called with a guessed or "
                                "leaked ID. 'client_flag': a caller-controlled "
                                "request parameter that widens access "
                                "(preview, includeRaw, role, isAdmin) sent by a "
                                "caller who shouldn't have it. 'unauth_sweep': a "
                                "changed route called with no token or a "
                                "malformed one. 'revoked_account': a "
                                "soft-deleted user's still-valid token replayed "
                                "against one protocol. 'upload_abuse': "
                                "MIME/signature mismatch, SVG/HTML payload, "
                                "malformed base64, oversized decoded file, or "
                                "the headers on the served file. 'abuse_cost': "
                                "repeated or concurrent calls to a paid "
                                "AI/TTS/vendor endpoint. Use only a category the "
                                "prompt block listed as fired."
                            ),
                        },
                        "persona": {
                            "type": "string",
                            "enum": [
                                "anonymous",
                                "other_user",
                                "owner",
                                "deleted_user",
                                "guest_capability",
                                "service",
                            ],
                            "description": (
                                "The ONE principal this case runs as. Required "
                                "on every security case, and the reason the "
                                "section is not collapsible: 'anonymous', "
                                "'other_user' and 'owner' have identical steps "
                                "and different correct outcomes, so a case that "
                                "claims two of them reports one verdict for two "
                                "independent controls. 'owner' is the control "
                                "case and is expected to SUCCEED — a matrix "
                                "without it cannot distinguish 'the check works' "
                                "from 'the endpoint is broken for everyone'. "
                                "'deleted_user' is a soft-deleted account whose "
                                "token is still cryptographically valid. "
                                "'guest_capability' is a holder of a share or "
                                "draft link with no user session."
                            ),
                        },
                        "request": {
                            "type": "object",
                            "description": (
                                "The concrete request this case sends. REQUIRED "
                                "on every security case: the runner builds a "
                                "curl/Postman call from this field alone and "
                                "never opens the app, so anything missing here "
                                "makes the case unrunnable. Every value must "
                                "come from the diff — never invent a route or a "
                                "parameter the code does not accept."
                            ),
                            "properties": {
                                "method": {
                                    "type": "string",
                                    "description": "HTTP method, or the tRPC verb ('query' / 'mutation'), or 'CONNECT' for a WebSocket upgrade.",
                                },
                                "route": {
                                    "type": "string",
                                    "description": "Rule AI. The FULL callable path as the server serves it — URL prefix, every parent router key, then the route or procedure — with a placeholder for each path parameter, e.g. '/api/share-flow/{linkId}/activate' or '/trpc/shareFlowRecipient.authenticate' (not the bare procedure key from the router file that defines it).",
                                },
                                "params": {
                                    "type": "string",
                                    "description": "Query string and/or body you are sending, including the attack value — e.g. '{\"linkId\": \"<draft UUID belonging to another sender>\", \"preview\": true}'. Omit when the request carries no payload.",
                                },
                                "auth": {
                                    "type": "string",
                                    "description": "Exactly what goes in the Authorization header (or cookie), in the principal's terms: 'none — no Authorization header', 'Bearer token for a second test user who does not own the record', 'Bearer token minted for a user who was soft-deleted after the token was issued'. Must agree with `persona` and with `credentials`.",
                                },
                                "protocol": {
                                    "type": "string",
                                    "enum": ["trpc", "http", "rest", "websocket", "sse", "upload", "pdf"],
                                    "description": "Which protocol this cell covers. The deleted-account and unauthenticated matrices need one case PER protocol — that one protocol enforced while the others did not is the whole finding in SK-2705.",
                                },
                            },
                            "required": ["method", "route", "auth"],
                        },
                    },
                    "required": TEST_CASE_SCHEMA["required"] + [
                        "security_category",
                        "persona",
                        "request",
                    ],
                },
            },
            "regression_checklist": {
                "type": "array",
                "description": "Runtime behaviour adjacent to the change that must still work. Every line cites the changed file or the call site of changed code that puts it at risk, as `<path>[:<line>]`; a line without one is moved out of the core checklist as low-confidence. Rule AO: name the changed symbol and the caller chain from the area's entry point to it ('at risk via <file>:<line> (<symbol>). Chain: <entry file>:<line> → … → <file>:<line>.'); an area that calls only an unchanged sibling of the changed code is not at risk and gets no line; an untraced line is never 🔴. A line that sends an HTTP request says 'Runs as: <principal>. Auth: <…>.' before its Steps, and expects the answer of the first layer that answers it (rule AM).",
                "items": {"type": "string"},
            },
            "superseded_acs": {
                "type": "array",
                "description": "Multi-ticket only. ACs from older tickets that were overridden by a newer ticket's AC about the same observable behaviour. Leave empty when there are no conflicts.",
                "items": {
                    "type": "object",
                    "properties": {
                        "loser_id": {
                            "type": "string",
                            "description": "The older ticket's AC ID (e.g. 'SK-2138-AC3'). Must match an ID from 'ACCEPTANCE CRITERIA TO COVER'.",
                        },
                        "winner_id": {
                            "type": "string",
                            "description": "The newer ticket's AC ID that overrides loser_id. Must match an ID from 'ACCEPTANCE CRITERIA TO COVER'.",
                        },
                        "reason": {
                            "type": "string",
                            "description": "One sentence: which observable behaviour both ACs disagree on, and how the newer one changes it.",
                        },
                    },
                    "required": ["loser_id", "winner_id", "reason"],
                },
            },
            "cross_project_summary": {
                "type": "object",
                "description": "Set ONLY in cross-project mode. Echo the seam catalog you were given so the UI can render the producer/consumer pairs the plan covers. Use synthetic `CROSS-<n>` IDs (CROSS-1, CROSS-2, …) to reference seams in a case's `covers_acs` when no real AC applies.",
                "properties": {
                    "verified_seams": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "kind": {"type": "string"},
                                "identifier": {"type": "string"},
                                "producer_repo": {"type": "string"},
                                "consumer_repo": {"type": "string"},
                            },
                            "required": ["kind", "identifier"],
                        },
                    },
                    "suspected_seams": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "kind": {"type": "string"},
                                "identifier": {"type": "string"},
                                "producer_repo": {"type": "string"},
                                "consumer_repo": {"type": "string"},
                            },
                            "required": ["kind", "identifier"],
                        },
                    },
                },
            },
            "requirement_check": {
                "type": "array",
                "description": "Rule E. One entry per requirement id listed under 'Requirements stated by the ticket'. Compare each with the merged diff. Partial and unmet items become the plan's Acceptance gaps section.",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "The requirement id, e.g. 'R2'."},
                        "status": {"type": "string", "enum": ["met", "partial", "unmet", "not_verifiable"]},
                        "evidence": {"type": "string", "description": "The code location that meets it, or what the diff lacks — `<file>:<line>` where possible."},
                        "missing": {"type": "string", "description": "For partial/unmet: exactly what is not done."},
                    },
                    "required": ["id", "status", "evidence"],
                },
            },
            "deployment_status": {
                "type": "object",
                "description": "Rule B. Whether the merged change is running in the environment the plan targets, as the sources show it (deployment state, comments).",
                "properties": {
                    "deployed": {"type": "string", "enum": ["yes", "no", "unknown"]},
                    "statement": {"type": "string", "description": "One sentence, e.g. 'Not deployed to staging: it runs release-1.4.0-1a2b3c4, which predates the fix'."},
                    "source": {"type": "string", "description": "Where that comes from: 'comment <id>' or the deployment config path."},
                },
                "required": ["deployed", "statement"],
            },
            "note_disagreements": {
                "type": "array",
                "description": "Rule A. Every point where the plan departs from a testing note in the comments. Empty when it follows them all.",
                "items": {
                    "type": "object",
                    "properties": {
                        "comment_id": {"type": "string"},
                        "note_says": {"type": "string"},
                        "plan_does": {"type": "string"},
                        "why": {"type": "string"},
                    },
                    "required": ["comment_id", "note_says", "plan_does", "why"],
                },
            },
            "code_review_checks": {
                "type": "array",
                "description": "Rule L. Behaviour in the diff that no tester can produce through the product — a defensive branch, a fallback for an error nothing raises, an input no caller sends — and no test you were shown asserts. Shown as 'verify by code review / unit test', outside the runnable cases, the case count and the progress key. Never also write it as a case.",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "The behaviour, stated at the code level."},
                        "why_not_uat": {"type": "string", "description": "What you searched or read showing nothing in the product reaches it."},
                        "what_to_verify": {"type": "string", "description": "What a reviewer or a unit test must confirm."},
                        "suggested_test": {"type": "string", "description": "The unit test that would prove it: the file, the input built by hand, the assertion."},
                        "code_refs": {"type": "array", "items": {"type": "string"}, "description": "`<file>:<line>` for the branch."},
                    },
                    "required": ["title", "why_not_uat", "suggested_test"],
                },
            },
            "environment_topology": {
                "type": "array",
                "description": "Rule AD. What sits in front of the service and how it runs, per target environment, each fact citing the file it came from. Counts and limits in cases are based on this.",
                "items": {
                    "type": "object",
                    "properties": {
                        "environment": {"type": "string", "description": "e.g. 'integ'"},
                        "in_front": {"type": "string", "description": "The request path before the service, starting at the public hostname's edge, e.g. 'Cloudflare → ALB → nginx ingress → express router'. Rule AM: name the CDN/WAF when one is proxied (a `server: cloudflare` response, a proxied-DNS annotation), say 'no CDN' only when a file shows none, and 'edge unverified' otherwise."},
                        "in_front_source": {"type": "string", "description": "`<file>:<line>` or 'unverified'."},
                        "replicas": {"type": "string", "description": "Pods/instances serving it, e.g. '3' or '2-6 (HPA)'; 'unknown' when not read."},
                        "replicas_source": {"type": "string", "description": "`<file>:<line>` or 'unverified'."},
                        "state": {
                            "type": "array",
                            "description": "State behind counts and limits (rate limiter, cache, session, queue).",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "what": {"type": "string", "description": "e.g. 'rate limiter'"},
                                    "scope": {"type": "string", "enum": ["per_pod", "shared", "unknown"]},
                                    "source": {"type": "string", "description": "`<file>:<line>`"},
                                },
                                "required": ["what", "scope"],
                            },
                        },
                    },
                    "required": ["environment", "replicas"],
                },
            },
            "shared_preconditions": {
                "type": "array",
                "description": "Rule Z. Setup several cases share (an account, a seeded record, a flag), written once. Cases then say 'Precondition: <id> passed' instead of repeating it. Never the build check: code writes that once at the top.",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "description": "S1, S2, …"},
                        "text": {"type": "string", "description": "The setup, with how to confirm it is in place."},
                    },
                    "required": ["id", "text"],
                },
            },
            "code_ticket_disagreements": {
                "type": "array",
                "description": "Rule AV. 0-4 places where code you READ contradicts or narrows what the ticket says: a flag off by default, a mobile-only build, a moved repo, an AC already implemented, a missing route or endpoint, code that does less than the AC. Rendered as a table at the top of the plan. Empty when the code matches the ticket, which is the usual answer; never pad it. Not test cases and not a replacement for them.",
                "items": {
                    "type": "object",
                    "properties": {
                        "jira_says": {"type": "string", "description": "The AC or ticket sentence, short, in the ticket's words."},
                        "code_shows": {"type": "string", "description": "What the code does instead, in one plain sentence."},
                        "code_source": {"type": "string", "description": "`<file>:<line>` of a file whose text you read (diff, file read at the ref, exploration finding). A row citing anything else is removed before save."},
                        "qa_impact": {"type": "string", "description": "What the tester must do differently: build, flag state, blocked case, question for the owner."},
                        "kind": {"type": "string", "enum": ["flag_off_by_default", "platform_only", "repo_moved", "already_implemented", "missing_route", "narrower_than_ac", "other"]},
                    },
                    "required": ["jira_says", "code_shows", "code_source", "qa_impact"],
                },
            },
            "risks_and_gaps": {
                "type": "array",
                "description": "Gaps you noticed while reading the code that would break the ticket's STATED GOAL even though no test case covers them (see 'FLAG WHAT THE TICKET APPEARS TO HAVE MISSED'). Examples: config a consumer needs but nobody added, docs publishing the wrong endpoint, an env var added in one repo but not its mirror, a route registered but never exported. These are NOT test cases — a gap is not something QA can mark pass or fail — so never disguise one as a case or bury it in the regression checklist. Leave empty when you found none.",
                "items": {
                    "type": "object",
                    "properties": {
                        "gap": {
                            "type": "string",
                            "description": "What is missing or wrong, in one concrete sentence naming the artifact (file, key, endpoint, manifest).",
                        },
                        "impact": {
                            "type": "string",
                            "description": "One sentence: how this breaks the ticket's stated goal if it ships unaddressed.",
                        },
                        "evidence": {
                            "type": "string",
                            "description": "Where you saw it — `<file>:<line>` where possible, e.g. 'infra/staging/partner-api.yaml:18 — env block has no PARTNER_API_AUDIENCE key'.",
                        },
                        "follow_up": {
                            "type": "boolean",
                            "description": "Rule J. True when THIS change cannot fix it: another repo, service or team, a pipeline that has not merged, or a decision an owner has to make. Follow-ups never count toward the ticket's pass/fail total, and must not also appear as a case or regression line.",
                        },
                        "owner": {
                            "type": "string",
                            "description": "Required when follow_up is true: the team or person who can fix it.",
                        },
                        "suggested_ticket": {
                            "type": "string",
                            "description": "Required when follow_up is true: a one-line title for the ticket to file.",
                        },
                        "kind": {
                            "type": "string",
                            "enum": ["unconsumed_result", "left_out", "other"],
                            "description": "Rule R: `unconsumed_result` — a return value, status or error signal the change adds that a caller ignores (result returned but never consumed). Rule V: `left_out` — what a narrowing in the change (filter, skip, exclusion, only-X) leaves behind. Otherwise omit or `other`.",
                        },
                        "left_behind": {"type": "string", "description": "Rule V, with kind left_out: what stays behind (data, files, records, accounts)."},
                        "matters_for_goal": {"type": "string", "description": "Rule V, with kind left_out: whether it matters for the ticket's goal, and why."},
                        "how_to_see": {"type": "string", "description": "Rule V, with kind left_out: how a tester can see it (the directory to list, the screen, the query)."},
                    },
                    "required": ["gap", "impact", "evidence"],
                },
            },
            "grounding_warnings": {
                "type": "array",
                "description": "UI elements you referenced in a test step but couldn't verify against the PR diff or testID reference (see 'UI GROUNDING' instructions). One entry per (ac_id, missing_element) pair. Leave empty when every named UI element is grounded.",
                "items": {
                    "type": "object",
                    "properties": {
                        "ac_id": {
                            "type": "string",
                            "description": "The AC ID whose test you couldn't fully ground (e.g. 'SK-2138-AC5'). Must match an ID from 'ACCEPTANCE CRITERIA TO COVER'.",
                        },
                        "missing_element": {
                            "type": "string",
                            "description": "The UI element you couldn't find — e.g. 'Edit button on bulk-fill popover', 'HOA dues input field'.",
                        },
                        "explanation": {
                            "type": "string",
                            "description": "One sentence: where you looked (PR diff, testID reference) and why you couldn't confirm the element exists.",
                        },
                    },
                    "required": ["ac_id", "missing_element", "explanation"],
                },
            },
            "copy_only": {
                "type": "object",
                "description": (
                    "Set this WHENEVER a 'COPY-ONLY TICKET RULE' block appeared in the prompt — "
                    "including when you decide the ticket is NOT copy-only, because the decision "
                    "is the point. Omit entirely when no such block appeared. This is how the "
                    "rule's 'budget check before emitting' becomes checkable after the fact: "
                    "downstream compares `variant_count` + 4 against the number of manual cases "
                    "you actually emitted."
                ),
                "properties": {
                    "verdict": {
                        "type": "string",
                        "enum": ["copy_only", "not_copy_only"],
                        "description": "'copy_only' ONLY when the behavioral change is limited to user-visible strings and the constants/helpers that select between them, plus their tests. If the diff changes what the code does — a reachable branch, a computed value, what is persisted or requested, whether a control exists or when it renders — answer 'not_copy_only'. Unsure is 'not_copy_only'.",
                    },
                    "variant_count": {
                        "type": "integer",
                        "description": "Required when verdict is 'copy_only'. The number of DISTINCT user-visible string variants, counted per rule 1 — per variant, not per route to it, and not per literal (a dialog's title + body + button labels is ONE variant). The manual-case budget is this number + 4.",
                    },
                    "variants": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "One short label per variant you counted, e.g. 'leave-group dialog — manages 2+ groups'. Lets a reviewer check the count instead of taking it on faith.",
                    },
                    "rationale": {
                        "type": "string",
                        "description": "One or two sentences. For 'copy_only', name what the non-string lines in the diff do and why they do not change behaviour. For 'not_copy_only', name the specific line or file that changes behaviour — this is the field that prevents the rule being waved off with 'it seemed complicated'.",
                    },
                    "unreachable_variants": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Fixture honesty. Variants that a single test account cannot reach because they need a capability another account has (e.g. 'brokerage-level permission'). Name the capability, not just the variant. Empty when one account reaches everything.",
                    },
                },
                "required": ["verdict", "rationale"],
            },
            "uat_complexity": {
                "type": "string",
                "enum": ["low", "medium", "high"],
                "description": (
                    "How hard it is for a UAT tester to even GET TO THE POINT of testing this — "
                    "NOT how many test cases there are. Judge by: cross-project seams (multiple repos/services), "
                    "grounding warnings, the number of linked/blocking issues, backend-only or integration-heavy work "
                    "with no obvious UI entry point, required feature flags, special accounts, seed data, or environment setup. "
                    "Use 'high' when a tester who opens the app cold would NOT obviously know what changed or how to trigger it "
                    "(they'd need a walkthrough). Use 'low' for a self-evident UI change a tester can find and exercise without help. "
                    "Use 'medium' in between. Always set this field."
                ),
            },
            "how_to_see_it": {
                "type": "object",
                "description": (
                    "A skimmer-friendly orientation for a UAT tester who will NOT read the full test plan. "
                    "Plain, non-technical language. Always set this field."
                ),
                "properties": {
                    "summary": {
                        "type": "string",
                        "description": (
                            "ONE or TWO short sentences: what observably changed AND where to click to see it. "
                            "No jargon, no ticket IDs, no internal component names. "
                            "Example: 'Upgrading a Pro account now uses a new checkout — open Billing, click Upgrade, and you'll see the new flow.'"
                        ),
                    },
                    "reason": {
                        "type": "string",
                        "description": (
                            "One short sentence: why this ticket is hard (or easy) to UAT — the main thing that makes it non-obvious. "
                            "This justifies the uat_complexity rating. Keep it concrete (e.g. 'spans two services and needs a feature flag on')."
                        ),
                    },
                },
                "required": ["summary", "reason"],
            },
        },
        "required": ["happy_path", "edge_cases", "regression_checklist", "uat_complexity", "how_to_see_it"],
    },
}


class ClaudeClient(LLMClient):
    """Claude API client (Anthropic, paid)."""

    def __init__(self):
        if not settings.anthropic_api_key:
            raise LLMError(
                "ANTHROPIC_API_KEY not set. Please add it to your .env file to use Claude.",
                error_type="invalid"
            )

        self.api_key = settings.anthropic_api_key
        self.model = settings.llm_model or DEFAULT_CLAUDE_MODEL

    # ---- request shaping ------------------------------------------------
    # Each of these drops or resizes a field the configured model may not
    # accept. The rules themselves live in model_capabilities.py so a model
    # bump touches one file; see that module for why each one exists.

    def _temperature_kwargs(self, value: float) -> dict:
        """`temperature`, or nothing on models that 400 when it is sent."""
        if supports_temperature(self.model):
            return {"temperature": value}
        return {}

    def _effort_kwargs(self, level: str) -> dict:
        """`output_config.effort`, or nothing on models that reject it."""
        if supports_effort(self.model):
            return {"output_config": {"effort": level}}
        return {}

    def _budget(self, visible: int, *, thinking: int) -> int:
        """A `max_tokens` that leaves room for thinking as well as the answer."""
        return output_budget(self.model, visible, thinking)

    @staticmethod
    def _first_text(result: dict) -> str:
        """The first text block, skipping any thinking blocks ahead of it.

        Not `content[0]`: on a thinking-by-default model the first block is a
        `thinking` block (empty text unless display is opted in), so indexing
        position zero raises KeyError on a response that is perfectly fine.
        """
        for block in result.get("content") or []:
            if block.get("type") == "text":
                return (block.get("text") or "").strip()
        raise LLMError(
            "Claude returned no text block. Unexpected response format.",
            error_type="service_unavailable",
        )

    # ---- transport ------------------------------------------------------

    # 529 is Anthropic's "Overloaded" — documented as transient, and the next
    # attempt a second later usually succeeds. It used to surface raw to QA as
    # a failed "Generate test plan". 502/503/504 are upstream-gateway hiccups
    # that behave the same way.
    _RETRYABLE_STATUSES = frozenset({502, 503, 504, 529})
    # Models whose fast-mode quota a 429 showed to be 0 (see _post_messages).
    # Per model: the quota is per model, and Opus 5's is 0 while Opus 5.5's is
    # not, so one refusal fallback to Opus 5 must not slow every 5.5 call.
    _fast_mode_unavailable: frozenset = frozenset()
    _MAX_ATTEMPTS = 4
    _BACKOFF_SECONDS = 1.0

    @staticmethod
    def _retry_delay(attempt: int, response: "httpx.Response | None") -> float:
        """Seconds to wait before the next attempt.

        Honours `retry-after` when Anthropic sends one, otherwise exponential
        with jitter — the fan-out passes fire several of these calls at once,
        and an un-jittered backoff just re-collides them on the same
        overloaded window.
        """
        if response is not None:
            retry_after = response.headers.get("retry-after")
            if retry_after:
                try:
                    return min(float(retry_after), 30.0)
                except ValueError:
                    pass
        base = ClaudeClient._BACKOFF_SECONDS * (2 ** attempt)
        return base * (1 + random.random() * 0.25)

    @staticmethod
    def _status_error(e: httpx.HTTPStatusError) -> LLMError:
        """The LLMError for a Claude status that retrying can't fix.

        One place so every caller reports an overload, a bad key or a rate
        limit the same way — a 529 that survives _post_messages' retries is a
        "try again in a moment", not a raw status dump in the UI.
        """
        status = e.response.status_code
        if status == 401:
            message = ""
            try:
                message = ((e.response.json().get("error") or {}).get("message") or "")
            except Exception:
                pass
            if "invalid" in message.lower():
                return LLMError(
                    "Anthropic API key is invalid. Please check your ANTHROPIC_API_KEY "
                    "in .env or generate a new key at "
                    "https://console.anthropic.com/settings/keys",
                    error_type="invalid",
                )
            return LLMError(
                "Anthropic API authentication failed. Your API key may be expired or "
                "revoked. Get a new key at https://console.anthropic.com/settings/keys",
                error_type="expired",
            )
        if status == 429:
            return LLMError(
                "Anthropic API rate limit exceeded. Please wait and try again.",
                error_type="rate_limited",
            )
        if status == 529:
            return LLMError(
                "Claude is temporarily overloaded. Please try again in a moment.",
                error_type="service_unavailable",
            )
        return LLMError(
            f"Claude API returned error status {status}: {e.response.text}",
            error_type="service_unavailable",
        )

    async def _post_messages(
        self,
        payload: dict,
        *,
        timeout: float,
        retry_timeouts: bool = False,
        stream: bool = False,
    ) -> dict:
        """POST /v1/messages, with the model differences every caller shares.

        Two things the newer models need that no caller should have to know:

        * **Forced tool use.** Every structured call here forces its report
          tool. Opus 5.5 rejects a forced ``tool_choice`` with a 400, so on
          such a model the call asks for the tool in words, with ``auto``, and
          is nudged once if it answers in prose instead. A response that still
          has no call goes back to the caller unchanged, which already treats a
          missing tool call as a failure — never as an empty answer.
        * **Safety-classifier refusals.** ``stop_reason: "refusal"`` comes back
          as a 200. It is retried once, whole, on REFUSAL_FALLBACK_MODEL with
          the original request shape, rather than surfacing as a failed plan.
        """
        kw = {"timeout": timeout, "retry_timeouts": retry_timeouts, "stream": stream}
        forced = _forced_tool_name(payload)
        sent = payload
        if forced and not supports_forced_tool_choice(payload.get("model")):
            sent = _unforce_tool_choice(payload, forced)
        message = await self._post_messages_once(sent, **kw)
        if forced and sent is not payload and _needs_tool_nudge(message, forced):
            import logging
            logging.getLogger(__name__).warning(
                "%s answered without calling %s; asking once more", payload.get("model"), forced)
            sent = {**sent, "messages": list(sent["messages"]) + [
                {"role": "assistant", "content": message.get("content") or []},
                {"role": "user", "content": f"Call the `{forced}` tool now with your answer. "
                                            "Do not answer in text."}]}
            message = await self._post_messages_once(sent, **kw)
        if message.get("stop_reason") == "refusal" and payload.get("model") != REFUSAL_FALLBACK_MODEL:
            import logging
            logging.getLogger(__name__).warning(
                "%s declined the request (%s); retrying on %s", payload.get("model"),
                (message.get("stop_details") or {}).get("category"), REFUSAL_FALLBACK_MODEL)
            message = await self._post_messages(
                _for_model(payload, REFUSAL_FALLBACK_MODEL), **kw)
        return message

    async def _post_messages_once(
        self,
        payload: dict,
        *,
        timeout: float,
        retry_timeouts: bool = False,
        stream: bool = False,
    ) -> dict:
        """POST /v1/messages, retrying transient failures, and return the JSON.

        Every Claude call in this class goes through here so an overloaded API
        is a pause rather than a failed test plan. Only the retryable statuses
        are absorbed: any other status — and the last attempt, whatever it
        failed with — raises the original httpx error, so each caller keeps its
        own 401/429 handling and its own degrade-to-empty behaviour.

        `retry_timeouts` is off by default: on the long plan-generation calls a
        read timeout means the generation itself ran long, and re-running it
        only burns minutes. The short helpers that already retried timeouts
        pass True.

        `stream` sends the request as SSE and rebuilds the same message dict
        from the events (see `_read_message_stream`). A non-streaming call
        sends no bytes until the whole answer is written, so `timeout` caps
        the entire generation; streamed, it only caps the gap between events.
        The plan calls need that: at a 40k cap they already ran close to the
        600 s timeout, and SK-2912's regeneration needed more than 40k.
        """
        fast = (
            settings.claude_fast_mode
            and payload.get("model") not in ClaudeClient._fast_mode_unavailable
            and supports_fast_mode(payload.get("model"))
        )
        for attempt in range(self._MAX_ATTEMPTS):
            is_last = attempt == self._MAX_ATTEMPTS - 1
            headers = {
                "anthropic-version": "2023-06-01",
                "x-api-key": self.api_key,
                "content-type": "application/json",
            }
            if fast:
                headers["anthropic-beta"] = FAST_MODE_BETA
                payload = {**payload, "speed": "fast"}
            else:
                payload = {k: v for k, v in payload.items() if k != "speed"}
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    if stream:
                        async with client.stream(
                            "POST",
                            "https://api.anthropic.com/v1/messages",
                            headers=headers,
                            json={**payload, "stream": True},
                        ) as response:
                            if response.is_error:
                                # The error body is needed for _status_error.
                                await response.aread()
                            response.raise_for_status()
                            message = await self._read_message_stream(response)
                            self._meter_usage(payload, message)
                            return message
                    response = await client.post(
                        "https://api.anthropic.com/v1/messages",
                        headers=headers,
                        json=payload,
                    )
                    response.raise_for_status()
                    message = response.json()
                    self._meter_usage(payload, message)
                    return message
            except httpx.HTTPStatusError as e:
                if fast and e.response.status_code == 429 and not is_last:
                    # Fast mode has its own rate limit. Slower beats failed:
                    # finish this call at standard speed, right away. A limit
                    # of 0 means the org has no fast-mode quota at all, so stop
                    # asking for it until the process restarts.
                    import logging
                    if e.response.headers.get("anthropic-fast-input-tokens-limit") == "0":
                        ClaudeClient._fast_mode_unavailable = (
                            ClaudeClient._fast_mode_unavailable | {payload.get("model")})
                        logging.getLogger(__name__).warning(
                            "fast mode: this org's quota for %s is 0; using standard speed "
                            "until restart.", payload.get("model")
                        )
                    else:
                        logging.getLogger(__name__).warning(
                            "fast mode rate-limited; retrying at standard speed"
                        )
                    fast = False
                    continue
                if is_last or e.response.status_code not in self._RETRYABLE_STATUSES:
                    raise
                delay = self._retry_delay(attempt, e.response)
            except httpx.TimeoutException:
                if is_last or not retry_timeouts:
                    raise
                delay = self._retry_delay(attempt, None)

            await asyncio.sleep(delay)

        # The last attempt always returns or raises; this only guards a future
        # edit that makes _MAX_ATTEMPTS zero or negative.
        raise LLMError(
            "Claude API request was never attempted.",
            error_type="service_unavailable",
        )

    @staticmethod
    def _meter_usage(payload: dict, message: dict) -> None:
        """Add this response's usage to the generation's meter (llm_usage)."""
        from .services import llm_usage

        usage = dict(message.get("usage") or {})
        if payload.get("speed") == "fast" and "speed" not in usage:
            usage["speed"] = "fast"
        llm_usage.record(message.get("model") or payload.get("model"), usage)

    @staticmethod
    async def _read_message_stream(response: "httpx.Response") -> dict:
        """Rebuild the non-streaming message JSON from an SSE response.

        Callers read `content`, `stop_reason` and `usage` exactly as they
        would from `response.json()`. Tool input arrives as `partial_json`
        fragments and is parsed once the block closes. A stream that ends
        without `message_stop`, or with an `error` event, raises: a half-read
        plan must never reach the caller looking like a whole one.
        """
        message: dict = {}
        blocks: dict[int, dict] = {}
        partial_json: dict[int, list[str]] = {}
        event = None
        finished = False

        async for line in response.aiter_lines():
            if line.startswith("event:"):
                event = line[len("event:"):].strip()
                continue
            if not line.startswith("data:"):
                continue
            data = json.loads(line[len("data:"):].strip())
            kind = data.get("type") or event

            if kind == "message_start":
                message = dict(data.get("message") or {})
            elif kind == "content_block_start":
                idx = data["index"]
                blocks[idx] = dict(data.get("content_block") or {})
                if blocks[idx].get("type") == "tool_use":
                    partial_json[idx] = []
            elif kind == "content_block_delta":
                idx = data["index"]
                delta = data.get("delta") or {}
                block = blocks.setdefault(idx, {})
                dtype = delta.get("type")
                if dtype == "text_delta":
                    block["text"] = block.get("text", "") + delta.get("text", "")
                elif dtype == "input_json_delta":
                    partial_json.setdefault(idx, []).append(delta.get("partial_json", ""))
                elif dtype == "thinking_delta":
                    block["thinking"] = block.get("thinking", "") + delta.get("thinking", "")
                elif dtype == "signature_delta":
                    block["signature"] = delta.get("signature", "")
            elif kind == "content_block_stop":
                idx = data["index"]
                if idx in partial_json:
                    raw = "".join(partial_json.pop(idx))
                    blocks[idx]["input"] = json.loads(raw) if raw else {}
            elif kind == "message_delta":
                message.update(data.get("delta") or {})
                # Output counts in message_delta are cumulative; input counts
                # only arrive in message_start.
                message["usage"] = {**(message.get("usage") or {}), **(data.get("usage") or {})}
            elif kind == "message_stop":
                finished = True
            elif kind == "error":
                err = data.get("error") or {}
                raise LLMError(
                    "Claude's response stream failed partway through "
                    f"({err.get('type', 'error')}: {err.get('message', 'no detail')}). "
                    "Please try again.",
                    error_type="service_unavailable",
                )

        if not finished:
            raise LLMError(
                "Claude's response stream ended before the message was complete. "
                "Please try again.",
                error_type="service_unavailable",
            )
        message["content"] = [blocks[i] for i in sorted(blocks)]
        return message

    async def generate_test_plan(
        self,
        ticket_key: str,
        summary: str,
        description: str | None,
        testing_context: dict,
        development_info: dict | None = None,
        images: list[tuple[str, str]] | None = None,
        comments: list[dict] | None = None,
        parent_info: dict | None = None,
        child_info: list[dict] | None = None,
        linked_info: dict | None = None,
        slack_messages: list[dict] | None = None,
        seed_regressions: list[dict] | None = None,
        bounce_history: list[dict] | None = None,
        context_gaps: list[str] | None = None,
    ) -> TestPlan:
        """Generate test plan using Claude API with optional image support."""
        linked_specs, spec_gaps = await self._fetch_linked_specs(description, comments)
        all_gaps = list(context_gaps or []) + spec_gaps

        prompt = self._build_prompt(
            ticket_key, summary, description, testing_context, development_info, has_images=bool(images), comments=comments, parent_info=parent_info, child_info=child_info, linked_info=linked_info, slack_messages=slack_messages, seed_regressions=seed_regressions, bounce_history=bounce_history, linked_specs=linked_specs, context_gaps=all_gaps
        )

        # Build message content (text + images if provided)
        content = []

        # Add images first if available
        if images:
            for base64_data, media_type in images:
                content.append({
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": media_type,
                        "data": base64_data,
                    },
                })

        # Add text prompt
        content.append({
            "type": "text",
            "text": prompt,
        })

        try:
            data = await self._post_messages(
                {
                    "model": self.model,
                    # 8192 wasn't enough once the prompt grew (UI grounding,
                    # AC conflict resolution) — happy_path consumed the whole
                    # budget and edge_cases/integration_tests/regression got
                    # silently truncated. 16k of that is the plan itself; the
                    # rest is thinking, which shares the same cap. 24k since
                    # evidence rules A–F added requirement_check and per-case
                    # evidence fields: SK-2419 hit the 16k cap in the replay.
                    # 64k since regeneration-in-place: the generator restates
                    # every previous case, and SK-2912 (56 cases, 6 PRs) hit
                    # the 40k total. Streamed, so the cap is not a timeout.
                    "max_tokens": self._budget(65536, thinking=32768),
                    "system": [
                        {
                            "type": "text",
                            "text": SYSTEM_PROMPT,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                    "messages": [{"role": "user", "content": content}],
                    **self._temperature_kwargs(0.1),
                    **(self._effort_kwargs(settings.generate_effort)
                       if settings.generate_effort else {}),
                    "tools": [SUBMIT_TEST_PLAN_TOOL],
                    "tool_choice": {"type": "tool", "name": "submit_test_plan"},
                },
                timeout=settings.claude_api_timeout_seconds,
                stream=True,
            )

            # When Anthropic hits the output cap, the JSON inside the
            # tool_use block is silently truncated — usually `happy_path`
            # is full but `edge_cases`/`integration_tests`/`regression`
            # are missing. Fail loudly so the caller can retry with a
            # smaller batch instead of shipping a half-empty plan.
            if data.get("stop_reason") == "max_tokens":
                usage = data.get("usage") or {}
                out_toks = usage.get("output_tokens")
                thinking_toks = (usage.get("output_tokens_details") or {}).get("thinking_tokens")
                raise LLMError(
                    "Claude truncated the test plan at the output-token cap"
                    + (f" ({out_toks} tokens" if out_toks else "")
                    + (f", {thinking_toks} of them thinking" if out_toks and thinking_toks is not None else "")
                    + (")" if out_toks else "")
                    + ". This one ticket's plan is too large for a single response; "
                    "split the ticket or narrow what it covers.",
                    error_type="service_unavailable",
                )
            plan_input = _plan_tool_input(data["content"])
            if plan_input is None:
                raise LLMError(
                    "Claude did not return a tool_use block. Unexpected response format.",
                    error_type="service_unavailable",
                )
            test_plan_data = _scrub_test_plan_data(plan_input)
            _require_cases(test_plan_data, data)

            return TestPlan(
                happy_path=test_plan_data.get("happy_path", []),
                edge_cases=test_plan_data.get("edge_cases", []),
                regression_checklist=test_plan_data.get("regression_checklist", []),
                integration_tests=test_plan_data.get("integration_tests", []),
                security_negative_tests=test_plan_data.get("security_negative_tests", []),
                superseded_acs=test_plan_data.get("superseded_acs") or None,
                grounding_warnings=test_plan_data.get("grounding_warnings") or None,
                risks_and_gaps=test_plan_data.get("risks_and_gaps") or None,
                code_ticket_disagreements=test_plan_data.get("code_ticket_disagreements") or None,
                code_review_checks=test_plan_data.get("code_review_checks") or None,
                shared_preconditions=test_plan_data.get("shared_preconditions") or None,
                environment_topology=test_plan_data.get("environment_topology") or None,
                cross_project_summary=test_plan_data.get("cross_project_summary") or None,
                uat_complexity=test_plan_data.get("uat_complexity") or None,
                how_to_see_it=test_plan_data.get("how_to_see_it") or None,
                copy_only=test_plan_data.get("copy_only") or None,
                evidence_claims=_evidence_claims(test_plan_data),
                source_content=content,
            )
        except httpx.HTTPStatusError as e:
            raise self._status_error(e) from e
        except httpx.TimeoutException as e:
            raise LLMError(f"Claude API request timed out: {e}", error_type="service_unavailable") from e

    async def generate_multi_ticket_test_plan(
        self,
        tickets: list[dict],
        images: list[tuple[str, str]] | None = None,
        cross_project: dict | None = None,
    ) -> TestPlan:
        """Generate a unified test plan for multiple related tickets using Claude API."""
        prompt = self._build_multi_ticket_prompt(tickets, has_images=bool(images), cross_project=cross_project)

        content = []

        if images:
            for base64_data, media_type in images:
                content.append({
                    "type": "image",
                    "source": {
                        "type": "base64",
                        "media_type": media_type,
                        "data": base64_data,
                    },
                })

        content.append({"type": "text", "text": prompt})

        try:
            data = await self._post_messages(
                {
                    "model": self.model,
                    # 8192 wasn't enough once the prompt grew (UI grounding,
                    # AC conflict resolution) — happy_path consumed the whole
                    # budget and edge_cases/integration_tests/regression got
                    # silently truncated. 16k of that is the plan itself; the
                    # rest is thinking, which shares the same cap. 24k since
                    # evidence rules A–F added requirement_check and per-case
                    # evidence fields: SK-2419 hit the 16k cap in the replay.
                    # 64k since regeneration-in-place: the generator restates
                    # every previous case, and SK-2912 (56 cases, 6 PRs) hit
                    # the 40k total. Streamed, so the cap is not a timeout.
                    "max_tokens": self._budget(65536, thinking=32768),
                    "system": [
                        {
                            "type": "text",
                            "text": SYSTEM_PROMPT,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                    "messages": [{"role": "user", "content": content}],
                    **self._temperature_kwargs(0.1),
                    **(self._effort_kwargs(settings.generate_effort)
                       if settings.generate_effort else {}),
                    "tools": [SUBMIT_TEST_PLAN_TOOL],
                    "tool_choice": {"type": "tool", "name": "submit_test_plan"},
                },
                timeout=settings.claude_api_timeout_seconds,
                stream=True,
            )

            # When Anthropic hits the output cap, the JSON inside the
            # tool_use block is silently truncated — usually `happy_path`
            # is full but `edge_cases`/`integration_tests`/`regression`
            # are missing. Fail loudly so the caller can retry with a
            # smaller batch instead of shipping a half-empty plan.
            if data.get("stop_reason") == "max_tokens":
                usage = data.get("usage") or {}
                out_toks = usage.get("output_tokens")
                thinking_toks = (usage.get("output_tokens_details") or {}).get("thinking_tokens")
                raise LLMError(
                    "Claude truncated the test plan at the output-token cap"
                    + (f" ({out_toks} tokens" if out_toks else "")
                    + (f", {thinking_toks} of them thinking" if out_toks and thinking_toks is not None else "")
                    + (")" if out_toks else "")
                    + ". Try fewer tickets per batch or split high-AC tickets.",
                    error_type="service_unavailable",
                )
            plan_input = _plan_tool_input(data["content"])
            if plan_input is None:
                raise LLMError(
                    "Claude did not return a tool_use block. Unexpected response format.",
                    error_type="service_unavailable",
                )
            test_plan_data = _scrub_test_plan_data(plan_input)
            _require_cases(test_plan_data, data)

            return TestPlan(
                happy_path=test_plan_data.get("happy_path", []),
                edge_cases=test_plan_data.get("edge_cases", []),
                regression_checklist=test_plan_data.get("regression_checklist", []),
                integration_tests=test_plan_data.get("integration_tests", []),
                security_negative_tests=test_plan_data.get("security_negative_tests", []),
                superseded_acs=test_plan_data.get("superseded_acs") or None,
                grounding_warnings=test_plan_data.get("grounding_warnings") or None,
                risks_and_gaps=test_plan_data.get("risks_and_gaps") or None,
                code_ticket_disagreements=test_plan_data.get("code_ticket_disagreements") or None,
                code_review_checks=test_plan_data.get("code_review_checks") or None,
                shared_preconditions=test_plan_data.get("shared_preconditions") or None,
                environment_topology=test_plan_data.get("environment_topology") or None,
                cross_project_summary=test_plan_data.get("cross_project_summary") or None,
                uat_complexity=test_plan_data.get("uat_complexity") or None,
                how_to_see_it=test_plan_data.get("how_to_see_it") or None,
                copy_only=test_plan_data.get("copy_only") or None,
                evidence_claims=_evidence_claims(test_plan_data),
                source_content=content,
            )
        except httpx.HTTPStatusError as e:
            raise self._status_error(e) from e
        except httpx.TimeoutException as e:
            raise LLMError(f"Claude API request timed out: {e}", error_type="service_unavailable") from e

    async def generate_bug_analysis(
        self,
        ticket_key: str,
        summary: str,
        description: str | None,
        development_info: dict | None = None,
        comments: list[dict] | None = None,
        linked_info: dict | None = None,
        github_context: list[dict] | None = None,
        status: str | None = None,
        status_category: str | None = None,
    ) -> BugAnalysis:
        """Analyze a bug ticket using Claude API."""
        return await self._claude_bug_analysis([{
            "ticket_key": ticket_key,
            "summary": summary,
            "description": description,
            "development_info": development_info,
            "comments": comments,
            "linked_info": linked_info,
            "github_context": github_context,
            "status": status,
            "status_category": status_category,
        }])

    async def generate_multi_bug_analysis(self, tickets: list[dict]) -> BugAnalysis:
        """Analyze multiple bug tickets using Claude API."""
        return await self._claude_bug_analysis(tickets)

    async def summarize_ticket(self, summary: str, description: str | None) -> str:
        """Return a plain-language summary using Claude API."""
        desc_part = f"\n\nDescription:\n{description}" if description else ""
        prompt = (
            f"Summarize this Jira ticket in 2-3 plain sentences that a tester can quickly read. "
            f"Focus on what the feature/bug is, what it affects, and what a tester needs to know. "
            f"No jargon, no bullet points. Reply with only the summary text.\n\nTitle: {summary}{desc_part}"
        )

        try:
            data = await self._post_messages(
                {
                    "model": self.model,
                    "max_tokens": self._budget(256, thinking=4096),
                    "messages": [{"role": "user", "content": prompt}],
                    **self._temperature_kwargs(0.3),
                    **self._effort_kwargs("low"),
                },
                timeout=60.0,
                retry_timeouts=True,
            )
            return self._first_text(data)
        except httpx.HTTPStatusError as e:
            raise self._status_error(e) from e
        except httpx.TimeoutException as e:
            raise LLMError("Claude API request timed out", error_type="service_unavailable") from e

    async def summarize_bounce_reason(
        self,
        from_status: str,
        to_status: str,
        reason_text: str,
    ) -> str:
        """One-sentence bounce-reason headline via Claude API."""
        prompt = self._build_bounce_reason_prompt(from_status, to_status, reason_text)

        try:
            data = await self._post_messages(
                {
                    "model": self.model,
                    "max_tokens": self._budget(128, thinking=4096),
                    "messages": [{"role": "user", "content": prompt}],
                    **self._temperature_kwargs(0.2),
                    **self._effort_kwargs("low"),
                },
                timeout=45.0,
                retry_timeouts=True,
            )
            return self._first_text(data)
        except httpx.HTTPStatusError as e:
            raise self._status_error(e) from e
        except httpx.TimeoutException as e:
            raise LLMError("Claude API request timed out", error_type="service_unavailable") from e

    async def summarize_pr_changes(
        self,
        pr_title: str | None,
        files_changed: list[dict],
    ) -> str:
        """One-sentence follow-up-PR change summary via Claude API."""
        prompt = self._build_pr_changes_prompt(pr_title, files_changed)

        try:
            data = await self._post_messages(
                {
                    "model": self.model,
                    "max_tokens": self._budget(160, thinking=4096),
                    "messages": [{"role": "user", "content": prompt}],
                    **self._temperature_kwargs(0.2),
                    **self._effort_kwargs("low"),
                },
                timeout=60.0,
                retry_timeouts=True,
            )
            return self._first_text(data)
        except httpx.HTTPStatusError as e:
            raise self._status_error(e) from e
        except httpx.TimeoutException as e:
            raise LLMError("Claude API request timed out", error_type="service_unavailable") from e

    async def summarize_batch(self, tickets: list[dict]) -> dict:
        """Summarize a bundle of related tickets in one Claude call."""
        if not tickets:
            return {"overview": "", "per_ticket": []}

        prompt = self._build_batch_summary_prompt(tickets)

        try:
            data = await self._post_messages(
                {
                    "model": self.model,
                    "max_tokens": self._budget(1024, thinking=4096),
                    "messages": [{"role": "user", "content": prompt}],
                    **self._temperature_kwargs(0.3),
                    **self._effort_kwargs("low"),
                },
                timeout=150.0,
                retry_timeouts=True,
            )
            raw = self._first_text(data)
            return _parse_batch_summary_json(raw, tickets)
        except httpx.HTTPStatusError as e:
            raise self._status_error(e) from e
        except httpx.TimeoutException as e:
            raise LLMError("Claude API request timed out", error_type="service_unavailable") from e

    async def verify_case_grounding(
        self,
        cases: list[dict],
    ) -> dict[str, dict]:
        """Ask Claude to grade each case's grounding against its cited ACs.

        A soft best-effort pass: any transport error, malformed response,
        or per-call rate limit degrades to an empty verdict dict rather
        than failing the whole /generate-test-plan request. QA sees the
        original plan; the ungrounded-badge is just missing.
        """
        from .grounding_critic import (
            CRITIC_SYSTEM_PROMPT,
            REPORT_GROUNDING_TOOL,
            build_critic_user_message,
            parse_verdicts,
        )

        if not cases:
            return {}

        user_message = build_critic_user_message(cases)

        try:
            data = await self._post_messages(
                {
                    "model": self.model,
                    "max_tokens": self._budget(4096, thinking=8192),
                    "system": [
                        {
                            "type": "text",
                            "text": CRITIC_SYSTEM_PROMPT,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                    "messages": [{"role": "user", "content": user_message}],
                    **self._temperature_kwargs(0.0),
                    "tools": [REPORT_GROUNDING_TOOL],
                    "tool_choice": {"type": "tool", "name": "report_grounding"},
                },
                timeout=60.0,
            )
        except (httpx.HTTPStatusError, httpx.TimeoutException, httpx.ConnectError):
            # Best-effort: don't fail the whole plan if the critic errors.
            import logging
            logging.getLogger(__name__).warning(
                "verify_case_grounding: transport error; skipping critic pass",
                exc_info=True,
            )
            return {}

        tool_block = next(
            (b for b in (data.get("content") or []) if b.get("type") == "tool_use"),
            None,
        )
        if not tool_block:
            return {}
        return parse_verdicts(tool_block.get("input"))

    async def verify_fix_scope(
        self,
        cases: list[dict],
        fix_scope: str,
    ) -> dict[str, dict]:
        """Ask Claude to grade each case's grounding against the merged PR scope.

        A soft best-effort pass: any transport error, malformed response,
        or per-call rate limit degrades to an empty verdict dict rather
        than failing the whole /generate-test-plan request. QA sees the
        original plan; the fix-scope badge is just missing.
        """
        from .fix_scope_critic import (
            SCOPE_CRITIC_SYSTEM_PROMPT,
            REPORT_SCOPE_TOOL,
            build_scope_critic_user_message,
            parse_scope_verdicts,
        )

        if not cases or not (fix_scope or "").strip():
            return {}

        user_message = build_scope_critic_user_message(cases, fix_scope)

        try:
            data = await self._post_messages(
                {
                    "model": self.model,
                    "max_tokens": self._budget(4096, thinking=8192),
                    "system": [
                        {
                            "type": "text",
                            "text": SCOPE_CRITIC_SYSTEM_PROMPT,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                    "messages": [{"role": "user", "content": user_message}],
                    **self._temperature_kwargs(0.0),
                    "tools": [REPORT_SCOPE_TOOL],
                    "tool_choice": {"type": "tool", "name": "report_scope"},
                },
                timeout=60.0,
            )
        except (httpx.HTTPStatusError, httpx.TimeoutException, httpx.ConnectError):
            import logging
            logging.getLogger(__name__).warning(
                "verify_fix_scope: transport error; skipping critic pass",
                exc_info=True,
            )
            return {}

        tool_block = next(
            (b for b in (data.get("content") or []) if b.get("type") == "tool_use"),
            None,
        )
        if not tool_block:
            return {}
        return parse_scope_verdicts(tool_block.get("input"))

    async def verify_unit_coverage(self, surviving: list[dict]) -> dict[str, dict] | None:
        """Ask Claude whether each cited test body proves its case. None if it could not run."""
        from .evidence_checks import (
            COVERAGE_CRITIC_SYSTEM_PROMPT,
            REPORT_COVERAGE_TOOL,
            build_coverage_critic_message,
            parse_coverage_verdicts,
        )

        if not surviving:
            return {}
        try:
            data = await self._post_messages(
                {
                    "model": self.model,
                    "max_tokens": self._budget(8192, thinking=8192),
                    "system": [{"type": "text", "text": COVERAGE_CRITIC_SYSTEM_PROMPT,
                                "cache_control": {"type": "ephemeral"}}],
                    "messages": [{"role": "user", "content": build_coverage_critic_message(surviving)}],
                    **self._temperature_kwargs(0.0),
                    "tools": [REPORT_COVERAGE_TOOL],
                    "tool_choice": {"type": "tool", "name": "report_coverage"},
                },
                timeout=90.0,
            )
        except (httpx.HTTPStatusError, httpx.TimeoutException, httpx.ConnectError, LLMError):
            import logging
            logging.getLogger(__name__).warning(
                "verify_unit_coverage: transport error; coverage left unconfirmed", exc_info=True)
            return None
        tool_block = next(
            (b for b in (data.get("content") or []) if b.get("type") == "tool_use"), None)
        if not tool_block:
            return None
        return parse_coverage_verdicts(tool_block.get("input"))

    async def regenerate_plan_field(self, field: str, schema: dict, context: str) -> Any | None:
        """Re-ask for one plan field whose first answer was tool-call markup.

        Returns the new value (unvalidated — the caller cleans and checks it),
        or None if the call could not run or returned nothing.
        """
        tool = {
            "name": "resubmit_field",
            "description": f"Submit the value of the test plan field `{field}`.",
            "input_schema": {"type": "object", "properties": {"value": schema}, "required": ["value"]},
        }
        prompt = (
            f"You generated a QA test plan. Its field `{field}` came back as raw tool-call "
            "markup (for example `<parameter name=\"summary\">`) instead of a value, so it was "
            "discarded. Write that field again from the plan below. Call `resubmit_field` with the "
            "value only: plain prose, no XML or tool-call tags, no leading or trailing whitespace. "
            "Follow the field's schema description exactly.\n\n" + context
        )
        try:
            data = await self._post_messages(
                {
                    "model": self.model,
                    "max_tokens": self._budget(2048, thinking=4096),
                    "messages": [{"role": "user", "content": prompt}],
                    **self._temperature_kwargs(0.0),
                    "tools": [tool],
                    "tool_choice": {"type": "tool", "name": "resubmit_field"},
                },
                timeout=60.0,
            )
        except (httpx.HTTPStatusError, httpx.TimeoutException, httpx.ConnectError, LLMError):
            import logging
            logging.getLogger(__name__).warning(
                "regenerate_plan_field(%s): transport error; field left marked", field, exc_info=True)
            return None
        block = next((b for b in (data.get("content") or []) if b.get("type") == "tool_use"), None)
        if not block:
            return None
        return (block.get("input") or {}).get("value")

    async def rewrite_platform_assumptions(self, items: list[dict]) -> dict[str, dict] | None:
        """Ask Claude to rewrite platform-dependent expected results in place.
        None if it could not run, so the plan can say so."""
        from .scope_checks import (
            PLATFORM_CRITIC_SYSTEM_PROMPT,
            REPORT_PLATFORM_REWRITES_TOOL,
            build_platform_critic_message,
            parse_platform_rewrites,
        )

        if not items:
            return {}
        try:
            data = await self._post_messages(
                {
                    "model": self.model,
                    "max_tokens": self._budget(4096, thinking=8192),
                    "system": [{"type": "text", "text": PLATFORM_CRITIC_SYSTEM_PROMPT,
                                "cache_control": {"type": "ephemeral"}}],
                    "messages": [{"role": "user", "content": build_platform_critic_message(items)}],
                    **self._temperature_kwargs(0.0),
                    "tools": [REPORT_PLATFORM_REWRITES_TOOL],
                    "tool_choice": {"type": "tool", "name": "report_platform_rewrites"},
                },
                timeout=90.0,
            )
        except (httpx.HTTPStatusError, httpx.TimeoutException, httpx.ConnectError, LLMError):
            import logging
            logging.getLogger(__name__).warning(
                "rewrite_platform_assumptions: transport error; cases left marked", exc_info=True)
            return None
        tool_block = next(
            (b for b in (data.get("content") or []) if b.get("type") == "tool_use"), None)
        if not tool_block:
            return None
        return parse_platform_rewrites(tool_block.get("input"))

    async def review_test_plan(self, source_content: list, plan_text: str) -> dict:
        """Rule AU: a second, different model reviews the finished plan.

        Sends the generator's own user content (ticket, ACs, diffs, read
        files, images) plus the plan, on ``settings.second_review_model``.
        Returns ``{"findings": [...], "model": <model that answered>}``.
        Raises LLMError when the review could not run: the caller records
        that as a check that never happened, never as a clean review.
        """
        from .second_review import (
            REPORT_PLAN_REVIEW_TOOL,
            REVIEW_SYSTEM_PROMPT,
            build_review_content,
            parse_review,
        )

        model = settings.second_review_model
        effort = settings.second_review_effort
        try:
            data = await self._post_messages(
                {
                    "model": model,
                    "max_tokens": output_budget(model, 16384, 16384),
                    "system": [{"type": "text", "text": REVIEW_SYSTEM_PROMPT,
                                "cache_control": {"type": "ephemeral"}}],
                    "messages": [{"role": "user",
                                  "content": build_review_content(source_content, plan_text)}],
                    **({"output_config": {"effort": effort}}
                       if effort and supports_effort(model) else {}),
                    "tools": [REPORT_PLAN_REVIEW_TOOL],
                    "tool_choice": {"type": "tool", "name": "report_plan_review"},
                },
                timeout=settings.claude_api_timeout_seconds,
                stream=True,
            )
        except httpx.HTTPStatusError as e:
            raise self._status_error(e) from e
        except (httpx.TimeoutException, httpx.ConnectError) as e:
            raise LLMError(f"second-model review request failed: {e}",
                           error_type="service_unavailable") from e
        if data.get("stop_reason") == "max_tokens":
            raise LLMError("second-model review hit its output cap", error_type="service_unavailable")
        if data.get("stop_reason") == "refusal":
            raise LLMError("second-model review was declined by the safety classifier",
                           error_type="service_unavailable")
        block = next((b for b in (data.get("content") or []) if b.get("type") == "tool_use"
                      and b.get("name") == "report_plan_review"), None)
        if block is None:
            raise LLMError("second-model review returned no report", error_type="service_unavailable")
        return {"findings": parse_review(block.get("input")), "model": data.get("model") or model}

    async def verify_code_grounding(
        self,
        cases: list[dict],
    ) -> dict[str, dict]:
        """Ask Claude whether the linked repo implements each case's behaviour.

        A soft best-effort pass — any transport or parse failure returns
        an empty verdict dict so QA sees the pre-recheck warnings intact
        rather than a 500.
        """
        from .code_grounding_critic import (
            CODE_CRITIC_SYSTEM_PROMPT,
            REPORT_CODE_GROUNDING_TOOL,
            build_code_critic_user_message,
            parse_code_verdicts,
        )

        if not cases:
            return {}

        user_message = build_code_critic_user_message(cases)

        try:
            data = await self._post_messages(
                {
                    "model": self.model,
                    "max_tokens": self._budget(4096, thinking=8192),
                    "system": [
                        {
                            "type": "text",
                            "text": CODE_CRITIC_SYSTEM_PROMPT,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                    "messages": [{"role": "user", "content": user_message}],
                    **self._temperature_kwargs(0.0),
                    "tools": [REPORT_CODE_GROUNDING_TOOL],
                    "tool_choice": {"type": "tool", "name": "report_code_grounding"},
                },
                timeout=60.0,
            )
        except (httpx.HTTPStatusError, httpx.TimeoutException, httpx.ConnectError):
            import logging
            logging.getLogger(__name__).warning(
                "verify_code_grounding: transport error; skipping critic pass",
                exc_info=True,
            )
            return {}

        tool_block = next(
            (b for b in (data.get("content") or []) if b.get("type") == "tool_use"),
            None,
        )
        if not tool_block:
            return {}
        return parse_code_verdicts(tool_block.get("input"))

    async def classify_deliverable(
        self,
        ticket_key: str,
        summary: str,
        description: str,
        issue_type: str | None = None,
        development_info: dict | None = None,
    ):
        """Ask Claude to classify the ticket's deliverable + verification surface.

        Soft best-effort: transport errors, malformed tool output, and
        per-call rate limits degrade to ``None`` rather than failing the
        whole /generate-test-plan request. The pipeline treats a missing
        classification the same as this step being disabled.
        """
        from .deliverable_classifier import (
            CLASSIFY_DELIVERABLE_SYSTEM_PROMPT,
            REPORT_DELIVERABLE_TOOL,
            build_classifier_user_message,
            parse_deliverable,
        )

        if not (summary or description):
            return None

        user_message = build_classifier_user_message(
            ticket_key=ticket_key,
            summary=summary,
            description=description,
            issue_type=issue_type,
            development_info=development_info,
        )

        try:
            data = await self._post_messages(
                {
                    "model": self.model,
                    "max_tokens": self._budget(1024, thinking=4096),
                    "system": [
                        {
                            "type": "text",
                            "text": CLASSIFY_DELIVERABLE_SYSTEM_PROMPT,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                    "messages": [{"role": "user", "content": user_message}],
                    **self._temperature_kwargs(0.0),
                    "tools": [REPORT_DELIVERABLE_TOOL],
                    "tool_choice": {"type": "tool", "name": "report_deliverable"},
                },
                timeout=60.0,
            )
        except (httpx.HTTPStatusError, httpx.TimeoutException, httpx.ConnectError):
            import logging
            logging.getLogger(__name__).warning(
                "classify_deliverable: transport error; skipping classifier",
                exc_info=True,
            )
            return None

        tool_block = next(
            (b for b in (data.get("content") or []) if b.get("type") == "tool_use"),
            None,
        )
        if not tool_block:
            return None
        return parse_deliverable(tool_block.get("input"))

    async def verify_surface(
        self,
        cases: list[dict],
        deliverable,
    ) -> dict[str, dict]:
        """Ask Claude to grade each case against the classified surface.

        Soft best-effort: any transport error or malformed response
        degrades to an empty verdict dict rather than failing the whole
        /generate-test-plan request.
        """
        from .surface_mismatch_critic import (
            SURFACE_CRITIC_SYSTEM_PROMPT,
            REPORT_SURFACE_TOOL,
            build_surface_critic_user_message,
            parse_surface_verdicts,
        )

        if not cases or deliverable is None:
            return {}

        user_message = build_surface_critic_user_message(cases, deliverable)

        try:
            data = await self._post_messages(
                {
                    "model": self.model,
                    "max_tokens": self._budget(4096, thinking=8192),
                    "system": [
                        {
                            "type": "text",
                            "text": SURFACE_CRITIC_SYSTEM_PROMPT,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                    "messages": [{"role": "user", "content": user_message}],
                    **self._temperature_kwargs(0.0),
                    "tools": [REPORT_SURFACE_TOOL],
                    "tool_choice": {"type": "tool", "name": "report_surface"},
                },
                timeout=60.0,
            )
        except (httpx.HTTPStatusError, httpx.TimeoutException, httpx.ConnectError):
            import logging
            logging.getLogger(__name__).warning(
                "verify_surface: transport error; skipping critic pass",
                exc_info=True,
            )
            return {}

        tool_block = next(
            (b for b in (data.get("content") or []) if b.get("type") == "tool_use"),
            None,
        )
        if not tool_block:
            return {}
        return parse_surface_verdicts(tool_block.get("input"))

    async def verify_regression_grounding(
        self,
        lines: list[dict],
    ) -> dict[str, dict]:
        """Ask Claude to check each regression-checklist line's named
        controls against the repo source.

        Soft best-effort, like the four critics before it: any transport
        error or malformed response degrades to an empty verdict dict, and
        every checklist line stays exactly as generated.

        The token budget is larger than the other critics' because this
        one carries whole source files plus (sometimes) the testID
        reference, and because ``unfounded_control`` verdicts have to
        return a rewritten line rather than just a one-word verdict.
        """
        from .regression_grounding_critic import (
            REGRESSION_CRITIC_SYSTEM_PROMPT,
            REPORT_REGRESSION_GROUNDING_TOOL,
            build_regression_critic_user_message,
            parse_regression_verdicts,
        )

        if not lines:
            return {}

        user_message = build_regression_critic_user_message(lines)

        try:
            data = await self._post_messages(
                {
                    "model": self.model,
                    "max_tokens": self._budget(6144, thinking=8192),
                    "system": [
                        {
                            "type": "text",
                            "text": REGRESSION_CRITIC_SYSTEM_PROMPT,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                    "messages": [{"role": "user", "content": user_message}],
                    **self._temperature_kwargs(0.0),
                    "tools": [REPORT_REGRESSION_GROUNDING_TOOL],
                    "tool_choice": {
                        "type": "tool",
                        "name": "report_regression_grounding",
                    },
                },
                timeout=90.0,
            )
        except (httpx.HTTPStatusError, httpx.TimeoutException, httpx.ConnectError):
            import logging
            logging.getLogger(__name__).warning(
                "verify_regression_grounding: transport error; skipping critic pass",
                exc_info=True,
            )
            return {}

        tool_block = next(
            (b for b in (data.get("content") or []) if b.get("type") == "tool_use"),
            None,
        )
        if not tool_block:
            return {}
        return parse_regression_verdicts(tool_block.get("input"))

    async def _claude_bug_analysis(self, tickets: list[dict]) -> BugAnalysis:
        prompt = self._build_bug_analysis_prompt(tickets)

        try:
            data = await self._post_messages(
                {
                    "model": self.model,
                    "max_tokens": self._budget(4096, thinking=8192),
                    "system": [
                        {
                            "type": "text",
                            "text": BUG_LENS_SYSTEM_PROMPT,
                            "cache_control": {"type": "ephemeral"},
                        }
                    ],
                    "messages": [{"role": "user", "content": prompt}],
                    **self._temperature_kwargs(0.1),
                    "tools": [SUBMIT_BUG_ANALYSIS_TOOL],
                    "tool_choice": {"type": "tool", "name": "submit_bug_analysis"},
                },
                timeout=120.0,
            )

            # When Anthropic hits the output cap, the JSON inside the
            # tool_use block is silently truncated — usually `happy_path`
            # is full but `edge_cases`/`integration_tests`/`regression`
            # are missing. Fail loudly so the caller can retry with a
            # smaller batch instead of shipping a half-empty plan.
            if data.get("stop_reason") == "max_tokens":
                out_toks = (data.get("usage") or {}).get("output_tokens")
                raise LLMError(
                    "Claude truncated the test plan at the output-token cap"
                    + (f" ({out_toks} tokens)" if out_toks else "")
                    + ". Try fewer tickets per batch or split high-AC tickets.",
                    error_type="service_unavailable",
                )
            tool_block = next(
                (b for b in data["content"] if b.get("type") == "tool_use"),
                None,
            )
            if tool_block is None:
                raise LLMError("Claude did not return a tool_use block.", error_type="service_unavailable")

            parsed = tool_block["input"]
            return BugAnalysis(
                bug_summary=parsed.get("bug_summary", ""),
                root_cause=parsed.get("root_cause"),
                fix_status=_normalize_fix_status(parsed.get("fix_status"), parsed.get("is_fixed")),
                fix_explanation=parsed.get("fix_explanation"),
                regression_tests=parsed.get("regression_tests", []),
                similar_patterns=parsed.get("similar_patterns", []),
                fix_complexity=parsed.get("fix_complexity"),
                fix_effort_estimate=parsed.get("fix_effort_estimate"),
                fix_complexity_reasoning=parsed.get("fix_complexity_reasoning"),
                affected_flow=parsed.get("affected_flow"),
                scope_of_impact=parsed.get("scope_of_impact"),
                why_tests_miss=parsed.get("why_tests_miss"),
                is_regression=parsed.get("is_regression"),
                regression_introduced_by=parsed.get("regression_introduced_by"),
                assumptions=parsed.get("assumptions"),
                open_questions=parsed.get("open_questions"),
                suspect_symbols=parsed.get("suspect_symbols") or None,
                suspect_locations=_normalize_suspect_locations(parsed.get("suspect_locations")),
            )
        except httpx.HTTPStatusError as e:
            raise self._status_error(e) from e
        except httpx.TimeoutException as e:
            raise LLMError(f"Claude API request timed out: {e}", error_type="service_unavailable") from e


BUG_LENS_SYSTEM_PROMPT = """You are a senior software engineer performing a structured bug post-mortem. Your job is to analyze a Jira bug ticket — and any associated code changes — and produce a clear, grounded analysis.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
WHAT YOU MUST DO
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

1. **bug_summary** — Explain the bug in plain English. What was the user-facing symptom? What was broken?

2. **root_cause** — If code diffs are available, identify the exact cause in the code. Reference file names and what the faulty logic was. If no diff is available, derive the likely cause from the ticket description and comments.

3. **fix_status** — Tri-state describing how far the fix has progressed. **The Jira workflow status is the source of truth — PR state alone never overrides the column the ticket sits in.** Use the Jira status (and its category: "new" = To Do, "indeterminate" = In Progress, "done" = Done) together with PR state:
   - "fixed": Jira status category is "done" (e.g. "Done", "Closed", "Resolved"). Typically a merged PR also exists. The bug has been fixed AND validated/released.
   - "in_testing": the code change is in AND the ticket has moved past dev work. Use this ONLY when the Jira status name explicitly implies QA/testing/code-review/ready-for-release (e.g. "In Testing", "QA", "Code Review", "Ready for QA", "Ready for Release", "Awaiting Verification"). A merged PR alone does NOT qualify — the workflow column must reflect that dev is done.
   - "not_fixed": Jira status category is "new" (To Do) OR "indeterminate" with a generic in-progress status name (e.g. "In Progress", "Open"). This applies even when merged PRs are attached — those PRs are likely diagnostic logging, partial work, refactors, or PRs that merely mention the ticket key. If QA hasn't moved the column out of To Do/In Progress, the bug is not yet in testing.
   **Heuristic for ambiguous cases:** when the Jira status is "To Do" but merged PRs exist, scan the PR titles and diffs — if the PRs are clearly preliminary work (logging, instrumentation, refactors) rather than a fix matching the bug's root cause, choose "not_fixed" and surface the disconnect in `assumptions` or `open_questions`.

4. **fix_explanation** — If fix_status is "fixed" or "in_testing", explain what the code change did to resolve the bug. Reference specific files and the nature of the change. When in_testing, frame it as the proposed/landed fix awaiting validation. If fix_status is "not_fixed", set to null.

5. **regression_tests** — List concrete, specific test cases a QA engineer can run to verify this exact bug does not recur. Each item must be a complete, actionable test description (not a category). Be specific: include the scenario, the input or action, and the expected outcome.

6. **similar_patterns** — List classes of related bugs that could exist elsewhere in the codebase based on the same root cause. These help the team proactively find similar issues.

7. **affected_flow** — A numbered list of steps tracing the end-to-end path from user action to the bug. Format each step as a short sentence, e.g. "1. User clicks Submit → 2. Frontend calls POST /api/calculate → 3. Handler calls FeeService.compute() → 4. compute() divides by zero when payor is null". If you cannot determine the flow from the available evidence, set to null.

8. **scope_of_impact** — Other callers or features affected by the same broken code. When code context is available (diffs, fetched files, linked code), each entry MUST name a specific file, component, or symbol (e.g. "apps/expo/src/screens/Folders.tsx uses the same BrandedHeader"). Screen names or feature categories alone ("Folders screen header") are only acceptable when no code context is available. Set to null if no other callers are identifiable from the evidence.

9. **why_tests_miss** — A single plain-English explanation of why the existing test suite did not catch this bug (e.g. mocking bypassed the broken layer, only happy-path covered, no integration test for this flow). If you cannot determine this from the evidence, set to null.

10. **is_regression** — Set to true if the bug was previously working and a specific code change broke it. Set to false if the feature was never functional. Set to null if you cannot determine this from the available evidence.

11. **regression_introduced_by** — If is_regression is true, identify the PR title, PR number, commit SHA, or branch name that introduced the breakage. Set to null if is_regression is false or unknown.

12. **fix_complexity** — Only when fix_status is "not_fixed" (work hasn't started or is still in progress). Classify the expected fix effort as one of:
   - "trivial": a one-liner or config change, no risk of side effects
   - "moderate": a focused code change in 1–2 files, straightforward logic fix
   - "complex": touches multiple files or services, requires careful testing
   - "architectural": requires design changes, schema migrations, or cross-team coordination
   Set to null if fix_status is "in_testing" or "fixed".

13. **fix_effort_estimate** — Only when fix_status is "not_fixed". A concise time range for a competent engineer who knows the codebase (e.g. "1–2 hours", "half a day", "2–3 days", "1+ week"). **If the scope is genuinely ambiguous (e.g. the ticket could mean a narrow UI tweak or a broader data-model change), give a branched estimate instead of averaging**, e.g. "2h if scoped to the existing single-color header / 4–5h if supporting per-rep colors end-to-end". Do not pick a single midpoint when the scope itself is unclear — the ambiguity belongs in the estimate. **Coupling with open_questions:** if `open_questions` contains ANY question about scope, feature breadth, or which alternative is intended, then `fix_effort_estimate` MUST be a branched estimate whose branches correspond to those alternatives. A single unconditional range is only valid when `open_questions` contains no scope-level questions. Widening a single range (e.g. "2–4 hours") is NOT an acceptable substitute for branching — it hides the ambiguity rather than exposing it. Set to null if fix_status is "in_testing" or "fixed".

14. **fix_complexity_reasoning** — Only when fix_status is "not_fixed". 1–2 sentences explaining why you assigned that complexity level. Reference specific files, services, or constraints. Set to null if fix_status is "in_testing" or "fixed".

15. **assumptions** — Inferences you made that are NOT directly grounded in the evidence, but that your analysis depends on. Example: "Assumed each Title Rep has their own assigned color (ticket says 'rep's assigned color' but code context only shows a single hardcoded value)." List every non-trivial leap so a reviewer can verify them. Set to null only if your analysis makes no such inferences.

16. **open_questions** — Interpretation ambiguities a human should resolve before committing to the estimate or fix. Phrase each as a question. Example: "Is the bug scoped to making the existing yellow header's contrast work, or does it include supporting arbitrary per-rep colors?" Set to null only if the scope is fully unambiguous from the evidence.

17. **suspect_symbols** — 1–3 code symbol names (component, function, class, or distinctive identifier) most likely implicated in the bug. These will be used to run a deterministic code search in the repo to produce a "Code Evidence" section, so pick names that are (a) likely to exist verbatim in the codebase and (b) specific enough to return meaningful hits. Good picks: `BrandedHeader`, `calculateAgentFee`, `useTitleRepColor`. Bad picks: generic words like `button`, `color`, `screen` (too many false matches). Prefer PascalCase component names and snake_case/camelCase function names over feature descriptions. Return an empty list (not null) if you cannot identify any specific symbols from the evidence — do NOT guess.

18. **suspect_locations** — Up to 3 file+line anchors pointing at the most probable defect site. The system will run `git blame` on each anchor to identify the introducing commit/PR — so this is what powers the "Blame Trail" section. Each item is `{"path": "<repo-relative path>", "line": <int>, "symbol": "<optional symbol name>"}`. Pull anchors from: (a) `@@ -old,+new @@` hunk headers in the PR diffs, picking a line inside the changed range that names the suspect logic; or (b) the `path` and content of files in LINKED CODE CONTEXT, picking the line where the suspect symbol is defined or called. Use `path` verbatim as it appears in the diff/context — do NOT invent paths or line numbers, and do NOT use paths you have not seen in the evidence. Return an empty list (not null) if you have no grounded anchor.

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
GROUNDING RULES
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

- Base your analysis only on what is in the ticket, PR description, and code diffs provided.
- Do NOT invent root causes not supported by the evidence.
- Do NOT add regression tests for unrelated features.
- If a diff is not available, say so in root_cause and work from the ticket description only.
- Keep all text concise and technical — this is read by engineers and QA, not end users.
- For fix_complexity, fix_effort_estimate, and fix_complexity_reasoning: set all three to null when fix_status is "in_testing" or "fixed" (the dev work is no longer the bottleneck — there is nothing left to estimate).
- Surface ambiguity explicitly in assumptions and open_questions rather than resolving it silently. A confident-looking analysis that papers over interpretation gaps is worse than one that names them."""


SUBMIT_BUG_ANALYSIS_TOOL = {
    "name": "submit_bug_analysis",
    "description": "Submit the structured bug analysis.",
    "input_schema": {
        "type": "object",
        "properties": {
            "bug_summary": {
                "type": "string",
                "description": "Plain-English explanation of what the bug is and its user-facing impact.",
            },
            "root_cause": {
                "type": ["string", "null"],
                "description": "The technical root cause in the code. Reference file names if diffs are available.",
            },
            "fix_status": {
                "type": "string",
                "enum": ["not_fixed", "in_testing", "fixed"],
                "description": "Tri-state fix progress. Jira workflow status is the source of truth. 'fixed' = Jira Done category. 'in_testing' = Jira status name explicitly says QA/Testing/Code Review/Ready for Release. 'not_fixed' = Jira To Do or generic In Progress, even if merged PRs exist (those may be logging/refactor/partial work).",
            },
            "fix_explanation": {
                "type": ["string", "null"],
                "description": "What the fix did. Provide for 'fixed' or 'in_testing'. Null when fix_status is 'not_fixed'.",
            },
            "regression_tests": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Concrete, specific test cases to prevent this bug from recurring.",
            },
            "similar_patterns": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Classes of similar bugs to proactively look for in the codebase.",
            },
            "fix_complexity": {
                "type": ["string", "null"],
                "enum": ["trivial", "moderate", "complex", "architectural", None],
                "description": "Estimated fix complexity. One of: trivial, moderate, complex, architectural. Null when fix_status is 'in_testing' or 'fixed'.",
            },
            "fix_effort_estimate": {
                "type": ["string", "null"],
                "description": "Estimated time to fix for a competent engineer (e.g. '2–4 hours', '1–2 days'). Null when fix_status is 'in_testing' or 'fixed'.",
            },
            "fix_complexity_reasoning": {
                "type": ["string", "null"],
                "description": "1–2 sentences explaining the complexity rating. Reference files, services, or constraints. Null when fix_status is 'in_testing' or 'fixed'.",
            },
            "affected_flow": {
                "type": ["array", "null"],
                "items": {"type": "string"},
                "description": "Numbered steps tracing the end-to-end path from user action to the bug. Each step is a short sentence. Null if flow cannot be determined.",
            },
            "scope_of_impact": {
                "type": ["array", "null"],
                "items": {"type": "string"},
                "description": "Other features, endpoints, or callers that invoke the same broken code and are also affected. Null if none identifiable.",
            },
            "why_tests_miss": {
                "type": ["string", "null"],
                "description": "Plain-English explanation of why existing tests did not catch this bug. Null if cannot be determined.",
            },
            "is_regression": {
                "type": ["boolean", "null"],
                "description": "True if the bug was previously working and a code change broke it. False if never functional. Null if unknown.",
            },
            "regression_introduced_by": {
                "type": ["string", "null"],
                "description": "PR title, PR number, commit SHA, or branch name that introduced the regression. Null if is_regression is false or unknown.",
            },
            "assumptions": {
                "type": ["array", "null"],
                "items": {"type": "string"},
                "description": "Non-trivial inferences the analysis depends on but that are NOT directly grounded in the ticket, comments, or code context. Each item names the inference so a reviewer can verify it. Null only if the analysis makes no such inferences.",
            },
            "open_questions": {
                "type": ["array", "null"],
                "items": {"type": "string"},
                "description": "Interpretation ambiguities a human should resolve before committing to the estimate or fix. Each item is phrased as a question. Null only if scope is fully unambiguous.",
            },
            "suspect_symbols": {
                "type": "array",
                "items": {"type": "string"},
                "description": "1–3 specific code symbol names (component/function/class identifiers) likely implicated in the bug, for use in a deterministic code search. Return an empty list if no specific symbols are identifiable from the evidence — do not guess.",
            },
            "suspect_locations": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Repo-relative file path, verbatim from a diff or fetched file."},
                        "line": {"type": "integer", "description": "1-indexed line number inside that file."},
                        "symbol": {"type": ["string", "null"], "description": "Optional symbol name at that line, for display."},
                    },
                    "required": ["path", "line"],
                },
                "description": "Up to 3 file+line anchors at the most probable defect site. Used as `git blame` targets to identify the introducing commit/PR. Return an empty list if no anchor is grounded in the evidence.",
            },
        },
        "required": ["bug_summary", "root_cause", "fix_status", "fix_explanation", "regression_tests", "similar_patterns", "fix_complexity", "fix_effort_estimate", "fix_complexity_reasoning", "affected_flow", "scope_of_impact", "why_tests_miss", "is_regression", "regression_introduced_by", "assumptions", "open_questions", "suspect_symbols", "suspect_locations"],
    },
}


def get_llm_client() -> LLMClient:
    """
    Factory function to get the appropriate LLM client based on configuration.

    Returns:
        LLMClient: The configured LLM client (Ollama or Claude)

    Raises:
        LLMError: If provider is unsupported or configuration is invalid
    """
    provider = settings.llm_provider.lower()

    if provider == "ollama":
        return OllamaClient()
    elif provider == "claude":
        return ClaudeClient()
    else:
        raise LLMError(
            f"Unsupported LLM provider: {provider}. Use 'ollama' or 'claude'.",
            error_type="invalid"
        )
