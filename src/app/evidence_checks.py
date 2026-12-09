"""What a plan has to be built from, and the checks that hold it to that.

SK-2826's first plan (plan 608) read well and was wrong in six ways, none of
them specific to that ticket:

1. Testing notes on the ticket — deploy check, receiver setup, trigger steps,
   four concrete cases, a Loki query, rollback — never reached a case. Comments
   were cut to five by keyword and carried no id, so nothing could cite one.
2. It sent the tester to "a non-prod deployment" while integ ran the commit
   before the fix.
3. Six cases went to `covered_by_unit_test` on the strength of PR descriptions
   ("per PR #5 description"). The model never saw a line of the test file: test
   patches are stripped from the prompt and repo-wide test discovery found
   nothing. Two of those cases were not covered — the XML test puts
   `<success>` at character 5, not past 256, and the multibyte test asserts
   `responseBytes` but never the excerpt's length.
4. "Covered" assumed CI runs the suite. Nothing does: no workflow files, and
   the image build's `npm test` is `echo … && exit 0`.
5. "A regression test that proves the exploit path" and "an explicit byte
   limit" were never delivered, and the plan never said the work falls short.
6. "The committed node-fetch 2.x resolution" — the Dockerfile copies only
   package.json and runs `npm i`, so the lockfile is not what ships.

Rules A–F in the generator prompt answer each of these. This module is the part
that does not depend on the model following them: it reads the evidence (tests
at the merge commit, CI config, Dockerfiles, lockfiles, every comment with its
id), states the build and CI facts itself, and after generation demotes any
`covered_by_unit_test` claim it cannot prove, puts a deploy check in front of
every case that needs a deployed environment, and turns the requirement check
into an Acceptance gaps section.

Every answer here keeps "could not check" distinct from "no" — a failed read is
never reported as a finding about the repo.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import posixpath
import re
from typing import Iterable

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# A. Comments
# ---------------------------------------------------------------------------

#: Phrases that, near the top of a comment, mark it as a note on how to test
#: or verify the work. Such a note is a primary source: its environment, setup,
#: trigger, verification and rollback steps belong in the matching cases.
_PRIMARY_NOTE_MARKERS: tuple[tuple[str, str], ...] = (
    ("testing notes", "testing notes"),
    ("test notes", "testing notes"),
    ("qa notes", "QA notes"),
    ("qa note", "QA notes"),
    ("how to verify", "how to verify"),
    ("how to test", "how to verify"),
    ("steps to verify", "how to verify"),
    ("verification steps", "how to verify"),
    ("kickoff research", "kickoff research"),
    ("manual test plan", "test plan"),
    ("test plan", "test plan"),
    ("test cases", "test plan"),
    ("steps to reproduce", "reproduction steps"),
    ("repro steps", "reproduction steps"),
)

#: How far into a comment a marker counts. A heading sits at the top; the same
#: words in the middle of a discussion do not make it a testing note.
_PRIMARY_NOTE_WINDOW = 200


def primary_note_kind(body: str | None) -> str | None:
    """The kind of testing note a comment is, or None for ordinary discussion."""
    head = " ".join((body or "")[:_PRIMARY_NOTE_WINDOW].lower().split())
    for marker, kind in _PRIMARY_NOTE_MARKERS:
        if marker in head:
            return kind
    return None


def primary_notes(comments: list[dict] | None) -> list[dict]:
    """The comments that are testing notes, each as ``{id, author, kind}``.

    A comment without an id cannot be cited, so it is not listed — the prompt
    still shows its text. The bot's own plan comments are never notes.
    """
    from .jira_client import carries_bot_plan_marker

    out = []
    for c in comments or []:
        if carries_bot_plan_marker(c.get("body") or ""):
            continue
        kind = primary_note_kind(c.get("body"))
        if kind and c.get("id"):
            out.append({"id": str(c["id"]), "author": c.get("author") or "Unknown", "kind": kind})
    return out


def note_texts(comments: list[dict] | None) -> dict[str, str]:
    """Testing notes by comment id, for checks that accept a note as a source."""
    ids = {n["id"] for n in primary_notes(comments)}
    return {str(c["id"]): c.get("body") or "" for c in comments or [] if str(c.get("id")) in ids}


# ---------------------------------------------------------------------------
# E. Requirements
# ---------------------------------------------------------------------------

#: Description headings whose content is something the work must do.
_REQUIREMENT_HEADINGS = (
    "what to change", "done when", "definition of done", "acceptance criteria",
    "requirements", "success criteria", "expected behavior", "expected behaviour",
    "expected result", "fix requirements",
)

_BULLET_RE = re.compile(r"^\s*(?:[•\-\*·▪◦]|\d+[.)])\s*")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z])")


def _paragraphs(text: str) -> list[str]:
    """Blank-line-separated paragraphs, each folded onto one line.

    Jira's ADF-to-text puts inline code and bullets on lines of their own, so
    a single sentence can span several lines; folding is what makes a quote
    from it readable.
    """
    out, cur = [], []
    for line in (text or "").splitlines():
        if line.strip():
            cur.append(line.strip())
        elif cur:
            out.append(" ".join(cur))
            cur = []
    if cur:
        out.append(" ".join(cur))
    return [" ".join(p.split()) for p in out]


def _is_heading(par: str) -> bool:
    if _BULLET_RE.match(par) or len(par) > 60:
        return False
    return not par.rstrip().endswith((".", ",", ";", "!", "?"))


def _heading_name(par: str) -> str | None:
    low = par.lower().strip().rstrip(":").strip()
    for h in _REQUIREMENT_HEADINGS:
        if low == h or low.startswith(h + " ") or low.startswith(h + ":"):
            return h
    return None


def extract_requirements(description: str | None, acs: Iterable[str] = ()) -> list[dict]:
    """Every requirement the ticket states, as ``{id, source, text}``.

    Bullets under a requirement heading are one requirement each; prose is
    split into sentences. Acceptance criteria the AC extractor found are
    appended when the headings did not already carry them. Ids (R1, R2, …)
    are stable for one description, which is all the prompt needs.
    """
    reqs: list[dict] = []
    section: str | None = None
    for par in _paragraphs(description or ""):
        if _is_heading(par):
            section = _heading_name(par)
            continue
        if not section:
            continue
        if _BULLET_RE.match(par):
            items = [_BULLET_RE.sub("", par, count=1).strip()]
        else:
            items = [s.strip() for s in _SENTENCE_SPLIT_RE.split(par)]
        for item in items:
            if len(item) >= 8:
                reqs.append({"source": section.capitalize(), "text": item})
    seen = {r["text"].lower() for r in reqs}
    for ac in acs or ():
        text = " ".join(str(ac).split())
        if text and text.lower() not in seen:
            reqs.append({"source": "Acceptance criteria", "text": text})
            seen.add(text.lower())
    for i, r in enumerate(reqs, 1):
        r["id"] = f"R{i}"
    return reqs


_GAP_STATUSES = ("unmet", "partial", "not_verifiable")


def build_acceptance_gaps(requirements: list[dict], checks: list[dict] | None) -> list[dict]:
    """The Acceptance gaps section: every requirement not shown to be met.

    ``checks`` is the model's ``requirement_check``. A requirement the model
    did not assess is a gap too — silence is not evidence that it was met.
    """
    by_id = {}
    for c in checks or []:
        if isinstance(c, dict) and c.get("id"):
            by_id[str(c["id"]).strip()] = c
    gaps = []
    for r in requirements:
        c = by_id.get(r["id"])
        status = (c or {}).get("status")
        if c is None:
            status = "not_assessed"
        elif status not in _GAP_STATUSES:
            continue
        gaps.append({
            "id": r["id"],
            "source": r["source"],
            "requirement": r["text"],
            "status": status,
            "missing": ((c or {}).get("missing") or "").strip()
            or ("the generator did not assess this requirement" if c is None else ""),
            "evidence": ((c or {}).get("evidence") or "").strip() or "no code location given",
        })
    return gaps


# ---------------------------------------------------------------------------
# C/D/F. Repo evidence — selecting files
# ---------------------------------------------------------------------------

_TEST_DIR_SEGMENTS = frozenset({"test", "tests", "__tests__", "spec", "specs", "__specs__"})
_TEST_NAME_RE = re.compile(
    r"(\.(test|spec|unit|e2e|int|integration)\.[cm]?[jt]sx?$)"
    r"|(_test\.(go|py|rb)$)|(^test_.*\.py$)|(_spec\.rb$)"
    r"|((Test|Tests|Spec)\.(cs|java|kt|swift|php)$)"
)
_SOURCE_EXTS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".py", ".go", ".rb",
                ".cs", ".java", ".kt", ".swift", ".php", ".vue", ".svelte")


def is_test_path(path: str) -> bool:
    parts = (path or "").split("/")
    if not parts[-1].endswith(_SOURCE_EXTS):
        return False
    if any(p.lower() in _TEST_DIR_SEGMENTS for p in parts[:-1]):
        return True
    return bool(_TEST_NAME_RE.search(parts[-1]))


# Every CI provider whose config lives in the repo. SK-2719's plan said
# mobile-api "has no CI configuration" while deployment/codefresh/pipeline.yaml
# ran `npm test` at the merge commit (and an Argo pipeline kept in the
# deployments repo ran it on master, see build_targets.discover_deployments):
# the list knew GitHub Actions, Jenkins and a few hosted CIs and nothing else.
_CI_PATH_RE = re.compile(
    r"^(\.github/workflows/[^/]+\.ya?ml|\.gitlab-ci\.yml|(?:.*/)?Jenkinsfile[^/]*|\.circleci/config\.ya?ml"
    r"|azure-pipelines\.ya?ml|bitbucket-pipelines\.yml|buildspec[^/]*\.ya?ml|\.buildkite/[^/]+\.ya?ml"
    r"|\.drone\.ya?ml|cloudbuild\.ya?ml|\.travis\.yml"
    r"|(?:.*/)?codefresh[^/]*\.ya?ml|(?:.*/)?codefresh/[^/]+\.ya?ml"
    r"|(?:.*/)?\.?argo[\w-]*/(?:[^/]+/)*[^/]+\.ya?ml|\.tekton/[^/]+\.ya?ml"
    r"|bitrise\.ya?ml|codemagic\.ya?ml|appveyor\.ya?ml|\.semaphore/[^/]+\.ya?ml|\.woodpecker(?:/[^/]+)?\.ya?ml"
    r"|ci_scripts/[^/]+\.sh|(?:.*/)?fastlane/Fastfile)$"
)
# Fastlane defines lanes; it says nothing about what runs on a commit. A
# Fastfile that runs tests is evidence they CAN run in CI, and one that does
# not is no evidence that nothing else does.
_LANE_PATH_RE = re.compile(r"(?:^|/)fastlane/Fastfile$")


def is_ci_path(path: str) -> bool:
    return bool(_CI_PATH_RE.match(path or ""))


def _ci_provider(path: str, text: str = "") -> str:
    p = (path or "").lower()
    for needle, name in ((".github/workflows", "GitHub Actions"), ("bitbucket-pipelines", "Bitbucket Pipelines"),
                         ("jenkinsfile", "Jenkins"), ("codefresh", "Codefresh"), ("fastfile", "Fastlane"),
                         ("argo", "Argo Workflows"), (".gitlab-ci", "GitLab CI"), (".circleci", "CircleCI"),
                         ("azure-pipelines", "Azure Pipelines"), ("bitrise", "Bitrise"),
                         ("codemagic", "Codemagic"), ("ci_scripts", "Xcode Cloud"), (".tekton", "Tekton")):
        if needle in p:
            return name
    if re.search(r"argo-?pipeline|argoproj|\bWorkflowTemplate\b|workflow\.parameters", text or ""):
        return "Argo Workflows"
    return "CI"


def is_dockerfile(path: str) -> bool:
    base = posixpath.basename(path or "")
    return base == "Dockerfile" or base.startswith("Dockerfile.") or base.endswith(".dockerfile")


_LOCKFILES = {
    "package.json": ("package-lock.json", "npm-shrinkwrap.json", "yarn.lock", "pnpm-lock.yaml"),
    "pyproject.toml": ("poetry.lock", "uv.lock", "pdm.lock"),
    "Pipfile": ("Pipfile.lock",),
    "Gemfile": ("Gemfile.lock",),
    "go.mod": ("go.sum",),
}


def _stem(path: str) -> str:
    """`request-processor` for `utils/request-processor.js` and its tests."""
    base = posixpath.basename(path).lower().split(".")[0].removeprefix("test_")
    for suf in ("_test", "_spec", "tests", "test", "spec"):
        if base.endswith(suf) and len(base) > len(suf):
            base = base[: -len(suf)]
            break
    return base.strip("._-")


def select_test_files(tree: list[str], changed: list[str], limit: int = 6) -> list[str]:
    """Tests the PRs touched, then tests named after the source they changed."""
    picked = [p for p in changed if is_test_path(p) and p in set(tree)]
    stems = {_stem(p) for p in changed if not is_test_path(p) and p.endswith(_SOURCE_EXTS)}
    stems.discard("")
    for p in tree:
        if len(picked) >= limit:
            break
        if p not in picked and is_test_path(p) and _stem(p) in stems:
            picked.append(p)
    return picked[:limit]


# ---------------------------------------------------------------------------
# D/F. Dockerfiles, CI and manifests — reading what the build does
# ---------------------------------------------------------------------------

def _logical_lines(text: str) -> list[str]:
    out, cur = [], ""
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not cur and (not line or line.startswith("#")):
            continue
        if line.endswith("\\"):
            cur += line[:-1] + " "
            continue
        out.append((cur + line).strip())
        cur = ""
    if cur.strip():
        out.append(cur.strip())
    return out


def parse_dockerfile(text: str) -> dict:
    """COPY sources (from the build context) and RUN commands, in order."""
    copies, runs = [], []
    for line in _logical_lines(text):
        word, _, rest = line.partition(" ")
        word = word.upper()
        if word in ("COPY", "ADD"):
            args = rest.strip()
            if "--from=" in args:
                continue  # a multi-stage copy reads a stage, not the repo
            if args.startswith("["):
                try:
                    parts = [str(a) for a in json.loads(args)]
                except ValueError:
                    parts = args.strip("[]").replace('"', "").split(",")
            else:
                parts = [a for a in args.split() if not a.startswith("--")]
            if len(parts) >= 2:
                copies.extend(p.strip() for p in parts[:-1])
        elif word == "RUN":
            runs.append(rest.strip())
    return {"copies": copies, "runs": runs}


def _rel(src: str) -> str:
    """A COPY source without its leading ``./`` (``.github`` stays intact)."""
    src = src.strip()
    while src.startswith("./"):
        src = src[2:]
    return src.rstrip("/")


def _context_dir(dockerfile: str, copies: list[str], tree: set[str]) -> str:
    """The build context: the repo root when COPY sources resolve from there."""
    for src in copies:
        s = _rel(src)
        if s and (s in tree or any(t.startswith(s + "/") for t in tree)):
            return ""
    return posixpath.dirname(dockerfile)


def _lockfile_context(dockerfile: str, parsed: dict, tree: set[str]) -> tuple[str, bool]:
    """The build context for the lockfile check, and whether it is known.

    A `turbo prune` build reads the whole monorepo, so its context is the repo
    root. Otherwise a COPY source that exists in the repo pins it. With only
    `COPY . .` and the Dockerfile in a subdirectory, the context depends on
    how the image is built, which the repo does not say.
    """
    if any(re.search(r"\bturbo\s+prune\b", r) for r in parsed["runs"]):
        return "", True
    named = [_rel(s) for s in parsed["copies"] if _rel(s) not in ("", ".", "*")]
    for s in named:
        if s in tree or any(t.startswith(s + "/") for t in tree):
            return "", True
    here = posixpath.dirname(dockerfile)
    if not here:
        return "", True
    for s in named:
        full = posixpath.join(here, s)
        if full in tree or any(t.startswith(full + "/") for t in tree):
            return here, True
    return here, False


def _copied(path: str, copies: list[str], ctx: str) -> bool:
    """Whether a COPY/ADD with these sources puts ``path`` into the image."""
    for src in copies:
        s = _rel(src)
        full = posixpath.normpath(posixpath.join(ctx, s)) if s not in ("", ".", "*") else ctx
        full = "" if full == "." else full
        if full == "" or path == full or path.startswith(full + "/"):
            return True
    return False


# `test` as a task name: `test`, `test:unit`, but not `test-utils` or `tests/`.
_TEST_TASK = r"\btest(?![\w-])"
# A package manager or monorepo runner reaches the test task through whatever
# sits between them: `pnpm exec turbo run test --filter=…`, `pnpm --filter web
# test`, `yarn workspace web test`, `nx run-many -t test`. SK-2947's plan said
# "no CI configuration runs a test command" because only `pnpm test` and
# `pnpm run test` were recognised, while ci.yml ran `pnpm exec turbo run test`.
_TEST_CMD_RE = re.compile(
    r"\b(?:(?:npm|npx|yarn|pnpm|bun|turbo|nx|lerna|rush)\b[^\n#]*" + _TEST_TASK
    + r"|jest\b|vitest\b|mocha\b|pytest\b|go\s+test\b"
    r"|dotnet\s+test\b|(?:gradlew?|mvn)\b[^\n]*\btest\b|xcodebuild\b[^\n]*\btest\b|make\s+test\b"
    r"|tox\b|cargo\s+test\b|rspec\b|phpunit\b|swift\s+test\b"
    # Fastlane actions: scan / run_tests run XCTest, gradle(task: "test") runs JUnit.
    r"|\b(?:run_tests|scan)\s*\(|\bgradle\s*\(\s*task:\s*[\"'][\w:]*test)"
)
_PKG_TEST_RE = re.compile(r"\b(?:npm|yarn|pnpm)\s+(?:run\s+)?test\b")
_INSTALL_RE = re.compile(r"\b(?:npm\s+(?:i|install|ci)|yarn(?:\s+install)?|pnpm\s+(?:i|install))\b")
_NOOP_SCRIPT_RE = re.compile(r"no test specified|^\s*(?:true|:|exit 0)?\s*$|&&\s*exit 0\s*$", re.I)


def is_noop_test_script(script: str | None) -> bool:
    """`echo "Error: no test specified" && exit 0` and friends run nothing."""
    s = (script or "").strip()
    if not s:
        return True
    if re.search(r"\b(jest|vitest|mocha|ava|tap|karma|playwright|cypress|node\s+--test)\b", s):
        return False
    return bool(_NOOP_SCRIPT_RE.search(s))


def _package_test_script(pkg_text: str | None) -> str | None:
    try:
        return ((json.loads(pkg_text or "") or {}).get("scripts") or {}).get("test")
    except (ValueError, AttributeError):
        return None


# ---------------------------------------------------------------------------
# F. Does the image install from the lockfile? Read every stage.
# ---------------------------------------------------------------------------
#
# SK-3060 (plan 721) said "the shipped build does not use the committed
# lockfile" about a turbo-prune build that does: the builder stage runs
# `turbo prune … --docker`, the installer stage copies the pruned
# out/pnpm-lock.yaml with `COPY --from=builder` and runs
# `pnpm install --frozen-lockfile`. The old check skipped every `COPY --from`,
# fell back to the Dockerfile's own directory as the build context for
# `COPY . .`, and counted `npm install -g pnpm@…` (a CLI, not the app's
# dependencies) as the install. Each answer below cites the lines it rests on,
# and anything it cannot pin to lines is "could not confirm", never "no".

#: Lockfiles each JavaScript package manager reads.
_TOOL_LOCKS = {
    "npm": ("package-lock.json", "npm-shrinkwrap.json"),
    "pnpm": ("pnpm-lock.yaml",),
    "yarn": ("yarn.lock",),
    "bun": ("bun.lockb", "bun.lock"),
}
_JS_LOCK_NAMES = frozenset(n for v in _TOOL_LOCKS.values() for n in v)
#: Flags that take a separate value, so the value is not read as a package name.
_VALUE_FLAGS = frozenset({
    "--omit", "--include", "--only", "--prefix", "-w", "--workspace", "--registry", "--cache",
    "--loglevel", "--filter", "-F", "--network-timeout", "--store-dir", "--mode", "--cwd", "-C",
    "--dir", "--modules-folder", "--reporter", "--config",
})
_SCRIPT_RE = re.compile(r"(?:^|\s)(?:(?:ba|z)?sh\s+|\.\s+)?(\.{0,2}/?[\w./-]*\.sh)\b")


def dockerfile_instructions(text: str) -> list[dict]:
    """Every instruction, with the physical line it starts on and its stage.

    ``{"line", "kind", "stage", "text"}`` plus, for FROM, ``base`` and
    ``name``; for COPY/ADD, ``srcs``, ``dest`` and ``from`` (the stage or image
    a ``--from=`` copy reads, else None); for RUN, ``cmd``.
    """
    out: list[dict] = []
    stage = -1

    def add(full: str, line: int):
        nonlocal stage
        word, _, rest = full.partition(" ")
        word, rest = word.upper(), rest.strip()
        item = {"line": line, "kind": word, "stage": stage, "text": f"{word} {rest}".strip()}
        if word == "FROM":
            stage += 1
            toks = [t for t in rest.split() if not t.startswith("--")]
            item["stage"] = stage
            item["base"] = toks[0] if toks else ""
            item["name"] = toks[2] if len(toks) >= 3 and toks[1].upper() == "AS" else None
        elif word in ("COPY", "ADD"):
            frm = None
            m = re.search(r"--from=(\S+)", rest)
            if m:
                frm = m.group(1)
            args = re.sub(r"(?:^|\s)--\S+", " ", rest).strip()
            if args.startswith("["):
                try:
                    parts = [str(a) for a in json.loads(args)]
                except ValueError:
                    parts = args.strip("[]").replace('"', "").split(",")
            else:
                parts = args.split()
            parts = [p.strip() for p in parts if p.strip()]
            item.update(srcs=parts[:-1], dest=parts[-1] if len(parts) >= 2 else "", **{"from": frm})
        elif word == "RUN":
            item["cmd"] = re.sub(r"^(?:--\S+\s+)+", "", rest)
        else:
            return
        out.append(item)

    cur, start = "", 0
    for i, raw in enumerate((text or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue  # blank lines and comments, inside a continuation too
        if not cur:
            start = i
        if line.endswith("\\"):
            cur += line[:-1] + " "
            continue
        add((cur + line).strip(), start)
        cur = ""
    if cur.strip():
        add(cur.strip(), start)
    return out


def _shell_segments(cmd: str) -> list[str]:
    return [s.strip() for s in re.split(r"&&|\|\||;|\|", cmd or "") if s.strip()]


def classify_install(segment: str) -> dict | None:
    """What one shell command installs.

    ``{"tool", "global": True}`` for a CLI install (`npm install -g pnpm@10`,
    `yarn global add turbo`), which says nothing about the app's dependencies;
    ``{"tool", "global": False, "frozen": bool}`` for an install of the
    manifest's dependencies; None for anything else, including adding named
    packages.
    """
    m = re.match(r"(?:[A-Za-z_][\w]*=\S*\s+)*(?:corepack\s+)?(npm|pnpm|yarn|bun)\b(.*)$", segment.strip())
    if not m:
        return None
    tool, args = m.group(1), m.group(2).split()
    flags = {a.split("=")[0] for a in args if a.startswith("-")}
    words, skip = [], False
    for a in args:
        if skip:
            skip = False
            continue
        if a.startswith("-"):
            skip = a in _VALUE_FLAGS
            continue
        words.append(a)
    if "-g" in flags or "--global" in flags or (words and words[0] == "global"):
        return {"tool": tool, "global": True}
    verb, named = (words[0] if words else ""), words[1:]
    if tool == "npm":
        if verb in ("ci", "clean-install"):
            return {"tool": tool, "global": False, "frozen": True}
        if verb in ("i", "install") and not named:
            return {"tool": tool, "global": False, "frozen": False}
        return None
    if tool == "pnpm":
        if verb == "fetch":
            return {"tool": tool, "global": False, "frozen": True}
        if verb in ("i", "install") and not named:
            return {"tool": tool, "global": False, "frozen": "--frozen-lockfile" in flags}
        return None
    if tool == "yarn":
        if verb in ("", "install") and not named:
            return {"tool": tool, "global": False,
                    "frozen": bool({"--immutable", "--frozen-lockfile"} & flags)}
        return None
    if verb in ("i", "install") and not named:  # bun
        return {"tool": tool, "global": False, "frozen": "--frozen-lockfile" in flags}
    return None


def _run_scripts(cmd: str, tree: Iterable[str]) -> dict[str, str | None]:
    """Repo scripts one RUN command calls: {as written: repo path, or None if not found}."""
    tree = list(tree)
    out: dict[str, str | None] = {}
    for m in _SCRIPT_RE.finditer(cmd or ""):
        written = m.group(1)
        rel = written.lstrip("./")
        hits = [p for p in tree if p == rel or p.endswith("/" + rel)]
        if not hits and "/" in rel:  # /app/scripts/build.sh → scripts/build.sh
            tail = rel.split("/", 1)[1]
            hits = [p for p in tree if p == tail or p.endswith("/" + tail)]
        out[written] = hits[0] if len(hits) == 1 else None
    return out


def dockerfile_scripts(text: str, tree: Iterable[str]) -> list[str]:
    """Repo paths of the scripts a Dockerfile's RUN lines call, to read with it."""
    tree = list(tree)
    return sorted({p for i in dockerfile_instructions(text) if i["kind"] == "RUN"
                   for p in _run_scripts(i["cmd"], tree).values() if p})


def _stage_index(ref: str | None, stages: list[dict]) -> int | None:
    if ref is None:
        return None
    for s in stages:
        if s.get("name") and s["name"].lower() == ref.lower():
            return s["stage"]
    if ref.isdigit() and int(ref) < len(stages):
        return int(ref)
    return None


def lockfile_use(df: str, text: str, tree: set[str], files: dict[str, str],
                 ctx: str, ctx_known: bool) -> dict | None:
    """Whether the image ``df`` builds installs its dependencies from a lockfile.

    Reads every stage the final image draws on (its FROM chain and every
    stage a ``COPY --from`` reads) and any repo script a RUN line calls.
    Returns None when the image installs no dependencies, else
    ``{"status": "uses" | "not_used" | "unverified" | "present", "install",
    "lock_copy", "globals", "why", "cites"}``; ``cites`` are
    ``{"path", "line", "text"}`` for the lines the answer rests on.
    """
    ins = dockerfile_instructions(text)
    stages = [i for i in ins if i["kind"] == "FROM"]
    if not stages:
        return None
    by_stage: dict[int, list[dict]] = {}
    for i in ins:
        by_stage.setdefault(i["stage"], []).append(i)

    def base_of(s: int) -> int | None:
        b = _stage_index(stages[s]["base"], stages)
        return b if b is not None and b < s else None

    # Stages the final image is built from.
    final = stages[-1]["stage"]
    keep, todo = set(), [final]
    while todo:
        s = todo.pop()
        if s in keep:
            continue
        keep.add(s)
        b = base_of(s)
        if b is not None:
            todo.append(b)
        for i in by_stage.get(s, []):
            f = _stage_index(i.get("from"), stages) if i["kind"] in ("COPY", "ADD") else None
            if f is not None and f != s:
                todo.append(f)

    # Every install in those stages, including inside a script a RUN calls.
    installs, globals_, unread_scripts = [], [], []
    for i in ins:
        if i["kind"] != "RUN" or i["stage"] not in keep:
            continue
        cmds = [(seg, {"path": df, "line": i["line"], "text": i["text"]}) for seg in _shell_segments(i["cmd"])]
        for written, path in _run_scripts(i["cmd"], tree).items():
            if path and path in files:
                for n, line in enumerate(files[path].splitlines(), 1):
                    if line.strip() and not line.strip().startswith("#"):
                        cmds += [(seg, {"path": path, "line": n, "text": line.strip()})
                                 for seg in _shell_segments(line)]
            else:
                unread_scripts.append(path or written)
        for seg, cite in cmds:
            c = classify_install(seg)
            if not c:
                continue
            entry = {**c, "cmd": seg, "cite": cite, "at": i}
            (globals_ if c["global"] else installs).append(entry)

    if not installs:
        if unread_scripts:
            return {"status": "unverified", "install": None, "lock_copy": None, "globals": globals_,
                    "why": (f"{df} runs {', '.join(sorted(set(unread_scripts)))}, which could not be "
                            "read, and no install line was found in the Dockerfile itself"),
                    "cites": []}
        return None

    def chain(s: int) -> list[int]:
        out = [s]
        while (b := base_of(out[-1])) is not None:
            out.append(b)
        return out[::-1]

    def find_lock(inst: dict) -> tuple[dict | None, list[str]]:
        """The COPY that puts a lockfile in front of ``inst``, and doubts."""
        names = _JS_LOCK_NAMES  # any committed JS lockfile; the tool decides how strictly it is read
        tree_locks = [p for p in tree if posixpath.basename(p) in names]
        at = inst["at"]
        doubts: list[str] = []
        found = None
        for s in chain(at["stage"]):
            for c in by_stage.get(s, []):
                if c["kind"] not in ("COPY", "ADD"):
                    continue
                if s == at["stage"] and c["line"] >= at["line"]:
                    break
                if c["from"] is not None:
                    src_stage = _stage_index(c["from"], stages)
                    if any(posixpath.basename(x.rstrip("/")) in names for x in c["srcs"]) or \
                            posixpath.basename(c["dest"].rstrip("/")) in names:
                        pruned = src_stage is not None and any(
                            r["kind"] == "RUN" and re.search(r"\bturbo\s+prune\b", r["cmd"])
                            for r in by_stage.get(src_stage, []))
                        prune_line = next((r["line"] for r in by_stage.get(src_stage, [])
                                           if r["kind"] == "RUN" and re.search(r"\bturbo\s+prune\b", r["cmd"])),
                                          None)
                        found = {"copy": c, "pruned": pruned, "prune_line": prune_line}
                    elif src_stage is not None and any(
                            x.endswith("/") or posixpath.basename(x) in (".", "*")
                            or not posixpath.splitext(x)[1] and x.rstrip("/") in ("", "/app", "/usr/src/app")
                            for x in c["srcs"]):
                        # A directory from a stage built from this repo may carry its
                        # lockfile; a file from an external image (`--from=watchdog`)
                        # never does.
                        doubts.append(f"line {c['line']} (`{c['text']}`) copies a directory from "
                                      f"the {c['from']} stage, which may hold a lockfile")
                    continue
                for src in c["srcs"]:
                    hit = next((lk for lk in tree_locks if _copied_glob(lk, src, ctx)), None)
                    if hit and (ctx_known or posixpath.basename(_rel(src)) in names):
                        found = {"copy": c, "lock": hit, "pruned": False, "prune_line": None}
                    elif not ctx_known and _rel(src) in ("", ".", "*") and tree_locks:
                        doubts.append(f"line {c['line']} (`{c['text']}`) copies the whole build context, "
                                      f"and whether that context holds {', '.join(sorted(tree_locks))} "
                                      "depends on where the image is built from")
        return found, doubts

    results = []
    for inst in installs:
        found, doubts = find_lock(inst)
        if found and inst["frozen"]:
            status = "uses"
        elif found:
            status = "present"
        elif inst["frozen"]:
            status = "unverified"
            doubts = [f"{_cite(inst['cite'])} runs `{inst['cmd']}`, which fails without a lockfile, but "
                      "no line copying one into that stage names it"] + doubts
        elif doubts:
            status = "unverified"
        else:
            status = "not_used"
        results.append({"inst": inst, "found": found, "status": status, "doubts": doubts})

    statuses = {r["status"] for r in results}
    if statuses <= {"uses", "present"} and "uses" in statuses:
        r = next(r for r in reversed(results) if r["status"] == "uses")
        status = "uses"
    elif statuses == {"present"}:
        return None  # a lockfile is there, not enforced: no claim either way (as before)
    elif statuses == {"not_used"}:
        r, status = results[0], "not_used"
    else:
        r, status = next((x for x in results if x["status"] != "uses"), results[0]), "unverified"
    inst, found = r["inst"], r["found"]
    cites = []
    if found:
        cites.append({"path": df, "line": found["copy"]["line"], "text": found["copy"]["text"]})
    cites.append(inst["cite"])
    why = "; ".join(dict.fromkeys(d for x in results for d in x["doubts"]))
    if status == "unverified" and statuses & {"uses", "not_used", "present"} and not why:
        why = ("its stages install dependencies more than one way: "
               + "; ".join(f"line {x['inst']['at']['line']} runs `{x['inst']['cmd']}`" for x in results))
    return {"status": status, "install": inst, "lock_copy": found, "globals": globals_,
            "why": why, "cites": cites}


def _copied_glob(path: str, src: str, ctx: str) -> bool:
    """`_copied` for one COPY source, with Docker's wildcards (`pnpm-*.yaml`)."""
    if not re.search(r"[*?\[]", src) or _rel(src) in ("", ".", "*"):
        return _copied(path, [src], ctx)
    pattern = posixpath.normpath(posixpath.join(ctx, _rel(src)))
    return fnmatch.fnmatchcase(path, pattern) or fnmatch.fnmatchcase(path, pattern + "/*")


def _cite(c: dict) -> str:
    return f"{c['path']}:{c['line']}"


def _lockfile_finding(hits: list[dict], kind: str) -> dict:
    """One Build & CI fact for every image with the same answer."""
    first = hits[0]
    lk, df = first["lock"], first["df"]
    inst = lk["install"]
    others = [h["df"] for h in hits[1:]]
    also = (f" The same holds for {', '.join(others)}, which also ship the changed code."
            if others else "")
    tools = ""
    if lk["globals"]:
        g = lk["globals"][0]
        tools = (f" (`{g['cmd']}` at {_cite(g['cite'])} installs the {g['cmd'].split()[-1]} CLI only, "
                 "not the app's dependencies.)")
    evidence = "; ".join(f"{_cite(c)} {c['text']}" for c in lk["cites"])
    if kind == "lockfile_shipped":
        copy = lk["lock_copy"]["copy"]
        what = ("the pruned lockfile that `turbo prune` writes"
                + (f" (line {lk['lock_copy']['prune_line']})" if lk["lock_copy"].get("prune_line") else "")
                if lk["lock_copy"]["pruned"] else
                (lk["lock_copy"].get("lock") or posixpath.basename(copy["dest"]) or "the lockfile"))
        text = (f"The shipped build installs from the committed lockfile: {df} line {copy['line']} "
                f"copies {what} (`{copy['text']}`), and {_cite(inst['cite'])} runs `{inst['cmd']}`, "
                f"which installs exactly what the lockfile pins and fails the build if the lockfile and "
                f"package.json disagree. Dependency versions read from the lockfile at this commit are "
                f"what ships.{tools}{also}")
    elif kind == "lockfile_not_shipped":
        pkg = first.get("pkg") or "package.json"
        locks = first.get("locks") or []
        text = (f"The shipped build does not use the committed lockfile: {df} copies {pkg} but not "
                f"{', '.join(locks) or 'a lockfile'} in any stage, then {_cite(inst['cite'])} runs "
                f"`{inst['cmd']}`. Dependency versions are resolved when the image is built, from the "
                f"ranges in {pkg}{first.get('deps') or ''}, so what ships can differ from what the "
                f"lockfile pins.{tools}{also}")
    else:
        text = (f"Could not confirm whether the image installs from the lockfile: {lk['why']} "
                f"({df}). Make no claim either way about whether the lockfile is what ships."
                + also)
    return {"kind": kind, "finding": text, "evidence": evidence,
            "cites": [c for h in hits[:1] for c in h["lock"]["cites"]]}


def analyze_build(
    tree: list[str],
    files: dict[str, str],
    changed: list[str],
    test_paths: list[str],
    mentioned: str = "",
    external_ci: list[dict] | None = None,
    searched_elsewhere: list[str] | None = None,
) -> dict:
    """What CI and the image build actually do with the change and its tests.

    ``files`` holds the CI files, Dockerfiles and manifests that were read.
    ``external_ci`` holds pipelines defined outside the repo, each
    ``{"source": "owner/repo/path", "text"}`` (an Argo pipeline in a
    deployments repo); ``searched_elsewhere`` names the repos looked in.
    Returns ``{"suites": {test_path: {"status", "why"}}, "findings": [...],
    "ci_files": [...], "dockerfiles": [...]}``. A suite's status is ``runs``
    (a CI test command or a real image-build test step reaches it),
    ``not_run`` (CI was found and read, and nothing in it does), or
    ``unknown`` (no CI was found, or a file needed to tell could not be read).
    Finding no CI is never "not run": CI can be defined where this check does
    not look.
    """
    tree_set = set(tree)
    ci_files = sorted(p for p in tree if is_ci_path(p))
    ci_unread = [p for p in ci_files if p not in files]
    ci_sources = [(p, files.get(p) or "") for p in ci_files] + [
        (x["source"], x.get("text") or "") for x in external_ci or [] if x.get("source")]
    # A pipeline (something that runs on a commit), as opposed to a Fastfile's
    # lane library. Only a pipeline that was read and runs no tests is "not run".
    pipelines_read = [p for p, _ in ci_sources if not _LANE_PATH_RE.search(p) and p not in ci_unread]
    ci_test_cmds = []
    # Lines that name a test task in a way the command pattern does not
    # recognise (a job called `test`, a wrapper script). They make the answer
    # "could not tell", never "not run": a pattern miss is not a fact about CI.
    ci_test_hints = []
    for p, text in ci_sources:
        for line in text.splitlines():
            if line.strip().startswith("#"):
                continue
            if _TEST_CMD_RE.search(line):
                ci_test_cmds.append({"file": p, "line": line.strip(), "provider": _ci_provider(p, text)})
                break
            if not ci_test_hints and re.search(_TEST_TASK, line):
                ci_test_hints.append({"file": p, "line": line.strip()})

    findings: list[dict] = []
    docker_runners: list[dict] = []  # image builds whose test step really runs
    docker_noops: list[tuple[str, str]] = []
    relevant_docker: list[str] = []
    # The image the ticket talks about first: a shared directory (utils/) can
    # ship in every function's image, and the finding should lead with the one
    # under test.
    def _named_first(df: str) -> tuple[bool, str]:
        d = posixpath.basename(posixpath.dirname(df))
        return (not (d and re.search(rf"\b{re.escape(d)}\b", mentioned)), df)

    lockfile_hits: list[dict] = []
    cited_texts: dict[str, str] = {}  # the files lockfile facts cite, for the re-check
    for df in sorted((p for p in tree if is_dockerfile(p)), key=_named_first):
        text = files.get(df)
        if text is None:
            continue
        parsed = parse_dockerfile(text)
        ctx = _context_dir(df, parsed["copies"], tree_set)
        ships_change = any(_copied(c, parsed["copies"], ctx) for c in changed if not is_test_path(c))
        if not ships_change:
            continue
        relevant_docker.append(df)
        pkg_srcs = [posixpath.normpath(posixpath.join(ctx, _rel(s)))
                    for s in parsed["copies"] if s.endswith("package.json")]
        whole_ctx = any(s.strip() in (".", "./") for s in parsed["copies"])
        if whole_ctx and posixpath.join(ctx, "package.json").lstrip("/") in tree_set:
            pkg_srcs.append(posixpath.join(ctx, "package.json").lstrip("/"))

        # D: does the image build run the tests?
        for run in parsed["runs"]:
            if not _TEST_CMD_RE.search(run):
                continue
            if _PKG_TEST_RE.search(run) and pkg_srcs:
                pkg = pkg_srcs[0]
                if pkg not in files:
                    docker_runners.append({"dockerfile": df, "cmd": run, "ctx": ctx,
                                           "copies": parsed["copies"], "unknown": True})
                    continue
                script = _package_test_script(files.get(pkg))
                if is_noop_test_script(script):
                    docker_noops.append((df,
                        f"{df} runs `{run}`, but the test script in {pkg} is "
                        f"`{script or '(none)'}`, which runs no tests"
                    ))
                    continue
            docker_runners.append({"dockerfile": df, "cmd": run, "ctx": ctx,
                                   "copies": parsed["copies"], "unknown": False})

        # F: does the image install from the committed lockfile? Every stage.
        lk_ctx, lk_known = _lockfile_context(df, parsed, tree_set)
        lk = lockfile_use(df, text, tree_set, files, lk_ctx, lk_known)
        if lk:
            hit = {"df": df, "lock": lk}
            if lk["status"] == "not_used":
                pkgs = [posixpath.normpath(posixpath.join(lk_ctx, _rel(s)))
                        for s in parsed["copies"] if s.endswith("package.json")]
                if not pkgs and posixpath.join(lk_ctx, "package.json").lstrip("/") in tree_set:
                    pkgs = [posixpath.join(lk_ctx, "package.json").lstrip("/")]
                if not pkgs:
                    lk["status"] = "unverified"
                    lk["why"] = (f"{_cite(lk['install']['cite'])} runs `{lk['install']['cmd']}`, but no line "
                                 "copying a package.json into the image was found")
                else:
                    pkg = pkgs[0]
                    locks, d = [], posixpath.dirname(pkg)
                    names = _LOCKFILES["package.json"]
                    while True:
                        locks += [c for c in ((posixpath.join(d, n) if d else n) for n in names) if c in tree_set]
                        if not d:
                            break
                        d = posixpath.dirname(d)
                    if not locks:
                        lk = None  # nothing committed to be ignored: no claim, as before
                    else:
                        deps = ""
                        try:
                            dep_map = (json.loads(files.get(pkg) or "{}") or {}).get("dependencies") or {}
                            order = sorted(dep_map, key=lambda k: k not in mentioned)
                            named = [f"{k} {dep_map[k]}" for k in order]
                            if named:
                                deps = " (ranges such as " + ", ".join(named[:4]) + ")"
                        except (ValueError, AttributeError):
                            pass
                        hit.update(pkg=pkg, locks=locks, deps=deps)
            if lk:
                lockfile_hits.append(hit)
                cited_texts[df] = text
                for c in lk["cites"]:
                    if c["path"] in files:
                        cited_texts[c["path"]] = files[c["path"]]

    for status, kind in (("uses", "lockfile_shipped"), ("not_used", "lockfile_not_shipped"),
                         ("unverified", "lockfile_unverified")):
        hits = [h for h in lockfile_hits if h["lock"]["status"] == status]
        if hits:
            findings.append(_lockfile_finding(hits, kind))

    suites: dict[str, dict] = {}
    for t in test_paths:
        if ci_unread:
            suites[t] = {"status": "unknown",
                         "why": f"CI config could not be read ({', '.join(ci_unread)})"}
            continue
        if ci_test_cmds:
            c = ci_test_cmds[0]
            also = "".join(f"; {o['provider']} {o['file']} runs `{o['line']}`" for o in ci_test_cmds[1:3])
            suites[t] = {"status": "runs",
                         "why": f"{c['provider']} {c['file']} runs `{c['line']}`{also} "
                                f"(check that its scope includes {t})"}
            continue
        hit = next((r for r in docker_runners if _copied(t, r["copies"], r["ctx"])), None)
        if not hit and ci_test_hints:
            h = ci_test_hints[0]
            suites[t] = {"status": "unknown",
                         "why": (f"{h['file']} has `{h['line']}`, which may run tests but is not a "
                                 f"command this check recognises; read {h['file']} before saying CI "
                                 f"does or does not run {t}")}
            continue
        if hit and hit["unknown"]:
            suites[t] = {"status": "unknown",
                         "why": f"{hit['dockerfile']} runs `{hit['cmd']}` but its package.json could not be read"}
        elif hit:
            suites[t] = {"status": "runs", "why": f"{hit['dockerfile']} runs `{hit['cmd']}` during the image build"}
        elif not pipelines_read:
            where = " and in " + ", ".join(searched_elsewhere) if searched_elsewhere else ""
            lanes = [p for p in ci_files if _LANE_PATH_RE.search(p)]
            why = (f"no CI pipeline was found in the repo (GitHub Actions, Argo, Jenkins, Bitbucket, "
                   f"Codefresh, GitLab, CircleCI and others were looked for){where}"
                   + (f"; {', '.join(lanes)} defines Fastlane lanes, none of which runs tests"
                      if lanes else "")
                   + (f"; {docker_noops[0][1]}" if docker_noops else "")
                   + f". CI may be defined where this check does not look, so whether it runs {t} is unknown")
            suites[t] = {"status": "unknown", "why": why}
        else:
            reasons = [f"none of the CI pipelines ({', '.join(pipelines_read)}) runs a test command"]
            if docker_noops:
                reasons.append(docker_noops[0][1])
                if len(docker_noops) > 1:
                    reasons.append("the same no-op test step is in "
                                   + ", ".join(df for df, _ in docker_noops[1:]))
            not_copied = [r["dockerfile"] for r in docker_runners if not _copied(t, r["copies"], r["ctx"])]
            if not_copied:
                reasons.append(f"{', '.join(not_copied)} runs tests but does not copy {t} into the build")
            suites[t] = {"status": "not_run", "why": "; ".join(reasons)}

    not_run = [t for t, s in suites.items() if s["status"] == "not_run"]
    if not_run:
        findings.insert(0, {
            "kind": "tests_not_run_in_ci",
            "finding": (
                f"Tests exist but are not run in CI: {', '.join(not_run)}. "
                f"{suites[not_run[0]]['why'][:1].upper()}{suites[not_run[0]]['why'][1:]}. "
                "A passing assertion in these files is not proof that the shipped build "
                "behaves that way until someone runs them."
            ),
            "evidence": "; ".join(pipelines_read),
        })
    unknown = [t for t, s in suites.items() if s["status"] == "unknown"]
    if unknown:
        findings.append({
            "kind": "ci_unknown",
            "finding": f"Could not tell whether CI runs {', '.join(unknown)}: {suites[unknown[0]]['why']}.",
            "evidence": "",
        })
    # Say where the tests DO run, so a plan never has to guess it: SK-2719's
    # plan argued from "no CI" that the unit tests proved nothing.
    if ci_test_cmds and any(s["status"] == "runs" for s in suites.values()):
        findings.append({
            "kind": "ci_runs_tests",
            "finding": "CI runs the test suite: " + "; ".join(
                f"{c['provider']} {c['file']} runs `{c['line']}`" for c in ci_test_cmds[:3]) + ".",
            "evidence": "; ".join(c["file"] for c in ci_test_cmds[:3]),
        })
    return {"suites": suites, "findings": findings, "ci_files": ci_files,
            "external_ci": [x["source"] for x in external_ci or [] if x.get("source")],
            "dockerfiles": relevant_docker, "cited_texts": cited_texts}


# ---------------------------------------------------------------------------
# F, re-checked: lockfile claims before the plan is saved
# ---------------------------------------------------------------------------

_LOCKISH = r"(?:the\s+|its\s+|a\s+)?(?:committed\s+|root\s+|pruned\s+)?[\w./@-]*lock(?:file)?\b[\w.-]*"
_LOCK_NOT_USED_RE = re.compile(
    r"\b(?:does\s+not|doesn't|do\s+not|don't|never|not)\s+(?:use|install(?:s|ed)?\s+from|ship\s+(?:with|from)|"
    r"cop(?:y|ies)|honou?r|respect|read)\s+" + _LOCKISH
    + r"|\bwithout\s+" + _LOCKISH
    + r"|\bresolv\w*\s+(?:dependency\s+)?versions?\s+(?:when|at|during)\s+(?:the\s+)?image\s+(?:is\s+)?buil"
    + r"|\blockfile\s+is\s+not\s+what\s+ships", re.I)
_LOCK_USED_RE = re.compile(
    r"\b(?:installs?|installed|resolved|built)\s+(?:\w+\s+){0,3}from\s+" + _LOCKISH, re.I)


def _cited_line_holds(text: str | None, cite: dict) -> bool:
    """Whether line ``cite['line']`` of ``text`` starts the instruction quoted."""
    if text is None:
        return False
    lines = text.splitlines()
    n = cite.get("line") or 0
    if not 1 <= n <= len(lines):
        return False

    def norm(x: str) -> str:
        return " ".join(x.split()).lower()

    raw = lines[n - 1].rstrip()
    continues = raw.endswith("\\")
    head = norm(raw.removesuffix("\\"))
    quoted = norm(cite.get("text") or "")
    if not head or not quoted:
        return False
    # A continued instruction opens on the cited line; anything else is the
    # whole line (a Dockerfile instruction, or a line of the script it calls).
    return quoted.startswith(head) if continues else quoted == head


def recheck_lockfile_claims(findings: list[dict], test_plan, repo_evidence: list[dict] | None
                            ) -> tuple[list[dict], list[dict]]:
    """Rule F, re-read before save.

    Every Build & CI lockfile fact is re-checked against the Dockerfile (and
    script) text it cites: if a cited line is not the COPY or install it
    claims, the fact becomes "could not confirm". Then any lockfile claim the
    model wrote in Risks & Gaps that no fact supports — "does not install from
    pnpm-lock.yaml" while the image runs `pnpm install --frozen-lockfile` on a
    copied lockfile — is removed. Returns the facts and what was changed.
    """
    texts: dict[tuple[str, str], str] = {}
    for e in repo_evidence or []:
        for path, t in ((e.get("build") or {}).get("cited_texts") or {}).items():
            texts[(e.get("repo") or "", path)] = t
    changes: list[dict] = []
    out: list[dict] = []
    for f in findings:
        if f.get("kind") in ("lockfile_shipped", "lockfile_not_shipped"):
            bad = [c for c in f.get("cites") or []
                   if not _cited_line_holds(texts.get((f.get("repo") or "", c["path"])), c)]
            if bad or not f.get("cites"):
                where = ", ".join(_cite(c) for c in bad) or "no line"
                changes.append({"kind": "fact_downgraded", "was": f["finding"], "lines": where})
                f = {**f, "kind": "lockfile_unverified", "cites": [],
                     "finding": (f"Could not confirm whether the image installs from the lockfile: on "
                                 f"re-reading, {where} does not hold the COPY or install line the check "
                                 f"read. Make no claim either way about whether the lockfile is what ships.")}
        out.append(f)

    kinds = {f.get("kind") for f in out}
    risks = getattr(test_plan, "risks_and_gaps", None) or []
    kept = []
    for r in risks:
        blob = " ".join(str(v) for v in (r.values() if isinstance(r, dict) else [r]) if isinstance(v, str))
        says_not = bool(_LOCK_NOT_USED_RE.search(blob))
        says_uses = not says_not and bool(_LOCK_USED_RE.search(blob))
        unsupported = ((says_not and "lockfile_not_shipped" not in kinds)
                       or (says_uses and "lockfile_not_shipped" in kinds and "lockfile_shipped" not in kinds))
        if unsupported:
            changes.append({"kind": "risk_removed",
                            "claim": "does not use the lockfile" if says_not else "uses the lockfile",
                            "was": (r.get("gap") if isinstance(r, dict) else str(r)) or blob[:300],
                            "facts": sorted(k for k in kinds if k and k.startswith("lockfile_")) or ["none"]})
            continue
        kept.append(r)
    if len(kept) != len(risks):
        test_plan.risks_and_gaps = kept
    return out, changes


# ---------------------------------------------------------------------------
# C. Proving unit-test coverage
# ---------------------------------------------------------------------------

_REF_RE = re.compile(r"^\s*`?(?P<path>[^\s`›]+?)(?::\d+(?:-\d+)?)?`?\s*›\s*(?P<name>.+?)\s*$")
_HEARSAY_RE = re.compile(
    r"\b(?:per|from|according to|as stated in|see)\b[^›]*\b(?:PR|pull request|description|commit|summary)\b"
    r"|\bPR\s*#?\d+\s+(?:description|summary|body)\b",
    re.I,
)


def parse_unit_test_ref(ref: str | None) -> tuple[str, str] | None:
    """``(file, test name)`` from ``file › exact test name``, else None."""
    m = _REF_RE.match(ref or "")
    if not m:
        return None
    name = m.group("name").strip().strip("'\"`")
    return (m.group("path"), name) if name else None


#: Several refs in one ``unit_test_ref``: "a.test.ts › one; a.test.ts › two".
_REF_SPLIT_RE = re.compile(r"\s*(?:;|\n)\s*(?=`?[^\s`;›]+`?\s*›)")


def split_unit_test_refs(ref) -> list[str]:
    """Each ``file › test`` in a ``unit_test_ref`` (a string, or a list of them)."""
    if isinstance(ref, (list, tuple)):
        parts = [str(r) for r in ref if r]
    else:
        parts = _REF_SPLIT_RE.split(str(ref or "").strip()) if ref else []
    return [p.strip() for p in parts if p and p.strip()]


def parse_unit_test_refs(ref) -> list[tuple[str, str]]:
    """Every ``(file, test name)`` in ``ref``; empty when any part is not one."""
    parts = split_unit_test_refs(ref)
    parsed = [parse_unit_test_ref(p) for p in parts]
    return [p for p in parsed if p] if parsed and all(parsed) else []


def join_unit_test_refs(refs: Iterable[str]) -> str:
    """One ``unit_test_ref`` string for several tests (UI and markdown show it as is)."""
    return "; ".join(dict.fromkeys(r for r in refs if r))


def _norm(s: str) -> str:
    return " ".join((s or "").split())


_EACH_RE = re.compile(r"\b(?:it|test)(?:\.(?:only|skip|concurrent))*\.each\b")


def _each_table_start(content: str, i: int) -> int:
    """Where a parameterised test starts, when the name at ``i`` belongs to one.

    In ``it.each([...])("name %s", fn)`` the inputs come before the name, so a
    body taken from the name onward hides which values the test runs. SK-2947's
    coverage check called a correct claim "partial" because the table holding
    "Loading CSS chunk 12 failed." was cut off.
    """
    window = content[max(0, i - 4000):i]
    matches = list(_EACH_RE.finditer(window))
    if not matches:
        return i
    m = matches[-1]
    between = window[m.end():]
    if re.search(r"\b(?:it|test)\s*\(", between) or not between.rstrip().endswith("("):
        return i
    return i - len(window) + m.start()


def extract_test_body(content: str, name: str) -> str | None:
    """The source of the test called ``name`` in ``content``.

    Finds the name as a string literal (JS/TS ``it("…")``, Kotlin backticks)
    or as a function name (Python ``def name``, Go ``func Name``, C#/Java
    methods), then takes the balanced block that follows — braces, or for
    Python the indented block. None when the test is not in the file.
    """
    if not content or not name:
        return None
    for q in ('"', "'", "`"):
        i = content.find(f"{q}{name}{q}")
        if i >= 0:
            i = _each_table_start(content, i)
            break
    else:
        m = re.search(rf"\b(?:def|func|fun|void|Task|async\s+Task)\s+{re.escape(name)}\s*\(", content)
        if not m:
            return None
        i = m.start()
        if content[i:].startswith("def "):
            line_start = content.rfind("\n", 0, i) + 1
            indent = i - line_start
            lines = content[line_start:].splitlines()
            body = [lines[0]]
            for ln in lines[1:]:
                if ln.strip() and (len(ln) - len(ln.lstrip())) <= indent:
                    break
                body.append(ln)
            return "\n".join(body)
    j = content.find("{", i)
    if j < 0:
        return content[i:i + 4000]
    depth = 0
    for k in range(j, len(content)):
        ch = content[k]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return content[i:k + 1]
    return content[i:]


_JS_TEST_RE = re.compile(
    r"\b(?:it|test)(?:\.(?:only|skip|concurrent|failing|todo))*\s*\(\s*(?P<q>[\"'`])(?P<name>(?:\\.|(?!(?P=q)).)+?)(?P=q)")
_PY_TEST_RE = re.compile(r"^\s*(?:async\s+)?def\s+(test\w*)\s*\(", re.M)
_GO_TEST_RE = re.compile(r"^func\s+(Test\w+)\s*\(", re.M)
_KT_TEST_RE = re.compile(r"\bfun\s+`([^`]+)`\s*\(")
_ANNOTATED_TEST_RE = re.compile(
    r"(?:@Test\b|\[(?:Fact|Theory|Test|TestMethod)\b[^\]]*\])[^{;]*?\b(?:void|Task|fun|def)\s+(\w+)\s*\(", re.S)


def _each_names(content: str) -> list[str]:
    """Names of ``it.each(table)("name", fn)`` tests: the name follows the table."""
    out = []
    for m in _EACH_RE.finditer(content):
        k = m.end()
        while k < len(content) and content[k].isspace():
            k += 1
        if k >= len(content):
            continue
        if content[k] == "`":  # tagged template table
            end = content.find("`", k + 1)
        elif content[k] == "(":
            depth, end = 0, -1
            for j in range(k, len(content)):
                ch = content[j]
                if ch in "([{":
                    depth += 1
                elif ch in ")]}":
                    depth -= 1
                    if depth == 0:
                        end = j
                        break
        else:
            continue
        if end < 0:
            continue
        rest = re.match(r"\s*\(\s*([\"'`])((?:\\.|(?!\1).)+?)\1", content[end + 1:end + 600])
        if rest:
            out.append(rest.group(2))
    return out


def list_test_names(content: str) -> list[str]:
    """Every test a file defines, in file order where it can tell.

    JS/TS ``it``/``test`` (and ``it.each(...)("name")``), Python ``def
    test_*``, Go ``func Test*``, Kotlin backtick names and annotated
    Java/C#/Kotlin methods. A test a pattern misses is simply not offered as
    a sibling; it is never reported as absent.
    """
    if not content:
        return []
    found: list[tuple[int, str]] = []
    for m in _JS_TEST_RE.finditer(content):
        found.append((m.start(), m.group("name")))
    for name in _each_names(content):
        i = content.find(name)
        found.append((i if i >= 0 else len(content), name))
    for rx in (_PY_TEST_RE, _GO_TEST_RE, _KT_TEST_RE, _ANNOTATED_TEST_RE):
        for m in rx.finditer(content):
            found.append((m.start(), m.group(1)))
    found.sort()
    return list(dict.fromkeys(n for _, n in found))


def _evidence_in_body(evidence: str, body: str) -> bool:
    """Every quoted line of the evidence appears in the test body."""
    lines = [_norm(l) for l in (evidence or "").splitlines() if _norm(l)]
    if not lines:
        return False
    flat = _norm(body)
    return all(l in flat for l in lines)


def _find_source(path: str, sources: dict[str, str]) -> str | None:
    if path in sources:
        return path
    hits = [p for p in sources if p.endswith("/" + _rel(path)) or path.endswith("/" + p)]
    return hits[0] if len(hits) == 1 else None


CASE_SECTIONS = ("happy_path", "edge_cases", "integration_tests", "security_negative_tests")


def iter_cases(test_plan) -> Iterable[tuple[str, int, dict]]:
    for section in CASE_SECTIONS:
        for i, case in enumerate(getattr(test_plan, section, None) or []):
            if isinstance(case, dict):
                yield section, i, case


def _demote(case: dict, reason: str) -> None:
    case["covered_by_unit_test"] = False
    prior = (case.get("unit_test_gap") or "").strip()
    case["unit_test_gap"] = f"{prior} {reason}".strip() if prior and reason not in prior else (prior or reason)


#: How much sibling-test source the coverage critic sees per case. Every test
#: in the cited file comes first; tests from the PR's other test files are
#: ranked by how many of the case's key values they share.
_SIBLING_SAME_FILE_CHARS = 16_000
_SIBLING_OTHER_FILE_CHARS = 8_000
_KEY_TOKEN_RE = re.compile(
    r"[\"'`]([^\"'`\n]{2,60})[\"'`]"        # quoted literals
    r"|(?<![\w.])(-?\d+(?:\.\d+)?)(?:pt|px|dp|sp|ms|s|kb|mb|%)?(?![\w.])"   # numbers, unit or not
    r"|\b([A-Za-z_][A-Za-z0-9_]{2,})\b"        # identifiers and words
)
_TOKEN_STOP = frozenset("""
the and but for not nor are was were with this that these those from into onto than then
has have had its it's does did doing done can could should would will shall may might must
row rows test tests table case cases claim claims value values when while which what where
who why how all any each every both either neither none one two three only also just
asserted assert asserts assertion missing covers cover covered coverage part partial
expect expected tobe toequal true false stays stay goes go its own there their they them
""".split())
#: Boundary words worth matching even though they are ordinary English.
_BOUNDARY_WORDS = frozenset({"null", "undefined", "none", "nil", "empty", "zero", "exactly", "exact",
                             "unmeasured", "measured", "fills", "negative", "max", "min", "limit"})

UI_SURFACES = frozenset({"web_ui", "mobile", "manual_only"})


def _key_tokens(text: str) -> set[str]:
    out = set()
    for m in _KEY_TOKEN_RE.finditer(text or ""):
        tok = next(g for g in m.groups() if g is not None).strip().lower()
        if not tok or tok in _TOKEN_STOP:
            continue
        if m.group(3) and len(tok) < 4 and tok not in _BOUNDARY_WORDS:
            continue
        out.add(tok)
    return out


def collect_sibling_tests(cited: list[tuple[str, str]], test_sources: dict[str, str],
                          focus_text: str = "", truncated: Iterable[str] = ()) -> tuple[list[dict], list[str]]:
    """The other tests a coverage judgement must look at, and what was not shown.

    A case cites one test (often an ``it.each`` table); the claims that table
    leaves out are routinely asserted by the plain tests next to it. SK-3234
    plan 813 called "an unmeasured row stays inline" missing while the next
    three tests in the same file asserted exactly that. Returns
    ``(siblings, unshown)``: every other test in each cited file, then tests
    from the PR's other test files that share the case's key values;
    ``unshown`` names what could not be shown (a file read only in part, or
    tests past the size budget), so a gap is never stated as checked when it
    was not.
    """
    truncated = set(truncated or ())
    cited_set = {(p, n) for p, n in cited}
    cited_paths = list(dict.fromkeys(p for p, _ in cited))
    siblings: list[dict] = []
    unshown: list[str] = []
    used = 0
    for path in cited_paths:
        src = test_sources.get(path) or ""
        for name in list_test_names(src):
            if (path, name) in cited_set:
                continue
            body = extract_test_body(src, name)
            if not body:
                continue
            if used + len(body) > _SIBLING_SAME_FILE_CHARS:
                unshown.append(f"{path} › {name}")
                continue
            used += len(body)
            siblings.append({"path": path, "name": name, "ref": f"{path} › {name}", "body": body})
        if path in truncated:
            unshown.append(f"the rest of {path} (only its first {_TEST_FILE_MAX_CHARS:,} characters were read)")
    focus = _key_tokens(focus_text)
    ranked = []
    if focus:
        for path, src in test_sources.items():
            if path in cited_paths:
                continue
            for name in list_test_names(src):
                body = extract_test_body(src, name)
                if not body:
                    continue
                score = len(_key_tokens(body) & focus)
                if score >= 2:
                    ranked.append((-score, path, name, body))
    ranked.sort(key=lambda r: (r[0], r[1]))
    used = 0
    for _, path, name, body in ranked:
        if used + len(body) > _SIBLING_OTHER_FILE_CHARS:
            break
        used += len(body)
        siblings.append({"path": path, "name": name, "ref": f"{path} › {name}", "body": body})
    return siblings, unshown


def enforce_unit_test_coverage(
    test_plan,
    test_sources: dict[str, str],
    suites: dict[str, dict],
    truncated: Iterable[str] = (),
) -> tuple[list[dict], list[dict]]:
    """Demote every ``covered_by_unit_test`` claim the evidence does not prove.

    A claim stands only when every ``unit_test_ref`` entry (several may be
    listed, ``a › one; a › two``) is ``file › exact test name``, the file is
    one we read, the test is in it, the quoted ``coverage_evidence`` is
    inside those tests, and CI (or the image build) actually runs each file.
    Returns ``(demoted, surviving)``; each surviving entry carries the cited
    test bodies and, for rule AP, every sibling test the critic must also
    read before it may call a claim missing.
    """
    demoted, surviving = [], []
    for section, i, case in iter_cases(test_plan):
        if not case.get("covered_by_unit_test"):
            continue
        ref = case.get("unit_test_ref") or ""
        ref_text = ref if isinstance(ref, str) else " ".join(map(str, ref))
        why = None
        refs = parse_unit_test_refs(ref)
        bodies: list[str] = []
        cited: list[tuple[str, str]] = []
        if _HEARSAY_RE.search(ref_text):
            why = ("coverage was taken from a PR description or commit message, not from the "
                   "test code; not counted as covered")
        elif not refs:
            why = "no `file › test name` citation, so the coverage cannot be checked; not counted as covered"
        else:
            for file, name in refs:
                path = _find_source(file, test_sources)
                if path is None:
                    why = f"{file} was not read when this plan was written, so its coverage is unproven"
                    break
                body = extract_test_body(test_sources[path], name)
                if body is None:
                    why = f"no test named \"{name}\" in {path}"
                    break
                bodies.append(body)
                cited.append((path, name))
            if not why and not _evidence_in_body(case.get("coverage_evidence") or "", "\n".join(bodies)):
                why = (f"the assertion quoted as evidence is not in {join_unit_test_refs(f'{p} › {n}' for p, n in cited)}, "
                       "so the test body was not shown to check this case")
            if not why:
                for path in dict.fromkeys(p for p, _ in cited):
                    st = (suites or {}).get(path) or {"status": "unknown", "why": "CI was not checked"}
                    if st["status"] == "not_run":
                        why = f"tests exist but are not run in CI ({st['why']}); not treated as proof"
                        break
                    if st["status"] != "runs":
                        why = f"could not confirm CI runs {path} ({st['why']}); not treated as proof"
                        break
        if why:
            _demote(case, why)
            demoted.append({"case_id": f"{section}:{i}", "title": case.get("title"), "reason": why})
        else:
            siblings, unshown = collect_sibling_tests(
                cited, test_sources, f"{case.get('expected') or ''} {case.get('test_data') or ''}", truncated)
            surviving.append({"case_id": f"{section}:{i}", "section": section, "index": i, "kind": "claim",
                              "case": case, "test_ref": join_unit_test_refs(f"{p} › {n}" for p, n in cited),
                              "test_body": "\n\n".join(bodies), "siblings": siblings, "unshown": unshown})
    return demoted, surviving


#: A gap that already says it could not be checked is not re-checked.
_GAP_NOT_CLAIM_RE = re.compile(
    r"gap not verified|not read when this plan was written|not run in CI|could not confirm CI|"
    r"PR description|commit message|coverage check could not run|returned no verdict|"
    r"no `file › test name` citation|no test named", re.I)


def _note_gap(report: list[dict], section: str, case: dict, action: str, old: str, reason: str) -> None:
    case.setdefault("grounding_downgrades", []).append(
        {"claim": f"rule AP: unit_test_gap \"{old[:140]}\"", "reason": reason})
    report.append({"section": section, "title": (case.get("title") or "")[:140], "rule": "AP",
                   "action": action, "reason": reason})


def collect_gap_rechecks(test_plan, test_sources: dict[str, str], truncated: Iterable[str] = (),
                         report: list[dict] | None = None) -> list[dict]:
    """Rule AP: every ``unit_test_gap`` the generator wrote, re-grepped.

    Runs before ``enforce_unit_test_coverage`` so it sees only the model's
    own gaps, never a demotion reason code wrote. For each gap that names
    claims as missing, the cited test file and the PR's other test files
    are searched for tests that share the gap's key values (inputs,
    boundaries, expected values). Those candidates go to the coverage
    critic with the case (``kind: "gap"``); ``apply_gap_verdicts`` drops
    what they assert. A gap whose test file was not read, or read only in
    part with no candidate found, is re-worded "gap not verified" here.
    """
    report = report if report is not None else []
    truncated = set(truncated or ())
    items = []
    for section, i, case in iter_cases(test_plan):
        gap = (case.get("unit_test_gap") or "").strip()
        if case.get("covered_by_unit_test") or not gap or _GAP_NOT_CLAIM_RE.search(gap):
            continue
        refs = parse_unit_test_refs(case.get("unit_test_ref"))
        cited, bodies, unread = [], [], []
        for file, name in refs:
            path = _find_source(file, test_sources)
            if path is None:
                unread.append(file)
                continue
            body = extract_test_body(test_sources[path], name)
            if body is not None:
                cited.append((path, name))
                bodies.append(body)
        if unread and not cited:
            new = f"gap not verified: {', '.join(unread)} was not read, so no test in it was checked — {gap}"
            case["unit_test_gap"] = new
            _note_gap(report, section, case, "marked", gap,
                      f"{', '.join(unread)} was not read; the gap is unverified, not confirmed")
            continue
        anchor = cited or [(p, "") for p in ({_find_source(f, test_sources) for f, _ in refs} - {None})]
        siblings, unshown = collect_sibling_tests(
            [(p, n) for p, n in anchor], test_sources,
            f"{gap} {case.get('expected') or ''}", truncated)
        gap_tokens = _key_tokens(gap)
        candidates = [s for s in siblings if _key_tokens(s["body"]) & gap_tokens]
        if not candidates:
            if unshown:
                shown = join_unit_test_refs(f"{p} › {n}" for p, n in cited) or "the cited test"
                new = f"gap not verified: only {shown} was read — {gap}"
                case["unit_test_gap"] = new
                _note_gap(report, section, case, "marked", gap,
                          f"not every test was read ({'; '.join(unshown[:3])}); the gap is unverified")
            continue
        items.append({"case_id": f"{section}:{i}", "section": section, "index": i, "kind": "gap",
                      "case": case, "gap": gap,
                      "test_ref": join_unit_test_refs(f"{p} › {n}" for p, n in cited),
                      "test_body": "\n\n".join(bodies), "siblings": siblings, "unshown": unshown})
    return items


def _covering(v: dict | None, test_sources: dict[str, str]) -> list[dict]:
    """The critic's ``covering_tests`` that hold: the test exists and the quoted assertion is in it."""
    out = []
    for c in (v or {}).get("covering_tests") or []:
        if not isinstance(c, dict):
            continue
        parsed = parse_unit_test_ref(c.get("ref"))
        if not parsed:
            continue
        path = _find_source(parsed[0], test_sources)
        body = extract_test_body(test_sources[path], parsed[1]) if path else None
        if body and _evidence_in_body(c.get("assertion") or "", body):
            out.append({"path": path, "name": parsed[1], "ref": f"{path} › {parsed[1]}",
                        "assertion": (c.get("assertion") or "").strip()})
    return out


def _ci_blocker(paths: Iterable[str], suites: dict[str, dict] | None) -> str | None:
    for path in dict.fromkeys(paths):
        st = (suites or {}).get(path) or {"status": "unknown", "why": "CI was not checked"}
        if st["status"] == "not_run":
            return f"{path} is not run in CI ({st['why']}); not treated as proof"
        if st["status"] != "runs":
            return f"could not confirm CI runs {path} ({st['why']}); not treated as proof"
    return None


def _unverified_prefix(s: dict) -> str:
    if not s.get("unshown"):
        return ""
    return f"gap not verified: only {s['test_ref'] or 'the cited test'} and the tests shown with it were read — "


def apply_coverage_verdicts(surviving: list[dict], verdicts: dict[str, dict] | None,
                            test_sources: dict[str, str] | None = None,
                            suites: dict[str, dict] | None = None) -> list[dict]:
    """Demote the cases the semantic check did not call fully covered.

    ``verdicts`` maps case_id to ``{"verdict": "full"|"partial"|"none",
    "missing": str, "covering_tests": [{"ref", "assertion"}]}``. None means
    the check could not run: then nothing is confirmed, and every surviving
    claim is demoted with that reason. Sibling tests the critic relied on
    are added to ``unit_test_ref`` once their assertion is found in them
    (rule AP) and their file's CI runs.
    """
    demoted = []
    for s in surviving:
        v = (verdicts or {}).get(s["case_id"]) if verdicts is not None else None
        case = s["case"]
        extra = [c for c in _covering(v, test_sources or {}) if c["ref"] not in s["test_ref"].split("; ")]
        if verdicts is None:
            why = "the coverage check could not run, so this case's coverage is unconfirmed"
        elif not v:
            why = "the coverage check returned no verdict for this case; not counted as covered"
        elif v.get("verdict") == "full":
            blocker = _ci_blocker((c["path"] for c in extra), suites) if extra else None
            if not blocker:
                if extra:
                    case["unit_test_ref"] = join_unit_test_refs([s["test_ref"], *(c["ref"] for c in extra)])
                    case["coverage_evidence"] = "\n".join(
                        [case.get("coverage_evidence") or "", *(c["assertion"] for c in extra)]).strip()
                continue
            why = f"the other claims are asserted by {join_unit_test_refs(c['ref'] for c in extra)}, but {blocker}"
        elif v.get("verdict") == "partial":
            refs = join_unit_test_refs([s["test_ref"], *(c["ref"] for c in extra)])
            if extra:
                case["unit_test_ref"] = refs
            why = (f"{_unverified_prefix(s)}{refs} covers only part of this case — missing: "
                   f"{v.get('missing') or 'unspecified'}")
        else:
            why = (f"{_unverified_prefix(s)}{s['test_ref']} does not check this case's condition: "
                   f"{v.get('missing') or 'unspecified'}")
        _demote(case, why)
        demoted.append({"case_id": s["case_id"], "title": case.get("title"), "reason": why})
    return demoted


def apply_gap_verdicts(items: list[dict], verdicts: dict[str, dict] | None,
                       test_sources: dict[str, str], suites: dict[str, dict] | None,
                       report: list[dict] | None = None) -> list[dict]:
    """Rule AP, second half: drop the gap claims another test asserts.

    ``full``: every claim is asserted by the tests the critic names (each
    one found in the file, its assertion found in its body). A non-UI case
    becomes ``covered_by_unit_test`` with all of them as refs, when CI runs
    their files; a UI case keeps its manual run but no longer says the
    claims are missing. ``partial`` with named tests: the gap shrinks to
    what is left and the tests join the refs. Anything else leaves the
    generator's gap as it was. Each change is a ``grounding_downgrades``
    entry on the case and a ``report`` finding.
    """
    report = report if report is not None else []
    for it in items:
        v = (verdicts or {}).get(it["case_id"])
        case, old = it["case"], it["gap"]
        covering = _covering(v, test_sources)
        if not v or not covering or v.get("verdict") not in ("full", "partial"):
            continue
        cited = [r for r in it["test_ref"].split("; ") if r]
        refs = join_unit_test_refs([*cited, *(c["ref"] for c in covering)])
        named = join_unit_test_refs(c["ref"] for c in covering)
        if v.get("verdict") == "full":
            ui = (case.get("surface") or "") in UI_SURFACES
            blocker = _ci_blocker((c["path"] for c in covering), suites)
            case["unit_test_ref"] = refs
            if not ui and not blocker:
                case["covered_by_unit_test"] = True
                case["coverage_evidence"] = "\n".join(
                    [case.get("coverage_evidence") or "", *(c["assertion"] for c in covering)]).strip()
                case.pop("unit_test_gap", None)
                _note_gap(report, it["section"], case, "fixed", old,
                          f"re-read the test files: {named} assert these claims, so the case is fully covered by {refs}")
            elif not ui:
                case["unit_test_gap"] = f"every claim is asserted by {refs}, but {blocker}"
                _note_gap(report, it["section"], case, "fixed", old,
                          f"re-read the test files: {named} assert these claims; {blocker}")
            else:
                case["unit_test_gap"] = (f"not missing from the unit tests — {refs} assert these claims; "
                                         f"this case stays manual because it checks the {case.get('surface')} itself")
                _note_gap(report, it["section"], case, "fixed", old,
                          f"re-read the test files: {named} assert the claims the gap called missing")
        else:
            missing = (v.get("missing") or "").strip()
            # Only a test the gap did not already cite changes it; the critic
            # rephrasing the gap about the cited test is not a correction.
            if not missing or not [c for c in covering if c["ref"] not in cited]:
                continue
            case["unit_test_ref"] = refs
            case["unit_test_gap"] = f"{refs} cover only part of this case — missing: {missing}"
            _note_gap(report, it["section"], case, "fixed", old,
                      f"re-read the test files: {named} assert part of what the gap called missing; "
                      f"still missing: {missing}")
    return report


COVERAGE_CRITIC_SYSTEM_PROMPT = """You check whether automated tests prove a manual test case.

For each item you get one manual case (title, steps, expected result), the
exact source of the test(s) it cites, and the source of the OTHER tests in
the same file and in the change's other test files. Judge against ALL the
tests shown, not only the cited one: a cited `it.each` table often leaves a
boundary out that the plain test right after it asserts. A claim is covered
when ANY shown test asserts it with the same input shape, the same position
or boundary, and the same expected value.

Answer "full" only if every claim in the expected result is asserted by some
shown test. Anything less is "partial" (some claims asserted, others not) or
"none".

Be literal. Examples of "partial" or "none":
- The case puts a value past a size or position limit; no test puts it there.
- The case claims two things (a value AND its unit or format); the tests assert one.
- A test checks a mock was called, the case checks an observable outcome.
- A test name says it, but no assertion in its body checks it.

In `covering_tests` list every test whose assertions you relied on, cited
test included: `ref` is "<file> › <exact test name as shown>", `assertion`
is the assertion line copied verbatim from that test's body. For anything
short of "full", `missing` names, in one sentence, only the claims NO shown
test asserts.

Some items say "The plan claims these are missing". Check that claim against
every test shown; do not repeat it unless no shown test asserts it."""

REPORT_COVERAGE_TOOL = {
    "name": "report_coverage",
    "description": "Report, per case, whether the shown tests prove it.",
    "input_schema": {
        "type": "object",
        "properties": {
            "verdicts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "case_id": {"type": "string"},
                        "verdict": {"type": "string", "enum": ["full", "partial", "none"]},
                        "missing": {"type": "string"},
                        "covering_tests": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "ref": {"type": "string"},
                                    "assertion": {"type": "string"},
                                },
                                "required": ["ref", "assertion"],
                            },
                        },
                    },
                    "required": ["case_id", "verdict"],
                },
            }
        },
        "required": ["verdicts"],
    },
}


def build_coverage_critic_message(surviving: list[dict]) -> str:
    parts = []
    for s in surviving:
        c = s["case"]
        steps = "\n".join(f"  {n}. {st}" for n, st in enumerate(c.get("steps") or [], 1))
        part = (f"### {s['case_id']}\nTitle: {c.get('title')}\nSteps:\n{steps}\n"
                f"Expected: {c.get('expected')}\nTest data: {c.get('test_data') or '-'}\n")
        if s.get("kind") == "gap":
            part += f"The plan claims these are missing from the tests: {s['gap']}\n"
        if s.get("test_body"):
            part += f"Cited test: {s['test_ref']}\n```\n{s['test_body'][:6000]}\n```"
        sib = s.get("siblings") or []
        if sib:
            part += "\nOther tests in the same file and the change's test files:"
            for t in sib:
                part += f"\n#### {t['ref']}\n```\n{t['body']}\n```"
        if s.get("unshown"):
            part += "\nNot shown (too long or not read): " + "; ".join(s["unshown"][:10])
        parts.append(part)
    return "\n\n".join(parts)


def parse_coverage_verdicts(raw) -> dict[str, dict]:
    out = {}
    for v in (raw or {}).get("verdicts") or []:
        if isinstance(v, dict) and v.get("case_id"):
            out[str(v["case_id"])] = {"verdict": v.get("verdict"), "missing": v.get("missing") or "",
                                      "covering_tests": [c for c in v.get("covering_tests") or []
                                                         if isinstance(c, dict)]}
    return out


# ---------------------------------------------------------------------------
# B. Deployment
# ---------------------------------------------------------------------------

#: Environments a case can only run in once the change is deployed.
_ENV_NAME_RE = re.compile(
    r"\b(integ|integration environment|staging|stage|prod|production|uat|qa environment|"
    r"sandbox|non-?prod|dev environment|preview environment|cluster|pod)\b",
    re.I,
)
#: A case's own `environment` field may just say "deployed"; a checklist line
#: that mentions "the deployed commit" while running tests locally may not.
_DEPLOYED_ENV_RE = re.compile(_ENV_NAME_RE.pattern[:-3] + r"|deployed)\b", re.I)
_LOCAL_ENV_RE = re.compile(
    r"\b(local|offline|harness|localhost|developer machine|unit|jest|ci only|in-process|"
    r"no(?:t)? deploy\w*|source inspection|code inspection|static analysis|code review)\b",
    re.I,
)
_DEPLOY_CHECK_RE = re.compile(
    r"(deploy|image tag|argo ?cd|running build|build number|app version|version endpoint|pod image|"
    r"release tag|commit)",
    re.I,
)


def needs_deployed_env(case: dict) -> bool:
    env = f"{case.get('environment') or ''} {case.get('preconditions') or ''}"
    if _LOCAL_ENV_RE.search(case.get("environment") or ""):
        return False
    return bool(_DEPLOYED_ENV_RE.search(env)) or bool(
        re.search(r"https?://(?!localhost|127\.0\.0\.1)", case.get("environment") or "")
    )


#: A first step that IS a deploy check (and nothing else), so the code's check
#: may take its place. Looser matches (a step that mentions a commit) are left
#: alone: replacing a real step would drop part of the case.
_DEPLOY_STEP_RE = re.compile(
    r"^\s*(?:deploy(?:ment)?\s+check|build\s+check|verify\s+the\s+deploy|confirm\s+the\s+deploy|"
    r"check\s+the\s+deploy)|\b(?:image\s+tag|argo\s?cd\s+app|pod'?s?\s+image|values\.ya?ml\b[^.]*\btag)",
    re.I,
)


def is_model_deploy_step(step: str) -> bool:
    return isinstance(step, str) and bool(_DEPLOY_STEP_RE.search(step)) and bool(
        re.search(r"\b(confirm|check|verify|make sure|ensure)\b", step, re.I))


def has_deploy_check_first(case: dict) -> bool:
    steps = case.get("steps") or []
    first = steps[0] if steps and isinstance(steps[0], str) else ""
    return bool(_DEPLOY_CHECK_RE.search(first)) and bool(
        re.search(r"\b(confirm|check|verify|make sure|ensure)\b", first, re.I)
    )


def deploy_check_step(commit: str | None, how: str | None) -> str:
    sha = (commit or "")[:7]
    what = f"merged commit {sha}" if sha else "the merged change"
    how = how or ("read the deployment repo's image tag for this environment, the ArgoCD "
                  "app's image, or the running pod's image")
    return (f"Deploy check: confirm this environment runs {what} (or a later build that "
            f"contains it) — {how}. If it does not, stop: the case is blocked on deployment.")


#: What a case says instead of repeating the build check (rule Z): the check is
#: written once, at the top of the plan, and every case that needs a running
#: build points at it.
BUILD_CHECK_PRECONDITION = "Precondition: Build check passed"
_REGRESSION_PREFIX = "Precondition: Build check passed (top of plan). "


def _precondition_ref(mine: list[dict] | None) -> str:
    from .build_targets import short_name

    names = sorted({short_name(t["repo"]) for t in mine or []})
    scope = f" for {', '.join(names)}" if names else ""
    return f"{BUILD_CHECK_PRECONDITION}{scope} (see Build check at the top of the plan)."


def enforce_deploy_precondition(test_plan, commit: str | None = None, how: str | None = None,
                                extra_cases: list[dict] | None = None, *,
                                targets: list[dict] | None = None,
                                when: str | None = None,
                                top: dict | None = None) -> list[str]:
    """Write the build check once, at the top, and point every case that needs it there.

    With ``targets`` (``build_targets.build_targets``) the check names the repos
    the cases exercise, each with its OWN merge commit, each checked the way its
    platform ships — a deployed image that contains the merge (an ancestor
    check, not an exact tag) for a service, the installed app's version and
    source commit for an iOS or Android build. Without targets it is the
    single-commit check older callers relied on.

    Rule Z: the check used to be pasted as step 1 of every case, several lines
    of SHAs per case. It is now built once into ``top["build_check"]`` (rendered
    at the top of the plan) and each case gets "Precondition: Build check
    passed for <repos>" in its preconditions. A first step the model wrote as
    its own deploy check is removed (step references after it move up): the
    plan's check replaces it. On SK-2719 that step demanded one exact image
    tag, and on SK-2889 an iOS case's precondition checked a build number while
    the step code added asked for an ArgoCD app. An exact image tag a case pins
    in its preconditions, environment or steps is rewritten to "a build that
    contains <merge commit>".
    """
    from .build_targets import build_check_step, short_requirement, targets_for_case, unpin_tags

    from .deployment_roles import case_text, hosts_in, is_job_case

    fixed = []
    used: dict[str, dict] = {}
    # Rule AJ: what the cases on each repo call (hosts) and whether any tests
    # cron/job behaviour, so the check names the deployment that serves them.
    surfaces: dict[str, dict] = {}
    any_case = False
    cases = list(iter_cases(test_plan)) + [("needs_spec_cases", i, c)
                                            for i, c in enumerate(extra_cases or [])]
    for section, i, case in cases:
        if not isinstance(case, dict):
            continue
        mine = targets_for_case(case, targets) if targets else []
        if mine:
            for key in ("preconditions", "environment"):
                if isinstance(case.get(key), str):
                    case[key], n = unpin_tags(case[key], mine)
                    if n:
                        case["pinned_tag_replaced"] = True
        if not needs_deployed_env(case):
            continue
        any_case = True
        hosts, jobs = hosts_in(case_text(case)), is_job_case(case)
        for t in mine:
            used[t["repo"]] = t
            sf = surfaces.setdefault(t["repo"], {"hosts": [], "jobs": False})
            sf["hosts"] += [h for h in hosts if h not in sf["hosts"]]
            sf["jobs"] = sf["jobs"] or jobs
        pre = case.get("preconditions") if isinstance(case.get("preconditions"), str) else ""
        if BUILD_CHECK_PRECONDITION in pre:
            continue
        steps = list(case.get("steps") or [])
        if steps and isinstance(steps[0], str) and (
                is_model_deploy_step(steps[0]) or steps[0].startswith(("Build check:", "Deploy check:"))):
            # The model's own check (or one an earlier pass pasted): the plan's
            # check replaces it, so the step goes and later references move up.
            steps = steps[1:]
            case["deploy_check_replaced"] = True
            for field in ("step_grounding", "navigation_routes"):
                if not isinstance(case.get(field), list):
                    continue
                refs = []
                for ref in case[field]:
                    if isinstance(ref, dict) and isinstance(ref.get("step"), int) and ref["step"] > 0:
                        if ref["step"] == 1:
                            continue
                        ref["step"] -= 1
                    refs.append(ref)
                case[field] = refs
        case["steps"] = [unpin_tags(s, mine)[0] if (mine and isinstance(s, str)) else s for s in steps]
        case["preconditions"] = f"{_precondition_ref(mine)} {pre}".strip()
        case["deploy_check_added"] = True
        fixed.append(f"{section}:{i}")
    # Checklist lines are bare strings and have skipped every case guard
    # before (SK-2342). One that sends the tester to a deployed environment
    # gets the same precondition, as a prefix — the line count, which the
    # progress key fingerprints, is unchanged.
    lines = getattr(test_plan, "regression_checklist", None) or []
    sha = (commit or "")[:7]
    for i, line in enumerate(lines):
        if not isinstance(line, str) or not _ENV_NAME_RE.search(line):
            continue
        if BUILD_CHECK_PRECONDITION in line or "Deploy check first" in line or "Build check first" in line:
            continue
        if targets:
            mine = targets_for_case({"expected": line}, targets)
            if not mine or all(t["commit"] and t["commit"][:7] in line for t in mine):
                continue
            for t in mine:
                used[t["repo"]] = t
                sf = surfaces.setdefault(t["repo"], {"hosts": [], "jobs": False})
                sf["hosts"] += [h for h in hosts_in(line) if h not in sf["hosts"]]
        elif sha and sha in line:
            continue
        any_case = True
        m = re.match(r"^(\s*(?:🔴|🟡|🟢)\s*)", line)
        head = m.group(1) if m else ""
        lines[i] = head + _REGRESSION_PREFIX + line[len(head):]
        fixed.append(f"regression_checklist:{i}")
    if top is not None and any_case:
        chosen = [t for t in (targets or []) if t["repo"] in used] or list(targets or [])
        step = build_check_step(chosen, when, surfaces) if chosen else deploy_check_step(commit, how)
        top["build_check"] = {
            "step": step,
            "repos": [t["repo"] for t in chosen],
            "summary": short_requirement(chosen) if chosen else (
                f"the environment runs merged commit {sha} or later" if sha
                else "the environment runs the merged change"),
            "cases": len(fixed),
        }
    return fixed


_COMMENT_ID_RE = re.compile(r"\b(\d{4,})\b")


def comment_dates(comments: list[dict] | None) -> dict[str, str]:
    """``{comment id: "YYYY-MM-DD"}`` for the ticket's comments that carry both."""
    out = {}
    for c in comments or []:
        if isinstance(c, dict) and c.get("id") and c.get("created"):
            out[str(c["id"])] = str(c["created"])[:10]
    return out


def cited_comments(text: str, dates: dict[str, str]) -> list[str]:
    """The ticket comment ids a sentence cites, in order, known ids only."""
    seen = []
    for m in _COMMENT_ID_RE.finditer(text or ""):
        if m.group(1) in dates and m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


def comment_claim_sentence(statement: str, ids: list[str], dates: dict[str, str],
                           superseded: str = "") -> str:
    """A ticket comment's deployment claim, dated and labelled as a point in time."""
    newest = max(dates[i] for i in ids)
    cites = ", ".join(f"comment {i} ({dates[i]})" for i in ids)
    out = (f"As of {newest}, a ticket comment said: {statement.strip().rstrip('.')} ({cites}). "
           "That is a point-in-time claim, not a deployment read: it blocks no case, and the "
           "build check at the top of the plan decides.")
    return f"{out} {superseded}".strip()


def build_deployment_status(deploy_state: list[dict] | None, model_status: dict | None,
                            repos: list[str], when: str, targets: list[dict] | None = None,
                            comments: list[dict] | None = None) -> dict:
    """The banner at the top of the plan: is the change running anywhere?

    With ``targets``, an app repo (iOS, Android) is never said to lack a
    deployment source: an app has no deployment, and its cases check the
    installed build instead. A deployments repo is not a target at all.

    The status comes from a deployment read only (``deploy_state``). The
    model's ``deployment_status`` is shown, but a statement that rests on
    ticket comments is dated ("as of <comment date>") and never makes the
    plan ``not_deployed``: SK-3059's regenerated plan kept "PR #100 is not
    deployed (comment 346733)" after the change had shipped to integ. With no
    readable source the status is ``unknown``.
    """
    warnings, deployed_envs, concerns = [], [], []
    deployed_repos: set = set()
    dates = comment_dates(comments)
    if targets is not None:
        from .build_targets import short_requirement

        for t in targets:
            if t["platform"] in ("ios", "android"):
                warnings.append(
                    f"{t['repo']} is an {'iOS' if t['platform'] == 'ios' else 'Android'} app, so there "
                    f"is no deployment to read: every case on it starts by checking that "
                    f"{short_requirement([t])}."
                )
        repos = [t["repo"] for t in targets if t["platform"] not in ("ios", "android")]
    relevant = [e for e in deploy_state or [] if e.get("ships") is not False]
    skipped = sorted({e.get("service") or e.get("env") for e in deploy_state or []
                      if e.get("ships") is False})
    for e in relevant:
        if e.get("error"):
            w = f"Could not check {e['env']} ({e['repo']}): {e['error']}."
            warnings.append(w)
            concerns.append(w)
            continue
        prs = e.get("prs") or []
        missing = [f"#{p['number']}" for p in prs if p.get("included") is False]
        if prs and len(missing) == len(prs):
            w = (f"Not deployed to {e['env']} as of {e.get('source') or 'the deployment config'} "
                 f"({when}): it runs {e.get('tag')}, which does not contain {', '.join(missing)}.")
            warnings.append(w)
            concerns.append(w)
        elif missing:
            w = f"Partly deployed to {e['env']}: {e.get('tag')} lacks {', '.join(missing)}."
            warnings.append(w)
            concerns.append(w)
        elif prs and all(p.get("included") for p in prs):
            deployed_envs.append(e["env"])
            deployed_repos.add(e.get("repo"))
    if skipped:
        warnings.append(f"Not read for this change: {', '.join(skipped)} — no changed file ships in "
                        f"{'that image' if len(skipped) == 1 else 'those images'}.")
    ms = model_status if isinstance(model_status, dict) else {}
    if (ms.get("deployed") in ("no", "unknown")) and (ms.get("statement") or "").strip():
        statement = ms["statement"].strip()
        src = str(ms.get("source") or "")
        ids = cited_comments(f"{src} {statement}", dates)
        if ids:
            superseded = (f"Superseded by the deployment read at {when}: "
                          f"{', '.join(deployed_envs)} {'runs a build' if len(deployed_envs) == 1 else 'run builds'} "
                          "that contain the change." if deployed_envs else "")
            statement = re.sub(r"\s*\((?:comments?\s+\d+(?:,\s*)?)+\)\s*$", "", statement)
            warnings.append(comment_claim_sentence(statement, ids, dates, superseded))
        else:
            warnings.append(f"{statement}{f' ({src})' if src else ''}")
    checked = {e.get("repo") for e in deploy_state or []}
    unchecked = [r for r in repos if r not in checked]
    if unchecked and targets is not None:
        warnings.append(
            f"Deployment was not checked: no deployment source is configured or was found for "
            f"{', '.join(unchecked)}, so whether it is deployed is unknown. Every case that needs "
            "a deployed environment starts with the build check; none is blocked on deployment."
        )
    elif targets is None and not deploy_state and not warnings:
        warnings.append(
            f"Deployment was not checked: no deployment source is configured for "
            f"{', '.join(repos) or 'this repo'}. Every case that needs a deployed environment "
            "starts with a deploy check."
        )
    # Deployed when every repo the change needs has some environment running
    # all its PRs: a tester can test there, even while staging and prod still
    # lack it (those lines stay listed). A repo nobody could read is unknown.
    if deployed_envs and (all(r in deployed_repos for r in repos) if repos else not concerns):
        status = "deployed"
    elif not deployed_envs and any(c.startswith("Not deployed") for c in concerns):
        status = "not_deployed"
    else:
        status = "unknown"
    return {"status": status, "deployed_envs": deployed_envs, "warnings": warnings}


# ---------------------------------------------------------------------------
# A. Did the plan use the notes?
# ---------------------------------------------------------------------------

def check_note_usage(test_plan, notes: list[dict], disagreements: list[dict] | None,
                     comment_ids: Iterable[str] = (),
                     extra_cases: list[dict] | None = None) -> dict:
    """Which testing notes each case cites, and which notes nothing used.

    Unknown comment ids are dropped from cases — a citation of a comment that
    does not exist is worse than none.
    """
    known = {n["id"] for n in notes}
    used: dict[str, list[str]] = {n["id"]: [] for n in notes}
    targets = list(iter_cases(test_plan)) + [("needs_spec_cases", i, c)
                                              for i, c in enumerate(extra_cases or [])]
    real = {str(c) for c in comment_ids} | known
    for section, i, case in targets:
        if not case.get("source_comment_ids"):
            continue
        ids = [str(x).strip() for x in case["source_comment_ids"] if str(x).strip() in real]
        case["source_comment_ids"] = ids
        for cid in ids:
            if cid in used:
                used[cid].append(f"{section}:{i}")
    dis = [d for d in (disagreements or []) if isinstance(d, dict) and str(d.get("comment_id") or "") in known]
    disputed = {str(d["comment_id"]) for d in dis}
    unused = [n for n in notes if not used[n["id"]] and n["id"] not in disputed]
    return {
        "primary_notes": [{**n, "used_by": used[n["id"]]} for n in notes],
        "disagreements": dis,
        "unused": unused,
    }


# ---------------------------------------------------------------------------
# Gathering — the only part that talks to GitHub
# ---------------------------------------------------------------------------

#: Whole test files, not the 4,000-character head the repository context
#: keeps: the assertion that proves or disproves a case can be anywhere.
_TEST_FILE_MAX_CHARS = 40_000


def _ref_for(prs: list[dict]) -> str | None:
    merged = [p for p in prs if (p.get("status") or "").upper() == "MERGED" and p.get("merge_commit_sha")]
    if merged:
        return max(merged, key=lambda p: p.get("merged_at") or "")["merge_commit_sha"]
    open_ = [p for p in prs if p.get("head_sha")]
    return open_[0]["head_sha"] if open_ else None


async def gather_repo_evidence(github, pull_requests: list[dict] | None, mentioned: str = "",
                               deployments: dict | None = None) -> list[dict]:
    """Read tests, CI config, Dockerfiles and manifests at each repo's merge commit.

    One entry per code repo the ticket's PRs touch::

        {"repo", "ref", "error", "test_sources": {path: text},
         "truncated": [paths], "build": analyze_build(...),
         "platform": "backend" | "ios" | "android" | "web" | "unknown",
         "app_version": build_targets.parse_app_version(...) or None}

    ``ref`` is that repo's OWN merge commit, never another repo's.
    ``deployments`` (``build_targets.discover_deployments``) adds the CI
    pipelines kept outside the repo and names the deployments repos, which
    are skipped: nothing a tester runs is built from them. ``error`` is set,
    and nothing else is claimed about the repo, when its tree could not be
    listed.
    """
    from .build_targets import detect_platform, gate_prs, parse_app_version, version_files

    deployments = deployments or {}
    skip = set(deployments.get("deployments_repos") or [])
    by_repo: dict[str, list[dict]] = {}
    for pr in pull_requests or []:
        if isinstance(pr, dict) and pr.get("repository") and pr["repository"] not in skip:
            by_repo.setdefault(pr["repository"], []).append(pr)
    out = []
    for repo, prs in by_repo.items():
        # The build gate's PRs (build_targets.gate_prs): files are read at the
        # commit the plan checks, never at an unrelated PR's merge.
        gate = gate_prs(prs)[0]
        ref = _ref_for(gate)
        entry = {"repo": repo, "ref": ref, "error": None, "test_sources": {},
                 "truncated": [], "build": None, "platform": None, "app_version": None,
                 "capabilities": None, "commands": None, "ticket_base": None}
        out.append(entry)
        if not gate:
            # Every PR in the repo is tagged with another ticket: reading it
            # at their commits would describe someone else's change.
            entry["error"] = (f"no PR linked in {repo} is this ticket's change (each is tagged "
                              "with another ticket), so its tests, CI and build were not checked")
            continue
        tree = await github.list_tree(repo, ref) if (github and ref) else None
        if tree is None:
            entry["error"] = (f"could not list {repo} at {(ref or 'its merge commit')[:7]}, so its "
                              "tests, CI and build were not checked")
            continue
        changed = sorted({f.get("filename") for pr in prs for f in (pr.get("files_changed") or [])
                          if isinstance(f, dict) and f.get("filename") and f.get("status") != "removed"})
        tests = select_test_files(tree, changed)
        dockerfiles = [p for p in tree if is_dockerfile(p)][:20]
        ci = [p for p in tree if is_ci_path(p)][:12]
        entry["platform"] = detect_platform(tree, changed)
        versions = version_files(tree, entry["platform"])
        first = await github.fetch_files_at_ref(repo, ref, tests + dockerfiles + ci)
        # An app's project.pbxproj is routinely past the 300 KB cap that keeps
        # generated blobs out of prompts; read below the cap, it fell back to
        # project.yml's placeholder 1.0.0 where Xcode builds 2.13.0.
        version_texts = await github.fetch_files_at_ref(repo, ref, versions, max_bytes=8_000_000) \
            if versions else {}
        entry["app_version"] = parse_app_version(
            entry["platform"], {p: version_texts[p] for p in versions if p in version_texts})
        if entry["platform"] == "ios":
            # Rule N: device family, orientations and entitlements, so no case
            # asks for a device or orientation the app does not ship for.
            from .platform_capabilities import capability_files, parse_ios_capabilities

            pbx = next((p for p in versions if p.endswith("project.pbxproj")), None)
            wanted = capability_files(tree)
            cap_texts = await github.fetch_files_at_ref(repo, ref, wanted) if wanted else {}
            try:
                entry["capabilities"] = parse_ios_capabilities(
                    pbx, version_texts.get(pbx) if pbx else None, cap_texts)
            except Exception as e:  # a parse failure is "unread", never "unsupported"
                logger.warning("platform capabilities of %s unreadable: %s", repo, e)
                entry["capabilities"] = None
        # Manifests the Dockerfiles copy, plus the root one.
        manifests = {"package.json"} if "package.json" in tree else set()
        for df in dockerfiles:
            parsed = parse_dockerfile(first.get(df) or "")
            ctx = _context_dir(df, parsed["copies"], set(tree))
            for s in parsed["copies"]:
                if s.endswith("package.json"):
                    manifests.add(posixpath.normpath(posixpath.join(ctx, _rel(s))))
        # Rule Y: the build config that names commands and identifiers (Gradle
        # variants and their application ids, package.json scripts), read at
        # the same commit. Rule T: the merge base of the ticket's first PR.
        from .build_commands import command_files, read_command_facts, ticket_base

        cmd_paths = [p for p in command_files(tree, tests=tests) if p not in manifests]
        # Rule F: build scripts the Dockerfiles call can install dependencies too.
        scripts = {p for df in dockerfiles for p in dockerfile_scripts(first.get(df) or "", tree)}
        wanted = sorted({m for m in manifests if m in tree} | set(cmd_paths) | scripts)
        second = await github.fetch_files_at_ref(repo, ref, wanted)
        files = {**first, **second}
        try:
            entry["commands"] = read_command_facts(
                tree, {**version_texts, **files}, entry["platform"],
                (entry["app_version"] or {}).get("bundle_ids") if entry["platform"] == "ios" else None,
                tests=tests)
        except Exception as e:  # unread is never "no commands"
            logger.warning("build commands of %s unreadable: %s", repo, e)
            entry["commands"] = None
        entry["ticket_base"] = await ticket_base(github, repo, prs)
        for t in tests:
            if t in files:
                text = files[t]
                if len(text) > _TEST_FILE_MAX_CHARS:
                    text = text[:_TEST_FILE_MAX_CHARS]
                    entry["truncated"].append(t)
                entry["test_sources"][t] = text
        entry["build"] = analyze_build(
            tree, files, changed, list(entry["test_sources"]), mentioned,
            external_ci=(deployments.get("pipelines") or {}).get(repo),
            searched_elsewhere=sorted(skip),
        )
        unread_tests = [t for t in tests if t not in files]
        if unread_tests:
            entry["build"]["findings"].append({
                "kind": "tests_unread",
                "finding": f"Could not read {', '.join(unread_tests)}, so no case may rely on them.",
                "evidence": "",
            })
    return out


def render_repo_evidence(entries: list[dict]) -> str:
    """The prompt section: test sources in full, then the build and CI facts."""
    if not entries:
        return ""
    lines = []
    for e in entries:
        lines.append(f"### {e['repo']} at {(e['ref'] or '?')[:7]}")
        if e["error"]:
            lines.append(f"COULD NOT CHECK: {e['error']}. Do not call any case covered by a "
                         "unit test, and make no claim about CI or what ships.")
            continue
        if e.get("platform") and e["platform"] != "unknown":
            app = e.get("app_version") or {}
            ver = (f"; an app build at this commit reports version {app['version']}"
                   + (f" ({app['build']})" if app.get("build") else "") + f", from {app['file']}"
                   if app.get("version") else "")
            lines.append(f"- BUILD/CI FACT: ships as a {e['platform']} "
                         f"{'app build' if e['platform'] in ('ios', 'android') else 'deployment'}; its merge "
                         f"commit is {(e['ref'] or '?')[:7]}{ver}.")
        if e.get("capabilities"):
            from .platform_capabilities import render_capabilities

            for line in render_capabilities(e["capabilities"]):
                lines.append(f"- PLATFORM FACT (rule N): {line}.")
        for f in (e["build"] or {}).get("findings") or []:
            lines.append(f"- BUILD/CI FACT: {f['finding']}")
        from .build_commands import render_command_facts

        for line in render_command_facts(e.get("commands")):
            lines.append(f"- COMMAND FACT (rule Y): {line}.")
        base = e.get("ticket_base")
        if base:
            lines.append(f"- TICKET BASE (rule T): {base['sha'][:7]} — the merge base of PR #{base['pr']}, this "
                         f"ticket's first PR in {e['repo']}. \"Before this change\" means the code at this commit; "
                         f"the '-' lines of that PR's diff are what it held. Never describe the old behaviour "
                         f"from a later commit of the same PRs.")
        else:
            lines.append(f"- TICKET BASE (rule T): unknown for {e['repo']} — any \"before this change\" claim "
                         f"must quote a '-' line from the first PR's diff, or be labelled unverified.")
        suites = (e["build"] or {}).get("suites") or {}
        for path, text in e["test_sources"].items():
            st = suites.get(path, {"status": "unknown", "why": "not checked"})
            cut = " (TRUNCATED — tests past this point were not read)" if path in e["truncated"] else ""
            lines.append(f"\n--- TEST FILE {path} — CI status: {st['status'].upper()} ({st['why']}){cut} ---")
            lines.append(text)
        if not e["test_sources"]:
            lines.append("- No test file for the changed code was found at this commit.")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Rendering for the CLI and the MCP server (the UI and Jira render in
# frontend/src/utils/markdown.js and TestPlanDisplay.jsx)
# ---------------------------------------------------------------------------

_GAP_LABEL = {"unmet": "Not met", "partial": "Partly met",
              "not_verifiable": "Cannot be confirmed from the code", "not_assessed": "Not assessed"}


def render_evidence_lines(plan: dict, markdown: bool = True) -> list[str]:
    """The top-of-plan block: deployment, Acceptance gaps, Build & CI, notes."""
    out: list[str] = []

    def head(md: str, text: str):
        out.extend([md if markdown else text, ""] if markdown else ["", text, "-" * 60, ""])

    # Rule Z: the build check and setup several cases share, written once.
    check = plan.get("build_check") or {}
    shared = [p for p in plan.get("shared_preconditions") or [] if isinstance(p, dict) and p.get("text")]
    if check.get("step") or shared:
        head("## ✅ Before Any Case (do these once)", "BEFORE ANY CASE (DO THESE ONCE)")
        if check.get("step"):
            out.append(f"- Build check — {check['step']}")
        out += [f"- {p.get('id')} — {p['text']}" for p in shared]
        out += ["", 'Cases refer to these as "Precondition: Build check passed" or "Precondition: <id> passed".', ""]
    ds = plan.get("deployment_status") or {}
    if ds.get("warnings"):
        head("## 🚫 Not Deployed" if ds.get("status") == "not_deployed" else "## 🚢 Deployment",
             "NOT DEPLOYED" if ds.get("status") == "not_deployed" else "DEPLOYMENT")
        out += [f"{'> ' if markdown else ''}⚠️ {w}" for w in ds["warnings"]] + [""]
    gaps = plan.get("acceptance_gaps") or []
    if gaps:
        head(f"## ❗ Acceptance Gaps ({len(gaps)})", f"ACCEPTANCE GAPS ({len(gaps)})")
        for g in gaps:
            out.append(f"- {_GAP_LABEL.get(g['status'], g['status'])} — {g['source']}: “{g['requirement']}”")
            if g.get("missing"):
                out.append(f"  - Missing: {g['missing']}")
            if g.get("evidence"):
                out.append(f"  - Code: {g['evidence']}")
        out.append("")
    facts = plan.get("build_and_ci") or []
    if facts:
        head("## 🏗️ Build & CI", "BUILD & CI")
        out += [f"- {f['finding']}" for f in facts] + [""]
    notes = plan.get("evidence_notes") or {}
    if notes.get("unused") or notes.get("disagreements"):
        head("## 📝 Testing Notes on the Ticket", "TESTING NOTES ON THE TICKET")
        out += [f"- ⚠️ Comment {n['id']} ({n['kind']}) was not used by any case." for n in notes.get("unused") or []]
        out += [f"- Plan departs from comment {d['comment_id']}: the note says {d['note_says']}; "
                f"the plan {d['plan_does']} — {d['why']}" for d in notes.get("disagreements") or []]
        out.append("")
    return out
