"""Rule AO: a regression line is "at risk via X" only if the feature reaches X.

SK-3219 (plan 798 v1) listed, at 🔴, "Lightning Fill contacts email validation
— at risk via String+Additions.swift:131-132, which now uses the same
FieldValidator.validateEmail rule". The PR changed ``String.isValidEmail`` to
delegate to ``FieldValidator.validateEmail``. Lightning Fill never calls
``isValidEmail``: it calls ``validateEmail`` directly, and the PR did not touch
``validateEmail``. So the change cannot alter Lightning Fill, a tester built an
expensive fixture to re-test a path the change cannot reach, and a pass proved
nothing. The line was already marked "Unverified — assumption (no code shows
this)": the generator knew it had not traced the call and still wrote it at
the top priority. It cited a file the PR changed, so the anchor check in
``case_disposition.regression_anchor`` let it through. Citing a changed file
says nothing about whether the feature calls the part of it that changed.

The prompt now asks for the changed symbol and a caller chain on every line
("at risk via <changed file>:<line> (<symbol>). Chain: <entry file>:<line> →
… → <changed file>:<line>"). This pass does not trust that it did:

1. **The symbol changed.** The changed symbols of each file are the
   declarations enclosing the diff's added, removed and edited lines (read
   from the file at the PR head when the index has it, else from the patch).
   A line that names a symbol for the cited file which the diff did not
   change is moved out of the checklist.
2. **Each hop reaches the next.** Every file in the chain is read at the PR
   head and must mention the next hop's symbol; the last hop must mention a
   changed symbol of the cited file.
3. **A feature that calls an unchanged sibling is not at risk.** When a hop
   does not mention a changed symbol but does mention something the changed
   code calls and the PR did not change (the helper a wrapper now delegates
   to), the line moves to the low-confidence list as "uses <symbol>, not
   changed by this PR".
4. **No chain, no 🔴.** A line with no chain is still checked: when its area
   is the changed file's own area (``Create Transaction`` and
   ``CreateTransactionFormViewModel.swift``) the file is the feature. Otherwise
   the repo tree is searched for the area's files and those are read: one that
   calls a changed symbol completes the chain (written onto the line); one
   that calls only an unchanged sibling is rule 3; nothing found moves the
   line out of the checklist with the missing hop named.

A line is moved by rewriting it with a marker, without its priority emoji;
``route_out_of_uat`` moves marked lines to ``regression_low_confidence``. The
frontend shows that list's lines verbatim, so the reason is in the text.
Lines QA already passed are never touched. A hop that could not be read is
"unchecked", never "not at risk": a failed read is not evidence of absence.
"""

from __future__ import annotations

import logging
import posixpath
import re
from typing import Any, Iterable

from .build_targets import cited_paths, path_matches

logger = logging.getLogger(__name__)

RULE = "AO"
NOT_AT_RISK_MARKER = "Not at risk from this change (rule AO):"
UNTRACED_MARKER = "Untraced (rule AO):"
#: What ``route_out_of_uat`` matches to move a line to the low-confidence list.
MOVED_RE = re.compile(r"^\s*(?:Not at risk from this change|Untraced) \(rule AO\):\s*(.*?)\s+—\s", re.S)

MAX_DISCOVERY_READS = 6
_SOURCE_EXT = (".swift", ".m", ".mm", ".kt", ".kts", ".java", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
               ".py", ".rb", ".go", ".cs", ".php", ".dart", ".scala", ".rs", ".vue", ".svelte")
_PRIORITY_RE = re.compile(r"^(\s*(?:🔴|🟡|🟢)\s*)")
_ASSUMPTION_RE = re.compile(r"^\s*(?:⚠️\s*)?Unverified\b[^:]{0,80}:\s*", re.I)
_AT_RISK_RE = re.compile(r"\bat risk via\b", re.I)
_CHAIN_RE = re.compile(r"\b(?:Call\s+)?(?:Chain|Via|Call path)\s*(?:\([^)]*\))?\s*:\s*(.+?)(?=\.\s+(?:Steps|Runs as|"
                       r"Expected|Check|From history)\b|\.\s*$|$)", re.I | re.S)
_STEPS_RE = re.compile(r"\b(?:Steps|Runs as)\s*:", re.I)

# --- declarations ----------------------------------------------------------------

_MODIFIERS = (r"(?:(?:@[\w.]+(?:\([^)]*\))?|public|private|internal|fileprivate|open|static|final|override|"
              r"async|export|default|protected|abstract|class|mutating|nonmutating|lazy|weak|unowned|suspend|"
              r"inline|operator|infix|prefix|postfix|readonly|required|convenience|dynamic|nonisolated|"
              r"virtual|sealed|partial|extern|unsafe|pub(?:\([^)]*\))?)\s+)*")
_TYPE_KEYWORDS = r"class|struct|enum|protocol|interface|extension|object|trait|impl|record|namespace"
_TYPE_DECL_RE = re.compile(rf"^\s*{_MODIFIERS}(?:data\s+|sealed\s+|abstract\s+)*(?:{_TYPE_KEYWORDS})\s+([A-Za-z_]\w*)")
_FUNC_DECL_RE = re.compile(rf"^\s*{_MODIFIERS}(?:func|fun|def|function\*?|fn|type|subscript)\s+([A-Za-z_]\w*)")
_VAR_DECL_RE = re.compile(rf"^\s*{_MODIFIERS}(?:var|let|val|const)\s+([A-Za-z_]\w*)")
_METHOD_DECL_RE = re.compile(r"^\s*(?:(?:public|private|protected|internal|static|async|override|final|virtual|"
                             r"abstract|get|set)\s+)*(?:[\w<>\[\],.?]+\s+)?([A-Za-z_]\w*)\s*\([^)]*\)\s*"
                             r"(?::\s*[\w<>\[\],.?| ]+)?\s*(?:throws\s+[\w., ]+)?\{\s*$")
#: Java / C# method with at least one modifier, brace on the next line (Allman).
_TYPED_METHOD_DECL_RE = re.compile(r"^\s*(?:\[[^\]]*\]\s*)*(?:(?:public|private|protected|internal|static|async|"
                                   r"override|virtual|abstract|sealed|final|synchronized|partial|extern|new)\s+)+"
                                   r"[\w<>\[\],.?]+(?:\s*<[^>]*>)?\s+([A-Za-z_]\w*)\s*(?:<[^>]*>)?\s*\(")
_ARROW_DECL_RE = re.compile(r"^\s*(?:export\s+)?(?:const|let|var)?\s*([A-Za-z_]\w*)\s*[:=]\s*(?:async\s*)?"
                            r"(?:function\b|\([^)]*\)\s*(?::\s*[^=]+)?=>|\w+\s*=>)")
#: CommonJS: ``exports.handler = async (event) => {``, ``module.exports.run = function``.
_EXPORTS_DECL_RE = re.compile(r"^\s*(?:module\.)?exports\.([A-Za-z_]\w*)\s*=")
_NOT_NAMES = frozenset({
    "if", "for", "while", "switch", "catch", "guard", "return", "else", "do", "try", "when", "with", "match",
    "repeat", "defer", "using", "lock", "foreach", "elif", "except", "finally", "synchronized", "until",
    "unless", "loop", "select", "where", "in", "is", "as", "new", "self", "super", "this", "init", "deinit",
    "print", "println", "true", "false", "nil", "null", "none", "some", "let", "var", "func", "case",
    "string", "int", "bool", "double", "float", "list", "map", "set", "array", "dictionary", "optional",
    "await", "async", "throw", "throws", "typeof", "instanceof", "void", "assert", "require", "import",
})


#: Languages that declare a method as a bare ``name(args) {`` (JS/TS class
#: methods) or with a return type and no keyword (Java, C#). In Swift, Kotlin,
#: Python, Go or Rust that shape is a call with a trailing closure —
#: ``VStack(spacing: 8) {``, ``withAnimation(.default) {`` — never a declaration.
_BARE_METHOD_EXT = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".java", ".cs", ".php", ".dart", ".scala",
                    ".vue", ".svelte")
#: Members every type of a framework has. A change inside ``body`` or
#: ``viewDidLoad`` is a change to the type that owns it: every SwiftUI view has a
#: ``body``, so naming it would let any view "call" the changed code.
_GENERIC_MEMBERS = frozenset({
    "body", "render", "init", "constructor", "viewDidLoad", "viewWillAppear", "viewDidAppear",
    "viewWillDisappear", "viewDidDisappear", "onCreate", "onCreateView", "onViewCreated", "onResume", "onStart",
    "build", "main", "setup", "setUp", "configure", "layoutSubviews", "draw", "update", "handle", "call",
    "invoke", "run", "execute", "get", "set", "toString", "equals", "hashCode", "description", "__init__",
    "componentDidMount", "componentDidUpdate", "ngOnInit", "awakeFromNib", "makeBody", "loadView",
    "Handle", "Execute", "Invoke", "Run", "Main", "ToString", "Equals", "GetHashCode", "Dispose",
    "OnInitialized", "OnInitializedAsync", "OnParametersSet", "ExecuteAsync", "HandleAsync", "InvokeAsync",
})


def distinctive(name: str) -> bool:
    """A name specific enough that a mention of it is a reference to it:
    ``isValidEmail``, ``use_stream``, ``SharedCalculatorLayout`` — not
    ``current`` or ``retry``, which half the files in a repo say."""
    return len(name) >= 4 and (bool(re.search(r"[a-z0-9][A-Z]|_", name)) or name[0].isupper() or len(name) >= 12)


def _bare(path: str) -> bool:
    return not path or path.lower().endswith(_BARE_METHOD_EXT)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def decl_info(line: str, bare_methods: bool = True) -> tuple[str, str] | None:
    """``(name, "type" | "member")`` when a source line declares something.

    A ``let``/``var``/``const`` counts only when it is member-shaped (a
    computed property or closure: ends with ``{``, or an arrow function) or
    sits at member indentation; a local variable inside a function is not
    what a caller calls."""
    m = _TYPE_DECL_RE.match(line)
    if m and m.group(1).lower() not in _NOT_NAMES:
        return m.group(1), "type"
    for rx in (_FUNC_DECL_RE, _ARROW_DECL_RE, _EXPORTS_DECL_RE):
        m = rx.match(line)
        if m and m.group(1).lower() not in _NOT_NAMES:
            return m.group(1), "member"
    m = _VAR_DECL_RE.match(line)
    if m and m.group(1).lower() not in _NOT_NAMES:
        if line.rstrip().endswith("{") or _indent(line) <= 4:
            return m.group(1), "member"
        return None
    if bare_methods:
        for rx in (_METHOD_DECL_RE, _TYPED_METHOD_DECL_RE):
            m = rx.match(line)
            if m and m.group(1).lower() not in _NOT_NAMES:
                return m.group(1), "member"
    return None


def decl_name(line: str, bare_methods: bool = True) -> str | None:
    info = decl_info(line, bare_methods)
    return info[0] if info else None


def _enclosing(lines: list[str], n: int, bare_methods: bool = True) -> list[str]:
    """What a caller of the code at 1-based line ``n`` calls: the innermost
    declaration around it and every function around that, up to the type.

    A caller of the hook ``useStreamPlan`` reaches a change inside its inner
    ``retry``; a caller of ``String`` does not reach a change inside
    ``String.isValidEmail``. So the walk stops at a type, and names the type only
    when no member came first (a change at type level, or inside a member every
    type has, such as a SwiftUI ``body``)."""
    if not 1 <= n <= len(lines):
        return []
    names: list[str] = []

    def take(info) -> bool:
        name, kind = info
        if name in _GENERIC_MEMBERS:
            return False
        if kind == "type":
            if not names:
                names.append(name)
            return True
        names.append(name)
        return False

    text = lines[n - 1]
    own = decl_info(text, bare_methods) if text.strip() else None
    if own and take(own):
        return names
    ind = _indent(text) if text.strip() else 10 ** 6
    for k in range(n - 2, max(-1, n - 1500), -1):
        t = lines[k]
        if not t.strip() or t.strip().startswith(("//", "#", "*", "/*")):
            continue
        ti = _indent(t)
        if ti < ind and t.strip() == "{":
            ind = ti + 1  # Allman: the declaration is the line above, at the brace's indent
            continue
        if ti < ind:
            info = decl_info(t, bare_methods)
            if info and take(info):
                break
            ind = ti
            if ti == 0:
                break
    return names


def _innermost_decl(lines: list[str], n: int, bare_methods: bool = True) -> str | None:
    got = _enclosing(lines, n, bare_methods)
    return got[0] if got else None


def _walk_patch(patch: str) -> list[dict]:
    """Per hunk: ``header`` context, new-side ``lines`` (context + added) and the
    1-based indices into them that changed (added, or the line after a removal),
    plus the ``removed`` and ``added`` texts."""
    hunks: list[dict] = []
    cur = None
    for raw in (patch or "").splitlines():
        m = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@ ?(.*)$", raw)
        if m:
            cur = {"start": int(m.group(1)), "header": m.group(2), "lines": [], "changed": set(),
                   "removed": [], "added": []}
            hunks.append(cur)
            continue
        if cur is None or raw.startswith(("+++", "---", "\\")):
            continue
        if raw.startswith("+"):
            cur["lines"].append(raw[1:])
            cur["changed"].add(len(cur["lines"]))
            cur["added"].append(raw[1:])
        elif raw.startswith("-"):
            cur["removed"].append(raw[1:])
            cur["changed"].add(len(cur["lines"]) + 1)
        else:
            cur["lines"].append(raw[1:] if raw.startswith(" ") else raw)
    return hunks


def changed_symbols(patch: str | None, full_text: str | None = None, path: str = "") -> set[str]:
    """Declarations the diff changed: those it adds or removes, and the innermost
    declaration enclosing every added, removed or edited line."""
    out: set[str] = set()
    bare = _bare(path)
    full = full_text.splitlines() if full_text else None
    for h in _walk_patch(patch or ""):
        for t in h["added"] + h["removed"]:
            info = decl_info(t, bare)
            if info and info[0] not in _GENERIC_MEMBERS and (info[1] == "member" or not t.startswith((" ", "\t"))):
                out.add(info[0])
        for idx in sorted(h["changed"]):
            names: list[str] = []
            if full is not None:
                names = _enclosing(full, h["start"] + idx - 1, bare)
            if not names:
                lines = h["lines"] + [""]
                names = _enclosing(lines, min(idx, len(lines)), bare)
            if not names and h["header"]:
                info = decl_info(h["header"], bare)
                names = [info[0]] if info and info[0] not in _GENERIC_MEMBERS else []
            out.update(names)
    return out


_CALL_RE = re.compile(r"(?:\b([A-Z]\w*)\s*\.\s*)?\b([A-Za-z_]\w*)\s*\(")
_MEMBER_RE = re.compile(r"\b([A-Z]\w*)\s*\.\s*([a-z_]\w*)\b")


def called_names(patch: str | None, path: str = "") -> dict[str, str]:
    """``name -> qualified name`` for everything the diff's added lines call."""
    out: dict[str, str] = {}
    for h in _walk_patch(patch or ""):
        for t in h["added"]:
            if decl_name(t, _bare(path)):
                continue
            for m in list(_CALL_RE.finditer(t)) + list(_MEMBER_RE.finditer(t)):
                qual, name = m.group(1), m.group(2)
                if name.lower() in _NOT_NAMES or len(name) < 3:
                    continue
                if name not in out or (qual and "." not in out[name]):
                    out[name] = f"{qual}.{name}" if qual else name
    return out


_IMPORT_RE = re.compile(r"^\s*(?:import\b|from\s+\S+\s+import\b|#import\b|@import\b|using\s+[\w.]+;|"
                        r"(?:const|let|var)\s+.*=\s*require\()")


#: Qualifiers of platform and library calls. ``React.useEffect`` in a diff is
#: not a sibling of the changed code; ``FieldValidator.validateEmail`` is.
_FRAMEWORK_QUALIFIERS = frozenset({
    "React", "Math", "JSON", "Object", "Array", "String", "Number", "Boolean", "Date", "Promise", "Intl", "URL",
    "Buffer", "Symbol", "Reflect", "Proxy", "Error", "Map", "Set", "RegExp", "Response", "Request", "Headers",
    "Foundation", "UIKit", "SwiftUI", "Combine", "DispatchQueue", "NotificationCenter", "UserDefaults", "Bundle",
    "FileManager", "ProcessInfo", "UIApplication", "UIScreen", "UIDevice", "UIColor", "UIFont", "UIImage",
    "Color", "Font", "Image", "Text", "Animation", "Task", "Log", "Logger", "Timber", "Collections", "Arrays",
    "Objects", "Optional", "System", "Console", "Convert", "Enumerable", "Guid", "Path", "File", "Directory",
    "Regex", "Encoding", "Uri", "StringBuilder", "TimeSpan", "DateTime", "Environment", "Assert", "Expect",
    "Platform", "Dimensions", "StyleSheet", "Alert", "Linking", "Keyboard", "Animated", "Intent", "Uuid", "UUID",
})


def _app_qualified(qualified: str) -> bool:
    qual, _, name = qualified.rpartition(".")
    return bool(qual) and qual not in _FRAMEWORK_QUALIFIERS and qual[:1].isupper() and len(qual) >= 4


def _mentions(text: str, name: str) -> int | None:
    """1-based line of the first non-declaration mention of ``name`` — a use
    rather than its import when there is one — or None."""
    rx = re.compile(rf"(?<![\w$]){re.escape(name)}(?![\w$])")
    first_import = None
    for i, line in enumerate((text or "").splitlines(), 1):
        if rx.search(line) and decl_name(line) != name:
            if not _IMPORT_RE.match(line):
                return i
            first_import = first_import or i
    return first_import


# --- the line --------------------------------------------------------------------

def _is_source(path: str) -> bool:
    return path.lower().endswith(_SOURCE_EXT)


def _split(line: str) -> tuple[str, str]:
    m = _PRIORITY_RE.match(line)
    head = m.group(1) if m else ""
    return head, line[len(head):]


def _area(body: str) -> str:
    body = _ASSUMPTION_RE.sub("", body, count=1)
    return re.split(r"\s+—\s+|\s+-\s+at risk|\s+at risk via\b", body, maxsplit=1)[0].strip()[:120]


def _locator_line(text: str, path: str) -> int | None:
    m = re.search(re.escape(path) + r":(\d+)", text)
    return int(m.group(1)) if m else None


def _named_symbols_after(text: str, path: str) -> list[str]:
    """Code identifiers in the parenthesis right after a citation:
    ``X.swift:12 (isValidEmail)``. Prose in the aside is not a symbol, so only
    camelCase, snake_case or qualified names count."""
    m = re.search(re.escape(path) + r"(?::\d+(?:\s*[-–]\s*\d+)?)?\s*\(([^)]{1,120})\)", text)
    if not m:
        return []
    names = []
    # "(caller VoiceControlView.swift:81-110)" cites a file; it names no symbol.
    aside = re.sub(r"[\w@+./-]+\.(?:" + "|".join(e.lstrip(".") for e in _SOURCE_EXT) + r")\b(?::\d+(?:\s*[-–]\s*\d+)?)?",
                   " ", m.group(1))
    for ident in re.findall(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", aside):
        last = ident.split(".")[-1]
        if ("." in ident or re.search(r"[a-z][A-Z]|_", last)) and last.lower() not in _NOT_NAMES \
                and last not in names:
            names.append(last)
    return names


def _words(area: str) -> list[str]:
    stop = {"the", "a", "an", "and", "or", "of", "on", "in", "for", "to", "with", "via", "still", "when", "flow",
            "screen", "view", "page", "tab", "works", "existing", "regression", "unverified", "assumption"}
    return [w for w in re.findall(r"[a-z0-9]+", area.lower()) if len(w) >= 3 and w not in stop]


def _flat(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def area_is_file(area: str, path: str) -> bool:
    """The area names the file itself: two consecutive area words joined appear
    in its name (``Create Transaction`` → CreateTransactionFormViewModel.swift)."""
    words = _words(area)
    stem = _flat(posixpath.splitext(posixpath.basename(path))[0])
    return any(a + b in stem for a, b in zip(words, words[1:]))


def _area_candidates(area: str, tree: Iterable[str], exclude: Iterable[str]) -> list[str]:
    words = _words(area)
    bigrams = [a + b for a, b in zip(words, words[1:])]
    if not bigrams:
        return []
    exclude = set(exclude)
    scored = []  # changed files stay in: a changed view model can be the feature that calls the wrapper
    for p in tree:
        if p in exclude or not _is_source(p) or re.search(r"(?:^|/)(?:tests?|spec|__tests__|Pods|node_modules)/|"
                                                          r"(?:Tests?|Spec|\.test|\.spec)\.\w+$", p):
            continue
        flat = _flat(p)
        if not any(b in flat for b in bigrams):
            continue
        name = _flat(posixpath.basename(p))
        scored.append((-(sum(w in flat for w in words) + sum(w in name for w in words)), p))
    return [p for _, p in sorted(scored)[:MAX_DISCOVERY_READS]]


# --- the check -------------------------------------------------------------------

def _patches(dev_infos: Iterable[dict | None]) -> dict[str, str]:
    out: dict[str, str] = {}
    for dev in dev_infos:
        for pr in ((dev or {}).get("pull_requests") or []):
            if not isinstance(pr, dict):
                continue
            for f in pr.get("files_changed") or []:
                if isinstance(f, dict) and f.get("filename") and isinstance(f.get("patch"), str):
                    out[f["filename"]] = (out.get(f["filename"], "") + "\n" + f["patch"]).strip()
    return out


def _text_of(index, path: str) -> str | None:
    try:
        got = index.resolve(path)
    except Exception:  # noqa: BLE001
        return None
    return getattr(got, "text", None) if got is not None and not isinstance(got, (str, list)) else None


async def _read(index, github, paths: list[str]) -> None:
    if not paths or github is None:
        return
    from .source_facts import read_cited

    try:
        await read_cited(index, github, paths)
    except Exception as e:  # noqa: BLE001 — unread is "unchecked"
        logger.warning("rule AO: could not read %s: %s", paths[:3], e)


def _move(lines: list, i: int, marker: str, reason: str) -> str:
    _, body = _split(lines[i])
    lines[i] = f"{marker} {reason} — {body}"
    return lines[i]


def _record(report: dict, action: str, reason: str, body: str) -> None:
    report.setdefault("findings", []).append({
        "section": "regression_checklist", "title": _area(body)[:140] or body[:140], "rule": RULE,
        "action": action, "reason": reason})


async def check_regression_call_paths(test_plan: Any, dev_infos: list, report: dict, *, index=None, github=None,
                                      protected_titles: frozenset[str] = frozenset()) -> dict:
    """Rule AO. Returns ``{"kept", "not_at_risk", "untraced", "chained", "unchecked"}`` (line indices)."""
    from .case_disposition import _protected, changed_paths

    out = {"kept": [], "not_at_risk": [], "untraced": [], "chained": [], "unchecked": []}
    lines = getattr(test_plan, "regression_checklist", None)
    changed = changed_paths(dev_infos)
    if not isinstance(lines, list) or not lines or not changed:
        return out
    if index is None or isinstance(index, str):
        report.setdefault("not_run", []).append(
            "rule AO: regression lines' caller chains were not checked (the PR source index was not read)")
        return out
    patches = _patches(dev_infos)
    sym_cache: dict[str, set[str]] = {}

    def syms(path: str) -> set[str]:
        if path not in sym_cache:
            sym_cache[path] = changed_symbols(patches.get(path), _text_of(index, path), path)
        return sym_cache[path]

    all_changed = set().union(*(syms(c) for c in changed if _is_source(c)))
    repo_decls: set[str] = set()

    # Pass 1: parse every line, collect the files to read.
    plans = []
    to_read: set[str] = set()
    for i, line in enumerate(lines):
        if not isinstance(line, str) or _protected({"title": line}, protected_titles) or MOVED_RE.match(line):
            continue
        head, body = _split(line)
        m = _AT_RISK_RE.search(body)
        if not m:
            continue
        cite_zone = _STEPS_RE.split(body[m.end():], 1)[0]
        target = next((c for p in cited_paths(cite_zone) if _is_source(p)
                       for c in changed if path_matches(p, c)), None)
        if target is None:
            continue  # cites no changed file: case_disposition.regression_anchor decides
        cited_target = next(p for p in cited_paths(cite_zone) if path_matches(p, target))
        chain_m = _CHAIN_RE.search(body)
        hops = [p for p in cited_paths(chain_m.group(1))] if chain_m else []
        hops = [p for p in hops if _is_source(p)]
        # A line can cite more than one changed file ("at risk via a.ts (moved to
        # b.ts)"). The chain says which one the feature reaches: when it ends at a
        # changed file the line cites, that is the target. Taking the first one
        # cited instead appended it after the chain's real end, and the last hop
        # was then checked backwards (SK-2721 plan 881: "formsErrors.ts does not
        # call mapFormsError (formsFiles.ts)").
        if hops and not path_matches(hops[-1], target):
            end = next((c for c in changed if path_matches(hops[-1], c)
                        and any(path_matches(p, c) for p in cited_paths(cite_zone))), None)
            if end is not None:
                target = end
                cited_target = next(p for p in cited_paths(cite_zone) if path_matches(p, target))
        if hops and not path_matches(hops[-1], target):
            hops.append(cited_target)
        # "Chain: <changed file>:<line>" alone is the generator saying the changed
        # file is the area's own code. Nothing in the tree can confirm that, so it
        # is believed unless the area's own files show it calls an unchanged sibling.
        single = bool(chain_m) and len(hops) == 1  # a chain naming no file at all traces nothing
        if len(hops) < 2:
            hops = []
        area = _area(body)
        plan = {"i": i, "head": head, "body": body, "target": target, "cited": cited_target, "hops": hops,
                "area": area, "named": _named_symbols_after(body, cited_target), "candidates": [],
                "chain_text": chain_m.group(1) if chain_m else "", "single": single}
        if not hops and not area_is_file(area, target):  # includes a one-file chain (``single``)
            # The area's files are looked for in the repo the changed file is in.
            trees = {r: t for r, t in (getattr(index, "trees", {}) or {}).items() if t}
            own = [t for t in trees.values() if target in t]
            tree = own[0] if own else [p for t in trees.values() for p in t]
            plan["candidates"] = _area_candidates(area, tree, [target])
            to_read.update(plan["candidates"])
        to_read.update(h for h in hops[:-1] if _text_of(index, h) is None)
        plans.append(plan)
    await _read(index, github, sorted(to_read))
    for (_, path), src in list((getattr(index, "files", {}) or {}).items()):
        if _is_source(path):
            repo_decls.update(d for d in (decl_name(x, _bare(path)) for x in (src.text or "").splitlines()) if d)

    for p in plans:
        i, body, target = p["i"], p["body"], p["target"]
        tsyms = syms(target)
        tline = _locator_line(body, p["cited"])
        at = f"{p['cited']}{':' + str(tline) if tline else ''}"
        if not tsyms:
            out["unchecked"].append(i)
            report.setdefault("unchecked", []).append(
                f"rule AO: {p['area'] or 'a regression line'} cites {p['cited']}, whose changed symbols could "
                f"not be read from the diff")
            continue
        sym_label = ", ".join(sorted(tsyms)[:3])
        # What the changed code calls and the PR did not change — the helper a
        # wrapper now delegates to. Only a name the line itself mentions, or one
        # a file the index read declares, is evidence: "React.useEffect" in the
        # diff is a framework call, not a sibling the area could be using instead.
        siblings = {n: q for n, q in called_names(patches.get(target), target).items()
                    if n not in all_changed and (_mentions(body, n) is not None or n in repo_decls
                                                 or _app_qualified(q))}
        who = p["area"] if len(p["area"]) <= 60 else p["area"][:57].rstrip() + "…"

        # 1. A symbol named for the cited file that the diff did not change: one
        # the changed code calls (the helper a wrapper delegates to), or a
        # declaration of the file outside every changed one. A name on a changed
        # line ("minHeaderContentHeight=120" when the PR set it) is the change.
        ttext = _text_of(index, target) or ""
        touched = "\n".join(t for h in _walk_patch(patches.get(target) or "") for t in h["added"] + h["removed"])
        declared = {d for d in (decl_name(x, _bare(target)) for x in ttext.splitlines()) if d}
        unchanged_named = [n for n in p["named"] if n not in all_changed and _mentions(touched, n) is None
                           and (n in siblings or n in declared)]
        if p["named"] and not any(n in all_changed for n in p["named"]) and (
                unchanged_named or any(n in siblings for n in p["named"])):
            n0 = next((n for n in p["named"] if n in siblings), None) or unchanged_named[0]
            reason = (f"names {n0}, which this PR did not change (it changes {sym_label} in "
                      f"{posixpath.basename(target)})")
            _move(lines, i, NOT_AT_RISK_MARKER, reason)
            out["not_at_risk"].append(i)
            _record(report, "moved", reason, body)
            continue

        # 2. The chain the line gives, hop by hop.
        if p["hops"]:
            verdict = _check_chain(index, p["hops"], p["chain_text"], target, tsyms, siblings)
            if verdict[0] == "ok":
                out["kept"].append(i)
            elif verdict[0] == "unread":
                out["unchecked"].append(i)
                report.setdefault("unchecked", []).append(
                    f"rule AO: {p['area']}: chain hop {verdict[1]} could not be read")
            else:
                marker = NOT_AT_RISK_MARKER if verdict[0] == "sibling" else UNTRACED_MARKER
                _move(lines, i, marker, verdict[1])
                out["not_at_risk" if verdict[0] == "sibling" else "untraced"].append(i)
                _record(report, "moved", verdict[1], body)
            continue

        # 3. No chain: the changed file is the feature's own file.
        if area_is_file(p["area"], target):
            out["kept"].append(i)
            continue

        # 4. No chain: look for the area's files and read them.
        texts = {c: _text_of(index, c) for c in p["candidates"]}
        # Only a name specific enough to be a reference counts: "retry" and
        # "current" are in half the files of a repo.
        match_syms = sorted(s for s in tsyms if distinctive(s))
        caller = next(((c, _mentions(t, s), s) for c, t in texts.items() if t for s in match_syms
                       if _mentions(t, s) is not None), None)
        if caller and p["single"]:
            out["kept"].append(i)
            continue
        if caller:
            c, n, s = caller
            chain = f" Chain (found by re-check, rule AO): {c}:{n} ({s}) → {at}."
            lines[i] = lines[i].rstrip() + chain
            out["chained"].append(i)
            _record(report, "fixed", f"no chain given; {c}:{n} calls {s}", body)
            continue
        ranked = sorted((n for n in siblings if distinctive(n) or "." in siblings[n]),
                        key=lambda n: ("." not in siblings[n], n))
        sib = next(((c, n, siblings[n]) for c, t in texts.items() if t for n in ranked
                    if _mentions(t, n) is not None), None)
        if sib:
            c, n, q = sib
            reason = (f"{who or 'this area'} uses {q} ({c}:{_mentions(texts[c], n)}), not changed by this "
                      f"PR; the PR changes {sym_label} in {posixpath.basename(target)}, which it does not call")
            _move(lines, i, NOT_AT_RISK_MARKER, reason)
            out["not_at_risk"].append(i)
            _record(report, "moved", reason, body)
            continue
        unread = [c for c, t in texts.items() if t is None]
        if unread:
            # Reported, but the line still moves: the generator gave no chain (rule AO.3).
            report.setdefault("unchecked", []).append(
                f"rule AO: {p['area']}: {', '.join(unread[:2])} could not be read to look for a caller")
        if p["single"]:
            out["kept"].append(i)  # the generator says the changed file is the area's own code
            continue
        reason = (f"no caller chain given; missing hop: entry point of {who or 'the feature'} → {at} "
                  f"({sym_label})")
        _move(lines, i, UNTRACED_MARKER, reason)
        out["untraced"].append(i)
        _record(report, "moved", reason, body)
    if any(out[k] for k in ("not_at_risk", "untraced", "chained")):
        logger.info("rule AO: not at risk %s, untraced %s, chain added %s",
                    out["not_at_risk"], out["untraced"], out["chained"])
    return out


def _check_chain(index, hops: list[str], chain_text: str, target: str, tsyms: set[str],
                 siblings: dict[str, str]) -> tuple[str, str]:
    """``("ok", "")``, ``("unread", hop)``, ``("sibling", reason)`` or ``("broken", reason)``."""
    for a, b in zip(hops, hops[1:]):
        text = _text_of(index, a)
        if text is None:
            return "unread", a
        last = path_matches(b, target)
        if last:
            names = tsyms
        else:
            btext = _text_of(index, b)
            if btext is None:
                return "unread", b
            n = _locator_line(chain_text, b)
            enclosing = _innermost_decl(btext.splitlines(), n, _bare(b)) if n else None
            names = {enclosing} if enclosing else {d for d in (decl_name(x, _bare(b)) for x in btext.splitlines())
                                                   if d and d not in _GENERIC_MEMBERS}
        if any(_mentions(text, s) is not None for s in names):
            continue
        label = ", ".join(sorted(names)[:3]) or posixpath.basename(b)
        if last:
            used = next((q for n, q in sorted(siblings.items(), key=lambda kv: ("." not in kv[1], kv[0]))
                         if _mentions(text, n) is not None), None)
            if used:
                return "sibling", (f"{a} uses {used}, not changed by this PR; it does not call {label} "
                                   f"({posixpath.basename(target)}), which the PR changed")
        return "broken", f"missing hop: {a} does not call {label} ({b})"
    return "ok", ""
