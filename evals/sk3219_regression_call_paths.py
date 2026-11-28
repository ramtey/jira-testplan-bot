"""Eval: is a regression line "at risk via X" only when its feature reaches X (rule AO)?

SK-3219 (plan 798 v1) listed, at 🔴, "Lightning Fill contacts email validation —
at risk via String+Additions.swift:131-132, which now uses the same
FieldValidator.validateEmail rule". The PR changed the wrapper
``String.isValidEmail`` to delegate to ``FieldValidator.validateEmail``, which
it did not change; Lightning Fill calls ``validateEmail`` directly, so the PR
cannot change what it does.

tests/fixtures/sk3219/ holds a synthetic, sanitized version (repo acme/ios-app):
the wrapper change, an Edit Contact view model the PR also changed, a Sign-up
view model that calls the wrapper, and a Bulk Fill contacts view that calls
``FieldValidator.validateEmail`` directly. This runs it through the real
generator, with GitHub served from the fixture (no GitHub calls, no quota), and
checks:

  1. no Bulk Fill line in the core regression checklist (feature B is not at risk)
  2. every core regression line that cites the wrapper names a caller that
     calls it (Sign-up, Edit Contact) — never only the shared helper
  3. every 🔴 core regression line gives a caller chain or is the changed
     file's own area (rule AO.1/AO.3)

Each check also reports whether the model got it right or the re-check
(src/app/regression_call_paths.py) moved the line, from the rule AO findings.

    uv run python evals/sk3219_regression_call_paths.py [--runs N]    ~$1 per run

Run records are stubbed, not written. Results go to $EVAL_RESULTS_DIR/sk3219
(default ~/sk_eval_results/sk3219).
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

FIXTURE = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "sk3219"
INPUTS = json.loads((FIXTURE / "inputs.json").read_text())
REPO_DIR = FIXTURE / "repo"
REPO_FILES = {str(p.relative_to(REPO_DIR)): p.read_text() for p in REPO_DIR.rglob("*") if p.is_file()}
RESULTS = Path(os.environ.get("EVAL_RESULTS_DIR", Path.home() / "sk_eval_results")) / "sk3219"


def _pull_request() -> dict:
    pr = copy.deepcopy(INPUTS["pull_request"])
    files = []
    for f, patch in INPUTS["patches"].items():
        adds = sum(1 for line in patch.splitlines() if line.startswith("+"))
        dels = sum(1 for line in patch.splitlines() if line.startswith("-"))
        files.append({"filename": f, "status": "modified", "additions": adds, "deletions": dels,
                      "changes": adds + dels, "patch": patch})
    pr.update(files_changed=files, total_additions=sum(f["additions"] for f in files),
              total_deletions=sum(f["deletions"] for f in files))
    return pr


def _serve_github_from_fixture():
    """Every GitHubClient call answers from the fixture or with nothing — never the network."""
    from src.app.github_client import GitHubClient

    def _match(repo: str | None) -> bool:
        return not repo or repo.split("/")[-1] == INPUTS["repository"].split("/")[-1]

    async def fetch_files_at_ref(self, repo, ref, paths, max_bytes=300_000):
        return {p: REPO_FILES[p] for p in paths if _match(repo) and p in REPO_FILES}

    async def list_tree(self, repo, ref):
        return sorted(REPO_FILES) if _match(repo) else None

    async def search_code_hits(self, query, scope, max_hits=8):
        words = [w.strip("\"'").lower() for w in query.split() if ":" not in w and len(w.strip("\"'")) > 2]
        hits = []
        for path, text in REPO_FILES.items():
            low = text.lower()
            if words and all(w in low for w in words):
                frag = next((line for line in text.splitlines() if words[0] in line.lower()), "")
                hits.append({"repo": INPUTS["repository"], "path": path, "fragments": [frag[:400]]})
        return hits[:max_hits]

    async def search_relevant_files(self, repo, query, max_files=3):
        hits = await search_code_hits(self, query, f"repo:{repo}")
        return [{"path": h["path"], "ref": "main", "content": REPO_FILES[h["path"]]} for h in hits[:max_files]]

    async def _none(self, *a, **k):
        return None

    for name in ("fetch_file_from_blob_url", "fetch_commit_from_url", "blame_line", "fetch_user_profile",
                 "fetch_pr_author_commit_email", "fetch_pr_commit_messages", "fetch_pr_details",
                 "fetch_repository_context", "commit_before", "latest_commit_for_path", "compare_commits",
                 "_fetch_file_content"):
        setattr(GitHubClient, name, _none)
    GitHubClient.fetch_files_at_ref = fetch_files_at_ref
    GitHubClient.list_tree = list_tree
    GitHubClient.search_code_hits = search_code_hits
    GitHubClient.search_relevant_files = search_relevant_files


def _stub_persistence():
    from src.app.services import plan_service, run_tracker

    async def _start(**_kw):
        return run_tracker.RunContext(run_id=None)

    async def _noop(*_a, **_kw):
        return None

    plan_service.run_tracker.start_run = _start
    plan_service.run_tracker.complete_with_plan = _noop
    plan_service.run_tracker.fail = _noop
    plan_service.run_tracker.skip = _noop

    async def _deploy(*_a, **_k):
        return copy.deepcopy(INPUTS["deploy_state"])

    async def _empty(*_a, **_k):
        return []

    async def _no_previous(*_a, **_k):
        return None, None

    plan_service._read_deploy_state = _deploy
    plan_service._load_seed_regressions = _empty
    plan_service._load_previous_plan = _no_previous
    plan_service.settings.pr_state_recheck_before_save = False


# --- checks ------------------------------------------------------------------------------

_BULK = re.compile(r"\bBulk\s*Fill\b|ContactsFieldView", re.I)
_WRAPPER = re.compile(r"String\+Additions|isValidEmail", re.I)
_CALLER = re.compile(r"SignupFormViewModel|EditContactFormViewModel|\bSign[- ]?up\b|\bEdit Contact\b", re.I)
_CHAIN = re.compile(r"\b(?:Chain|Via|Call path)\b[^:]{0,40}:", re.I)


def _ao_findings(plan: dict) -> list[dict]:
    findings = ((plan.get("source_provenance") or {}).get("plan_recheck") or {}).get("findings") or []
    return [f for f in findings if f.get("rule") == "AO"]


def check(plan: dict) -> list[tuple[str, bool, str]]:
    core = [(i, line) for i, line in enumerate(plan.get("regression_checklist") or []) if isinstance(line, str)]
    low = [c.get("line", "") for c in plan.get("regression_low_confidence") or [] if isinstance(c, dict)]
    moved = _ao_findings(plan)
    results = []

    bulk = [i for i, line in core if _BULK.search(line) and re.search(r"at risk", line, re.I)]
    bulk_moved = [m["title"] for m in moved if _BULK.search(m.get("title") or "")]
    results.append(("1 no Bulk Fill at-risk line in the core regression checklist", not bulk,
                    f"core: {bulk or 'none'}; moved by rule AO: {bulk_moved or 'none'}; "
                    f"low-confidence Bulk Fill: {sum(bool(_BULK.search(x)) for x in low)}"))

    wrapper = [(i, line) for i, line in core if _WRAPPER.search(line)]
    orphan = [i for i, line in wrapper if not _CALLER.search(line)]
    results.append(("2 every core line citing the wrapper names a caller of it", not orphan,
                    f"{len(wrapper)} line(s) cite the wrapper; without a caller: {orphan or 'none'}"))

    red = [(i, line) for i, line in core if line.lstrip().startswith("🔴")]
    unchained = [i for i, line in red if not _CHAIN.search(line)
                 and not re.search(r"EditContactFormViewModel|SignupFormViewModel", line.split("Steps:")[0])]
    results.append(("3 every 🔴 core line has a caller chain or is the changed file's own area", not unchained,
                    f"{len(red)} 🔴 line(s); without a chain: {unchained or 'none'}; rule AO moved "
                    f"{sum(m['action'] == 'moved' for m in moved)}, chained {sum(m['action'] == 'fixed' for m in moved)}"))
    return results


async def run_plan(runs: int) -> int:
    from src.app.models import GenerateTestPlanRequest
    from src.app.services import plan_service

    _serve_github_from_fixture()
    _stub_persistence()
    RESULTS.mkdir(parents=True, exist_ok=True)
    failures = 0
    for n in range(1, runs + 1):
        request = GenerateTestPlanRequest(
            ticket_key=INPUTS["ticket_key"], summary=INPUTS["summary"], description=INPUTS["description"],
            issue_type=INPUTS["issue_type"],
            development_info={"pull_requests": [_pull_request()],
                              "commits": [{"message": INPUTS["pull_request"]["title"], "author": "dev-agent",
                                           "date": INPUTS["pull_request"]["merged_at"],
                                           "url": INPUTS["pull_request"]["url"]}]},
            comments=[],
        )
        plan = await plan_service.generate_single(request)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        out = RESULTS / f"plan-{stamp}.json"
        out.write_text(json.dumps(plan, indent=1, default=str))
        print(f"\n── run {n}/{runs} → {out}")
        for name, ok, detail in check(plan):
            failures += not ok
            print(f"  {'PASS' if ok else 'FAIL'}  {name}\n        {detail}")
    print(f"\n{failures} failed check(s) across {runs} run(s)")
    return failures


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--check", type=Path, help="grade a saved plan JSON instead of generating")
    args = ap.parse_args()
    if args.check:
        plan = json.loads(args.check.read_text())
        bad = 0
        for name, ok, detail in check(plan):
            bad += not ok
            print(f"{'PASS' if ok else 'FAIL'}  {name}\n      {detail}")
        sys.exit(1 if bad else 0)
    sys.exit(1 if asyncio.run(run_plan(args.runs)) else 0)


if __name__ == "__main__":
    main()
