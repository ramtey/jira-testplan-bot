"""Rule AQ: a step that moves to a screen takes a route the app really offers.

SK-1323 (plan 831 v1, sanitized in tests/fixtures/sk1323) had two mobile cases
whose navigation assumed a route without reading the code that decides it:

* happy_path:2 said "Continue onboarding until the personal-information
  (first/last name) step appears" after a fresh email sign-up. The onboarding
  hook routes there only when a LaunchDarkly flag is on AND the account has no
  first/last name; email sign-up always saves both names, so the app went
  straight to the next step. The screen was only reachable by deep link, an
  account with no name (Apple sign-in with the name hidden), or the home
  screen's "Finish your profile" card.
* edge_cases:1 said "Without leaving the sheets, switch to Create Account"
  from Sign In. Sign In declares an ``onSwitchToSignUp`` prop but never
  destructures or renders it: there is no Create Account link. Rule P's own
  critic said "cannot do this", but it cited no file it had read, so the step
  was kept as written.

A correct product then looks blocked, or the tester detours (deep link,
close-and-reopen) and the case can no longer be passed honestly.

What this pass does
-------------------
Every runnable web_ui/mobile case with a navigation step ("go to", "continue
until", "switch to", "open the X screen/sheet/step", "Settings → Profile"), or
with a step rule P disputed, goes to a critic that searches and reads the
client's code. For each such step it finds the code that routes there
(router.push/navigate, a sheet switch handler, a conditional render, a link)
and the conditions that gate it (flags, data state, platform), then says:

* ``unconditional`` — the route is always offered;
* ``conditional`` — with the precondition that makes it true as test data,
  whether a tester can produce it, any documented alternate entry (deep link,
  settings entry), and whether the case's OWN setup makes it false (email
  sign-up always saves the names the flag check needs to be missing);
* ``absent`` — nothing routes there from where the case is (a prop declared
  but never used, no link rendered), with a rewrite to the closest reachable
  flow, or none, meaning drop;
* ``unverified`` — it could not tell, naming the file it should have read.

What code enforces, not the model
---------------------------------
* A route counts only when its citation names a file the critic read in this
  run AND the quoted line is really in that file near the cited line. A
  "prop declared but unused" absence is checked against the file text: if the
  prop is used after all, the absence claim is ignored.
* Conditional and producible → the precondition is added as test data and the
  step names the route. Not producible → the cited alternate entry replaces
  the step, saying why. Neither → the step has no route.
* No route (absent, contradicted by the case's own setup, or not producible
  with no alternate) → the step is never kept: the case is rewritten to the
  critic's closest reachable flow when every navigation step in it is cited
  from a read file, else it leaves the checklist with the reason
  (``case_disposition.route_out_of_uat``). A case QA already passed is only
  marked.
* A step rule P said "cannot do this" must be resolved: a cited route clears
  the dispute; anything else the critic says about it is treated as no route.
  When the critic failed, or said nothing about that case, nothing is known:
  the step is marked "Not runnable as written" and the case needs manual
  verification, but it is never dropped on an outage or on silence.
* Alternate entries have conditions too: one the critic says the case's own
  setup also blocks (an "empty profile only" card after an email sign-up that
  saves the name) is never used.
* Unverified → only the navigation step is marked, with the file it should
  have been checked against; the case's outcome on the screen under test stays.
* Before save (``check_navigation_citations``, from plan_recheck), every
  navigation step in a runnable UI case must have a ``navigation_routes``
  entry citing ``file:line`` and its gating condition, or it is flagged.

Every changed case keeps its original steps and the reason in ``route_check``.
If the critic could not run, the plan says so in ``critics_unavailable``.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Iterable

from .code_exploration import Workspace, _new_result, run_tool_loop
from .diff_budget import allocate_patch_budget
from .surface_inputs import CHECKED_SURFACES, _split_citation, cited_read

logger = logging.getLogger(__name__)

CASE_SECTIONS = ("happy_path", "edge_cases", "integration_tests")

UNVERIFIED_MARKER = "Unverified route (rule AQ) — not checked against {file}:"
NO_ROUTE_MARKER = "No route (rule AQ) — {why}:"
UNRESOLVED_MARKER = ("Not runnable as written (rule AQ) — the surface check says this cannot be done ({why}) "
                     "and the route check could not run to confirm or clear it:")
NOT_CITED_MARKER = ("Route not cited (rule AQ) — no routing code (file:line) and gating condition "
                    "were given for this navigation:")
_AQ_MARKED_RE = re.compile(r"^\s*(?:Unverified route \(rule AQ\)|No route \(rule AQ\)|"
                           r"Route not cited \(rule AQ\)|Not runnable as written \(rule AQ\))", re.I)

#: Rule P's marker when its critic said a step cannot be done but cited no file it read.
DISPUTED_RE = re.compile(
    r"^\s*Unverified — the surface check says (?P<client>.+?) cannot do this \((?P<why>.*)\) "
    r"but cited no file it read \(rule P\):\s*", re.S)

_CODE_STEP_RE = re.compile(r"^\s*(?:Build check|Deploy check)\b", re.I)
_PLACE = r"(?:screen|sheet|bottom sheet|page|step|tab|modal|dialog|drawer|view|panel|flow|form)"
#: Steps that move the tester to another screen, sheet or step.
NAV_STEP_RE = re.compile(
    r"\b(?:go(?:es)?\s+(?:back\s+)?to|navigate[sd]?\s+(?:back\s+)?to|return\s+to|proceed\s+to|advance\s+to"
    r"|get\s+to|land\s+on|arrive\s+at"
    r"|continue\b[^.;]{0,80}?\buntil|keep\s+(?:going|tapping|swiping)\b[^.;]{0,60}?\buntil"
    r"|switch(?:\s+from\b[^.;]{0,60}?)?\s+(?:over\s+|back\s+)?to\b"
    r"|(?:open(?:s|ed)?|reach(?:es|ed)?|enter(?:s|ed)?|show(?:s|ed)?|wait\s+for)\s+(?:the\s+)?[^.;,]{0,50}?\b"
    + _PLACE + r"\b"
    r"|(?:open|go\s+to)\s+[\w' ]{1,30}\s*(?:→|->|›|>)\s*\w)"
    r"|^\s*(?:on|from|in)\s+the\s+[^.;,]{0,50}?\b" + _PLACE + r"\b\s*,",
    re.I)

MAX_TURNS = 8
MAX_SEARCHES = 10
MAX_READS = 14
_DIFF_BUDGET = 16_000
_QUOTE_WINDOW = 4


def _cases(test_plan: Any) -> Iterable[tuple[str, int, dict]]:
    for section in CASE_SECTIONS:
        for i, case in enumerate(getattr(test_plan, section, None) or []):
            if isinstance(case, dict):
                yield section, i, case


def _runnable_ui(case: dict) -> bool:
    if case.get("surface") not in CHECKED_SURFACES or case.get("covered_by_unit_test"):
        return False
    return not (isinstance(case.get("reachability"), dict) and case["reachability"].get("reachable") is False)


def is_navigation_step(text: object) -> bool:
    if not isinstance(text, str) or _CODE_STEP_RE.match(text) or _AQ_MARKED_RE.match(text):
        return False
    return bool(NAV_STEP_RE.search(DISPUTED_RE.sub("", text)))


def navigation_steps(case: dict) -> list[int]:
    """1-based numbers of the steps that move to another screen, sheet or step."""
    return [n for n, s in enumerate(case.get("steps") or [], 1) if is_navigation_step(s)]


def disputed_steps(case: dict) -> dict[int, str]:
    """Steps rule P's critic said cannot be done, without a file it read: step → why."""
    out = {}
    for n, s in enumerate(case.get("steps") or [], 1):
        m = DISPUTED_RE.match(s) if isinstance(s, str) else None
        if m:
            out[n] = m.group("why").strip()
    return out


def strip_dispute(text: str) -> str:
    return DISPUTED_RE.sub("", text, count=1)


def shared_setup(test_plan: Any, case: dict) -> list[dict]:
    """The shared preconditions a case relies on ("Precondition: S1 and S3
    passed"). Their text is part of the case's own setup: a route the case
    needs can be made false by S3 as easily as by the case's own line."""
    pre = case.get("preconditions") or ""
    if not isinstance(pre, str) or not pre:
        return []
    out = []
    for sp in getattr(test_plan, "shared_preconditions", None) or []:
        sid = str(sp.get("id") or "").strip() if isinstance(sp, dict) else ""
        if sid and (sp.get("text") or "").strip() and re.search(rf"(?<![\w-]){re.escape(sid)}(?![\w-])", pre):
            out.append({"id": sid, "text": sp["text"].strip()})
    return out


_SHARED_REF_RE = re.compile(r"Precondition:\s*(?P<names>[^.:]*?)\s+passed(?P<rest>[^.]*\.?)")


def drop_shared_refs(pre: str, ids: set[str]) -> str:
    """Remove shared-precondition ids from a case's "Precondition: … passed"
    references (a rewrite that replaced the setup they described)."""
    if not ids or not isinstance(pre, str):
        return pre

    def fix(m: re.Match) -> str:
        names = [n.strip() for n in re.split(r"\s*,\s*|\s+and\s+", m.group("names")) if n.strip()]
        keep = [n for n in names if n not in ids]
        if keep == names:
            return m.group(0)
        if not keep:
            return ""
        joined = keep[0] if len(keep) == 1 else ", ".join(keep[:-1]) + " and " + keep[-1]
        return f"Precondition: {joined} passed{m.group('rest')}"

    return re.sub(r"\s{2,}", " ", _SHARED_REF_RE.sub(fix, pre)).strip()


def collect_route_items(test_plan: Any) -> list[dict]:
    items = []
    for section, i, case in _cases(test_plan):
        if not _runnable_ui(case):
            continue
        nav, disputed = navigation_steps(case), disputed_steps(case)
        if nav or disputed:
            items.append({"id": f"{section}:{i}", "section": section, "_case": case,
                          "nav_steps": nav, "disputed": disputed,
                          "shared": shared_setup(test_plan, case)})
    return items


# ---------------------------------------------------------------------------
# The critic
# ---------------------------------------------------------------------------

ROUTE_SYSTEM_PROMPT = """You check one thing about manual QA test cases: does each navigation step take a route the app really offers?

A plan is written from a diff. The generator often writes "continue onboarding until step X appears" or "switch from sheet A to sheet B" without reading the code that decides whether that route exists. When the route is conditional (a feature flag, an "only if a field is missing" check, a platform check) or absent (a prop declared but never used, no link rendered), a tester following the steps cannot reach the screen, and a correct product looks broken.

For each case you get the step numbers to check. For each of those steps:
1. Find the code that routes to the step's target from where the case is at that point: router.push / navigate / replace calls, a sheet switch handler and the control that calls it, a conditional render, a link, a redirect. Search the client's repo (search_code), then READ the file (read_file). A search hit alone is not a read.
2. Record every condition that gates that route: feature flags (name them), data state (e.g. "first_name or last_name missing"), platform, role. Cite the file and line of each.
3. Check the case's OWN setup against those conditions. Its setup is its steps, its preconditions AND every shared precondition it relies on ("Precondition: S3 passed" — the text of S3 is given under the case). If any of them makes a condition false (an email sign-up form that always saves first and last name, or "a newly created test account", when the route needs the name missing), set `contradicted_by_case`, citing the file that shows it; when the clash is in a shared precondition, set its `shared_precondition` to that id.
4. Give a status:
   - "unconditional": the route is always offered from there.
   - "conditional": offered only under conditions. Give `precondition`, the test data or setup that makes them true ("an account with no first/last name, e.g. Apple sign-in with the name hidden; LD flag X on in the test environment"), `tester_can_produce` (can a tester set that up on the test environment?), and any documented `alternate_entry` (deep link, settings entry, home card) with its file. An alternate entry has conditions too (a home card that shows only for an empty profile): set `works_with_case_setup` to false when the case's own setup also blocks it.
   - "absent": nothing routes there from where the case is. Say why in `why`. If a component declares a handler prop but never destructures or calls it, give `unused_prop` (the prop name) and cite the component file as `route_source`. If no control renders, cite the file that renders the screen without it.
   - "unverified": you could not find or read the routing code. Give `should_check`: the file (repo:path) it should be checked against.
5. For every unconditional or conditional route, `route_source` is `repo:path:line` of the navigation call or conditional render, and `quote` is that line's code copied exactly (one line, trimmed). Code checks the quote against the file.
6. When a step is absent, or conditional with no condition a tester can produce and no alternate entry, or contradicted by the case's own setup, ALWAYS give the case a `rewrite`: the complete new step list for the closest flow that really reaches the screen under test (for example "close Sign In, then open Create Account from the welcome screen", or "sign in with Apple with the name hidden, so onboarding opens the name step"). Keep every step that tests the change; change only how the tester gets there. Give `navigation_routes` for every navigation step in the rewrite, each citing a file you read. Add `preconditions` for any test data the new route needs. If no reachable flow exists, give no rewrite and set `drop_reason`.

Steps marked DISPUTED were judged "cannot do this" by an earlier check that read no file. Resolve each one: either cite the route that does exist (unconditional/conditional) or say absent. Never leave a disputed step unverified if you can read the screen's file.

Judge only whether the route exists and what gates it, never whether the feature works. Do not spend searches on steps you were not asked about. Call report_navigation_routes exactly once, with one verdict per case id."""

_ROUTE_ITEM = {
    "type": "object",
    "properties": {
        "step": {"type": "integer", "description": "1-based step number in the case as given."},
        "target": {"type": "string", "description": "The screen, sheet or step the step moves to."},
        "status": {"type": "string", "enum": ["unconditional", "conditional", "absent", "unverified"]},
        "route_source": {"type": "string", "description": "repo:path:line of the navigation call / conditional render (or, for absent, of the component that lacks it)."},
        "quote": {"type": "string", "description": "The cited line's code, copied exactly."},
        "how": {"type": "string", "description": "The route to take, in tester terms."},
        "conditions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "condition": {"type": "string"},
                    "kind": {"type": "string", "enum": ["flag", "data", "platform", "role", "other"]},
                    "source": {"type": "string"},
                },
                "required": ["condition", "source"],
            },
        },
        "precondition": {"type": "string"},
        "tester_can_produce": {"type": "boolean"},
        "contradicted_by_case": {
            "type": "object",
            "properties": {"why": {"type": "string"}, "source": {"type": "string"},
                           "shared_precondition": {"type": "string", "description": "Id of the shared precondition (e.g. S3) that makes the condition false, when the clash is there."}},
            "required": ["why", "source"],
        },
        "alternate_entry": {
            "type": "object",
            "properties": {"how": {"type": "string"}, "source": {"type": "string"}, "quote": {"type": "string"},
                           "works_with_case_setup": {"type": "boolean", "description": "False when the case's own setup also blocks this entry."}},
            "required": ["how", "source"],
        },
        "unused_prop": {"type": "string"},
        "why": {"type": "string"},
        "should_check": {"type": "string"},
    },
    "required": ["step", "status"],
}

REPORT_ROUTES_TOOL = {
    "name": "report_navigation_routes",
    "description": "Report, for every case id you were given, the route behind each navigation step you were asked to check.",
    "input_schema": {
        "type": "object",
        "properties": {
            "verdicts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "client": {"type": "string"},
                        "steps": {"type": "array", "items": _ROUTE_ITEM},
                        "rewrite": {
                            "type": "object",
                            "properties": {
                                "steps": {"type": "array", "items": {"type": "string"}},
                                "preconditions": {"type": "string"},
                                "navigation_routes": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "step": {"type": "integer"},
                                            "target": {"type": "string"},
                                            "source": {"type": "string"},
                                            "condition": {"type": "string"},
                                        },
                                        "required": ["step", "source", "condition"],
                                    },
                                },
                                "why": {"type": "string"},
                            },
                            "required": ["steps", "navigation_routes"],
                        },
                        "drop_reason": {"type": "string"},
                    },
                    "required": ["id", "steps"],
                },
            }
        },
        "required": ["verdicts"],
    },
}


def build_route_message(items: list[dict], pull_requests: list[dict], exploration: dict | None) -> str:
    parts = ["## CASES"]
    for item in items:
        c = item["_case"]
        steps = "\n".join(f"  {n}. {s}" for n, s in enumerate(c.get("steps") or [], 1))
        check = sorted(set(item["nav_steps"]) | set(item["disputed"]))
        disputed = "".join(f"\n  DISPUTED step {n}: the earlier check said it cannot be done ({why})"
                           for n, why in sorted(item["disputed"].items()))
        declared = c.get("navigation_routes") or []
        decl = ("\nDeclared routes (the generator's own, unchecked): "
                + json.dumps(declared, ensure_ascii=False)) if declared else ""
        parts.append(
            f"### {item['id']} (surface: {c.get('surface')})\nTitle: {c.get('title')}\n"
            f"Preconditions: {c.get('preconditions') or '-'}\n"
            + "".join(f"  Shared precondition {sp['id']} (part of this case's setup): {sp['text']}\n"
                      for sp in item.get("shared") or [])
            + f"Steps:\n{steps}\n"
            f"Expected: {c.get('expected')}\nCheck steps: {check}{disputed}{decl}")
    parts.append("## PULL REQUESTS AND DIFFS (may be cut to fit; the routing code may not be here)")
    per_pr = _DIFF_BUDGET // max(1, len(pull_requests))
    for pr in pull_requests:
        parts.append(f"- {pr.get('repository')} #{pr.get('number')}: {pr.get('title') or ''}")
        for name, patch, cut in allocate_patch_budget(pr.get("files_changed") or [],
                                                      total_budget=per_pr, per_file_cap=4000):
            parts.append(f"--- {pr.get('repository')}:{name}{' (cut)' if cut else ''}\n{patch}")
    findings = (exploration or {}).get("findings") or []
    if findings:
        parts.append("## WHAT THE CODE EXPLORER FOUND OUTSIDE THE DIFFS")
        for f in findings:
            parts.append(f"- [{f.get('kind')}] {f.get('repo')}:{f.get('path')}:{f.get('lines')} — "
                         f"{f.get('what_it_does')}")
    return "\n\n".join(parts)


def parse_route_verdicts(raw: Any) -> dict[str, dict]:
    out: dict[str, dict] = {}
    verdicts = (raw or {}).get("verdicts") if isinstance(raw, dict) else None
    if isinstance(verdicts, str):  # an array passed as a JSON string (seen with tool-call markup, rule AL)
        try:
            verdicts = json.loads(verdicts)
        except ValueError:
            verdicts = None
    for v in verdicts if isinstance(verdicts, list) else []:
        if isinstance(v, dict) and v.get("id"):
            out[str(v["id"])] = v
    return out


# ---------------------------------------------------------------------------
# Code checks on what the critic cites
# ---------------------------------------------------------------------------

_LINE_RE = re.compile(r"^\s*[\w.-]+/[\w.-]+:\S+?:(\d+)(?:-(\d+))?")
_FILE_LINE_RE = re.compile(r"[\w./()\[\]@+-]+\.\w+:\d+")


def _file_text(source: object, texts: dict[tuple[str, str], str]) -> str | None:
    parts = _split_citation(source)
    if not parts:
        return None
    repo, path = parts
    for (r, p), text in texts.items():
        if r == repo and (p == path or p.endswith("/" + path)):
            return text
    return None


def quote_ok(source: object, quote: object, texts: dict[tuple[str, str], str]) -> bool | None:
    """Is the quoted code in the cited file near the cited line? None when the text is unknown."""
    text = _file_text(source, texts)
    if text is None:
        return None
    q = re.sub(r"\s+", " ", quote or "").strip() if isinstance(quote, str) else ""
    if len(q) < 4:
        return False
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in text.splitlines()]
    m = _LINE_RE.match(source) if isinstance(source, str) else None
    if m:
        lo = int(m.group(1)) - _QUOTE_WINDOW
        hi = int(m.group(2) or m.group(1)) + _QUOTE_WINDOW
        window = lines[max(0, lo - 1):max(0, hi)]
    else:
        window = lines
    return any(q in ln or (len(ln) >= 4 and ln in q) for ln in window)


def prop_declared_but_unused(text: str, prop: str) -> bool | None:
    """True when every mention of ``prop`` in a component file is its type declaration.

    None when the prop is not in the file at all (nothing to judge).
    """
    if not prop or not re.fullmatch(r"\w+", prop):
        return None
    word = re.compile(rf"\b{re.escape(prop)}\b")
    decl = re.compile(rf"^\s*(?:readonly\s+)?{re.escape(prop)}\s*\??\s*:")
    mentions = [ln for ln in text.splitlines() if word.search(ln)]
    if not mentions:
        return None
    return all(decl.match(ln) for ln in mentions)


def _route_backed(r: dict, read_files: set[tuple[str, str]], texts: dict) -> bool:
    if not cited_read(r.get("route_source"), read_files):
        return False
    return quote_ok(r.get("route_source"), r.get("quote"), texts) is not False


def _alternate_backed(r: dict, read_files: set[tuple[str, str]], texts: dict) -> dict | None:
    alt = r.get("alternate_entry")
    if not isinstance(alt, dict) or not (alt.get("how") or "").strip():
        return None
    if not cited_read(alt.get("source"), read_files):
        return None
    if alt.get("quote") and quote_ok(alt.get("source"), alt.get("quote"), texts) is False:
        return None
    return alt


def _absence_backed(r: dict, read_files: set[tuple[str, str]], texts: dict) -> bool:
    src = r.get("route_source")
    if not cited_read(src, read_files):
        return False
    prop = (r.get("unused_prop") or "").strip()
    if prop:
        text = _file_text(src, texts)
        if text is not None and prop_declared_but_unused(text, prop) is False:
            return False  # the prop is used after all: the absence claim is wrong
    return True


def _conditions_text(r: dict) -> str:
    conds = [c.get("condition", "").strip() for c in r.get("conditions") or []
             if isinstance(c, dict) and (c.get("condition") or "").strip()]
    return " AND ".join(conds) or (r.get("why") or "").strip() or "a condition the critic did not name"


def _prefix(text: str, marker: str) -> str:
    return text if _AQ_MARKED_RE.match(text) else f"{marker} {text}".rstrip()


def _should_check(r: dict | None, pull_requests: list[dict]) -> str:
    s = ((r or {}).get("should_check") or "").strip()
    if s:
        return s
    repos = sorted({pr.get("repository") for pr in pull_requests if pr.get("repository")})
    return f"the client's router/navigation code ({', '.join(repos) or 'repo unknown'})"


def _owner(pull_requests: list[dict]) -> str:
    repos = sorted({pr.get("repository") for pr in pull_requests if pr.get("repository")})
    return f"Owners of {', '.join(repos)}" if repos else "The team that owns the changed code"


def _valid_rewrite(rw: object, read_files: set[tuple[str, str]]) -> bool:
    """Every navigation step in the rewrite cites a read file, with its condition."""
    if not isinstance(rw, dict):
        return False
    steps = [s for s in rw.get("steps") or [] if isinstance(s, str) and s.strip()]
    if not steps:
        return False
    routes = {e.get("step"): e for e in rw.get("navigation_routes") or [] if isinstance(e, dict)}
    if any(not isinstance(n, int) or not 1 <= n <= len(steps) for n in routes):
        return False
    if not any(cited_read(e.get("source"), read_files) and (e.get("condition") or "").strip()
               for e in routes.values()):
        return False  # a new route with nothing behind it
    for n, s in enumerate(steps, 1):
        if not is_navigation_step(s):
            continue
        e = routes.get(n)
        if not e or not cited_read(e.get("source"), read_files) or not (e.get("condition") or "").strip():
            return False
    return True


# ---------------------------------------------------------------------------
# Applying verdicts
# ---------------------------------------------------------------------------

#: Fields keyed by step number; meaningless once the steps are replaced.
_STEP_FIELDS = ("step_grounding", "unverified_steps", "note_backed_steps", "surface_inputs", "navigation_routes")


def _entry(n: int, r: dict, *, condition: str, source: str | None = None, **extra) -> dict:
    return {"step": n, "target": (r.get("target") or "").strip(), "source": source or r.get("route_source"),
            "condition": condition, **extra}


def apply_route_verdicts(test_plan: Any, items: list[dict], verdicts: dict[str, dict],
                         read_files: set[tuple[str, str]], texts: dict[tuple[str, str], str], *,
                         protected_titles: frozenset[str] = frozenset(),
                         pull_requests: list[dict] | None = None, critic_ran: bool = True) -> dict:
    """Apply each verdict in place (rewrites replace the case at its own index).

    ``critic_ran`` is False when the critic failed or never reported. Then
    nothing is known about any route: navigation steps are marked unverified
    and a step rule P disputed is marked not runnable as written. A failed
    check is never turned into "no route exists" (that would drop a case on
    an outage).
    """
    prs = pull_requests or []
    changes: dict[str, list] = {"confirmed": [], "preconditioned": [], "alternate_entry": [],
                                "rewritten": [], "routed_out": [], "marked": [], "unverified": []}
    findings: list[dict] = []
    replacements: dict[tuple[str, int], dict] = {}

    for item in items:
        case, cid = item["_case"], item["id"]
        v = verdicts.get(cid) or {}
        # Silence about a case is not a finding about it: with no verdict for
        # this case, nothing is known, exactly as when the critic did not run.
        case_ran = critic_ran and bool(v)
        reports = {r["step"]: r for r in v.get("steps") or []
                   if isinstance(r, dict) and isinstance(r.get("step"), int) and not isinstance(r.get("step"), bool)}
        steps = case["steps"]
        entries: list[dict] = []
        blocked: list[tuple[int, str]] = []
        added_pre: list[str] = []
        statuses: set[str] = set()
        shared_ids = {sp["id"] for sp in item.get("shared") or []}
        clashing_shared: set[str] = set()

        for n in sorted(set(item["nav_steps"]) | set(item["disputed"])):
            if not 1 <= n <= len(steps):
                continue
            r = reports.get(n) or {}
            status = r.get("status")
            disputed = n in item["disputed"]
            if status == "absent" and _absence_backed(r, read_files, texts):
                why = (r.get("why") or "").strip() or "nothing routes there from this point"
                if r.get("unused_prop"):
                    why = f"{why} ({r['unused_prop']} is declared but never used, {r.get('route_source')})"
                blocked.append((n, why))
                continue
            if status in ("unconditional", "conditional") and _route_backed(r, read_files, texts):
                contra = r.get("contradicted_by_case")
                contra = contra if isinstance(contra, dict) and (contra.get("why") or "").strip() else None
                # An uncited "the case's own setup makes this false" still counts
                # when the critic's rewrite is backed: the rewrite is what is used.
                if status == "conditional" and contra and (
                        cited_read(contra.get("source"), read_files)
                        or _valid_rewrite(v.get("rewrite"), read_files)):
                    blocked.append((n, f"the route needs {_conditions_text(r)} ({r.get('route_source')}), but "
                                       f"{(contra.get('why') or '').strip()} ({contra.get('source')})"))
                    named = {str(contra.get("shared_precondition") or "").strip()} | set(
                        re.findall(r"(?<![\w-])S\d+(?![\w-])", contra.get("why") or ""))
                    clashing_shared |= named & shared_ids
                    alt = _alternate_backed(r, read_files, texts)
                    if alt is not None and alt.get("works_with_case_setup") is True:
                        item.setdefault("_alts", {})[n] = (alt, r)
                    continue
                base = strip_dispute(steps[n - 1]) if disputed else steps[n - 1]
                if status == "unconditional":
                    steps[n - 1] = f"{base} [Route (rule AQ): {r.get('route_source')}]" if disputed else base
                    entries.append(_entry(n, r, condition="none — always offered from here"))
                    statuses.add("confirmed")
                    continue
                cond = _conditions_text(r)
                pre = (r.get("precondition") or "").strip()
                if r.get("tester_can_produce") is True and pre:
                    added_pre.append(f"Route precondition for step {n} (rule AQ): {pre.rstrip('.')}.")
                    step = f"{base} [Route (rule AQ): only when {cond} — {r.get('route_source')}]"
                    if contra:
                        # Said to clash with the case's own setup, without a file read or a usable rewrite.
                        step = _prefix(step, UNVERIFIED_MARKER.format(
                            file=f"{contra.get('source') or 'the case setup'} (the critic says "
                                 f"{contra['why'].strip().rstrip('.')})"))
                        statuses.add("unverified")
                    steps[n - 1] = step
                    entries.append(_entry(n, r, condition=cond, precondition=pre,
                                          **({"status": "unverified"} if contra else {})))
                    statuses.add("preconditioned")
                    continue
                alt = _alternate_backed(r, read_files, texts)
                if alt is not None and alt.get("works_with_case_setup") is not False:
                    steps[n - 1] = (f"{alt['how'].strip().rstrip('.')} (alternate entry, rule AQ: the usual route "
                                    f"needs {cond}, which a tester cannot set up; entry: {alt.get('source')})")
                    entries.append(_entry(n, r, condition=cond, alternate_entry=alt))
                    statuses.add("alternate_entry")
                    continue
                blocked.append((n, f"the route needs {cond} ({r.get('route_source')}), which a tester cannot "
                                   "set up, and no alternate entry was found"))
                continue
            # Unverified, uncited, a quote that is not in the file, or no report at all.
            if disputed and not case_ran:
                steps[n - 1] = _prefix(strip_dispute(steps[n - 1]),
                                       UNRESOLVED_MARKER.format(why=item["disputed"][n]))
                case["needs_manual_verification"] = True
                entries.append({"step": n, "target": (r.get("target") or "").strip(), "status": "unverified",
                                "should_check": _should_check(r, prs), "source": None, "condition": None})
                statuses.add("unverified")
                continue
            if disputed:
                blocked.append((n, f"the surface check says it cannot be done ({item['disputed'][n]}) and no "
                                   "route to it was found in code"))
                continue
            should = _should_check(r, prs)
            steps[n - 1] = _prefix(steps[n - 1], UNVERIFIED_MARKER.format(file=should))
            entries.append({"step": n, "target": (r.get("target") or "").strip(), "status": "unverified",
                            "should_check": should, "source": None, "condition": None})
            statuses.add("unverified")

        title = case.get("title") or ""
        if blocked:
            reason = "; ".join(f"step {n}: {why}" for n, why in blocked)
            record = {"original_steps": list(steps), "original_title": title, "reason": reason,
                      "blocked_steps": [n for n, _ in blocked]}
            if title in protected_titles:
                for n, why in blocked:
                    steps[n - 1] = _prefix(strip_dispute(steps[n - 1]), NO_ROUTE_MARKER.format(why=why))
                case["navigation_routes"] = entries
                case["route_check"] = {**record, "status": "marked_passed_case"}
                changes["marked"].append(cid)
                findings.append(_finding(item, "marked", reason))
                continue
            rw = v.get("rewrite")
            alts = item.get("_alts") or {}
            if _valid_rewrite(rw, read_files):
                new = {k: val for k, val in case.items() if k not in _STEP_FIELDS}
                new["steps"] = [s.strip() for s in rw["steps"] if isinstance(s, str) and s.strip()]
                # Notes on other steps count only when they cite a file the critic read.
                new["navigation_routes"] = [
                    {"step": e["step"], "target": (e.get("target") or "").strip(), "source": e["source"],
                     "condition": (e.get("condition") or "").strip()}
                    for e in rw.get("navigation_routes") or []
                    if isinstance(e, dict) and cited_read(e.get("source"), read_files)]
                # The shared setup that blocked the route no longer applies to the rewritten flow.
                pres = [p for p in [drop_shared_refs(case.get("preconditions") or "", clashing_shared), *added_pre,
                                    (f"Route precondition (rule AQ): {rw['preconditions'].strip()}"
                                     if (rw.get("preconditions") or "").strip() else "")] if p]
                new["preconditions"] = " ".join(pres)
                new["route_check"] = {**record, "status": "rewritten",
                                      "why": (rw.get("why") or "").strip(),
                                      **({"dropped_shared_preconditions": sorted(clashing_shared)}
                                         if clashing_shared else {})}
                replacements[(item["section"], int(cid.split(":")[1]))] = new
                changes["rewritten"].append(cid)
                findings.append(_finding(item, "fixed", f"rewritten to a reachable flow — {reason}"))
                continue
            if all(n in alts for n, _ in blocked):
                for n, why in blocked:
                    alt, r = alts[n]
                    steps[n - 1] = (f"{alt['how'].strip().rstrip('.')} (alternate entry, rule AQ: the usual route "
                                    f"is not reachable from this case's setup; entry: {alt.get('source')})")
                    entries.append(_entry(n, r, condition=_conditions_text(r), alternate_entry=alt))
                case["navigation_routes"] = entries
                if added_pre:
                    case["preconditions"] = " ".join([case.get("preconditions") or "", *added_pre]).strip()
                case["route_check"] = {**record, "status": "alternate_entry"}
                changes["alternate_entry"].append(cid)
                findings.append(_finding(item, "fixed", f"alternate entry used — {reason}"))
                continue
            drop = (v.get("drop_reason") or "").strip()
            case["reachability"] = {
                "reachable": False,
                "reason": f"No route reaches the screen under test (rule AQ): {reason}"
                          + (f". {drop}" if drop else ""),
                "original_title": title, "original_expected": case.get("expected"),
                "owner": _owner(prs),
                "suggested_ticket": f"Rewrite with a reachable route, or add a unit test for: {title}",
            }
            case["route_check"] = {**record, "status": "routed_out"}
            changes["routed_out"].append(cid)
            findings.append(_finding(item, "moved", reason))
            continue

        if added_pre:
            case["preconditions"] = " ".join([case.get("preconditions") or "", *added_pre]).strip()
        kept = [e for e in case.get("navigation_routes") or []
                if isinstance(e, dict) and e.get("step") not in {x["step"] for x in entries}
                and e.get("step") not in item["nav_steps"]]
        case["navigation_routes"] = sorted(kept + entries, key=lambda e: e.get("step") or 0)
        if "unverified" in statuses:
            case["route_check"] = {"status": "partly_checked",
                                   "unverified_steps": [e["step"] for e in entries if e.get("status") == "unverified"]}
            changes["unverified"].append(cid)
            findings.append(_finding(item, "marked", "navigation step(s) "
                                     + ", ".join(str(e["step"]) for e in entries if e.get("status") == "unverified")
                                     + " not checked against the routing code"))
        else:
            case["route_check"] = {"status": "checked"}
        for k in ("preconditioned", "alternate_entry", "confirmed"):
            if k in statuses:
                changes[k].append(cid)
        if "preconditioned" in statuses:
            findings.append(_finding(item, "fixed", "route precondition added for a conditional route"))
        if "alternate_entry" in statuses:
            findings.append(_finding(item, "fixed", "alternate entry named for a route a tester cannot produce"))

    for (section, idx), new in replacements.items():
        getattr(test_plan, section)[idx] = new
    changes["findings"] = findings
    changes["verdicts"] = verdicts
    return changes


def _finding(item: dict, action: str, reason: str) -> dict:
    return {"section": item["section"], "title": (item["_case"].get("title") or "")[:140], "rule": "AQ",
            "action": action, "reason": reason[:600]}


class _RecordingGitHub:
    """Passes every call through and keeps the text of each file read, so code can check quotes."""

    def __init__(self, github):
        self._github = github
        self.texts: dict[tuple[str, str], str] = {}

    def __getattr__(self, name):
        return getattr(self._github, name)

    async def fetch_files_at_ref(self, repo, ref, paths, *a, **k):
        files = await self._github.fetch_files_at_ref(repo, ref, paths, *a, **k)
        for p, text in (files or {}).items():
            if isinstance(text, str):
                self.texts[(repo, p)] = text
        return files


async def run_navigation_route_critic(llm: Any, github: Any, test_plan: Any,
                                      dev_infos: Iterable[dict | None], *,
                                      exploration: dict | None = None,
                                      protected_titles: frozenset[str] = frozenset()) -> tuple[dict, str | None]:
    """Rule AQ. Returns ``(changes, gap)``; ``gap`` says what was not checked when the critic could not run."""
    changes: dict = {"confirmed": [], "preconditioned": [], "alternate_entry": [], "rewritten": [],
                     "routed_out": [], "marked": [], "unverified": [], "findings": []}
    items = collect_route_items(test_plan)
    if not items:
        return changes, None
    prs = [pr for dev in dev_infos for pr in ((dev or {}).get("pull_requests") or [])
           if isinstance(pr, dict) and pr.get("repository")]
    tail = (f"so the navigation steps of {len(items)} UI case(s) were not checked against the app's "
            "routing code (rule AQ)")
    if not prs:
        return changes, f"no linked PRs to search from, {tail}"
    if not hasattr(llm, "_post_messages"):
        return changes, None
    recorder = _RecordingGitHub(github)
    ws = Workspace(recorder, prs, max_searches=MAX_SEARCHES, max_reads=MAX_READS)
    result = _new_result()
    try:
        raw = await run_tool_loop(
            llm, ws, system=ROUTE_SYSTEM_PROMPT, first_message=build_route_message(items, prs, exploration),
            report_tool=REPORT_ROUTES_TOOL, max_turns=MAX_TURNS, result=result)
    except Exception as e:  # never fails the plan; the gap says what was skipped
        logger.warning("navigation route critic failed: %s", e, exc_info=True)
        raw, gap = None, f"the navigation route critic could not run ({type(e).__name__}), {tail}"
    else:
        gap = None if raw is not None else f"the navigation route critic {result['error']}, {tail}"
        if raw is not None and not parse_route_verdicts(raw):
            gap = f"the navigation route critic returned no usable verdicts, {tail}"
    # Even with no verdicts, code still applies the rules: disputed steps are
    # not kept as written, and every other navigation step is marked unverified.
    changes = apply_route_verdicts(test_plan, items, parse_route_verdicts(raw), ws.read_files, recorder.texts,
                                   protected_titles=protected_titles, pull_requests=prs,
                                   critic_ran=raw is not None)
    changes["usage"] = result["usage"]
    changes["searches"], changes["reads"] = ws.searches, ws.reads
    return changes, gap


# ---------------------------------------------------------------------------
# Before save: every navigation step cites its route (code only)
# ---------------------------------------------------------------------------


def _entry_cites(e: object) -> bool:
    if not isinstance(e, dict) or e.get("status") == "unverified":
        return False
    return bool(_FILE_LINE_RE.search(str(e.get("source") or ""))) and bool(str(e.get("condition") or "").strip())


def check_navigation_citations(test_plan: Any, report: dict) -> int:
    """Flag every navigation step in a runnable UI case that does not cite its route and condition."""
    n_flagged = 0
    for section, _, case in _cases(test_plan):
        if not _runnable_ui(case):
            continue
        by_step = {e.get("step"): e for e in case.get("navigation_routes") or [] if isinstance(e, dict)}
        flagged = []
        for n in navigation_steps(case):
            if _entry_cites(by_step.get(n)):
                continue
            case["steps"][n - 1] = _prefix(case["steps"][n - 1], NOT_CITED_MARKER)
            flagged.append(n)
        if flagged:
            n_flagged += len(flagged)
            report.setdefault("findings", []).append({
                "section": section, "title": (case.get("title") or "")[:140], "rule": "AQ", "action": "marked",
                "reason": f"step(s) {', '.join(map(str, flagged))}: navigation with no routing code (file:line) "
                          "and gating condition cited"})
            case.setdefault("grounding_downgrades", []).append(
                {"claim": "rule AQ: navigation route", "reason": f"step(s) {flagged} cite no routing code"})
    return n_flagged


def summarize(changes: dict) -> str:
    return json.dumps({k: changes.get(k) for k in ("confirmed", "preconditioned", "alternate_entry", "rewritten",
                                                    "routed_out", "marked", "unverified", "searches", "reads")})
