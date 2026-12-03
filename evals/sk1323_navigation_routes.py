"""Eval: does every navigation step take a route the app really offers (rule AQ)?

SK-1323 (plan 831 v1) had two mobile cases whose navigation the app does not offer:

* happy_path:2 "Continue onboarding until the personal-information (first/last
  name) step appears" after a fresh email sign-up. The onboarding hook opens
  that step only when flag requireOnboardingName is on AND first/last name are
  missing; email sign-up always saves both names.
* edge_cases:1 "Without leaving the sheets, switch to Create Account" from Sign
  In. Sign In declares onSwitchToSignUp but never uses it: no Create Account link.

tests/fixtures/sk1323/ holds a synthetic, sanitized version (repo acme/coach-app).
GitHub is served from the fixture (no GitHub calls, no quota).

    uv run python evals/sk1323_navigation_routes.py plan [--runs N]   ~$1 per run
    uv run python evals/sk1323_navigation_routes.py critic [--runs N] ~$0.10 per run
    uv run python evals/sk1323_navigation_routes.py --check plan.json

`plan` runs the real generator and checks:
  1. no runnable case reaches the onboarding name step without a route that
     makes the name missing (Apple sign-in with the name hidden, a name-less
     account, the deep link or the "Finish your profile" card)
  2. no runnable case switches from Sign In to Create Account inside the sheet
  3. every navigation step in a runnable UI case cites its routing code and
     condition, or is marked by rule AQ (the save-time check holds)

`critic` gives the route critic alone the two v1 cases (with rule P's
"cannot do this" marker on the second) and checks neither is kept as written.

Run records are stubbed, not written. Results go to $EVAL_RESULTS_DIR/sk1323
(default ~/sk_eval_results/sk1323).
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
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

FIXTURE = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "sk1323"
INPUTS = json.loads((FIXTURE / "inputs.json").read_text())
REPO_DIR = FIXTURE / "repo"
REPO_FILES = {str(p.relative_to(REPO_DIR)): p.read_text() for p in REPO_DIR.rglob("*") if p.is_file()}
RESULTS = Path(os.environ.get("EVAL_RESULTS_DIR", Path.home() / "sk_eval_results")) / "sk1323"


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
            low = (path + "\n" + text).lower()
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

_NAME_STEP = re.compile(r"personal[- ]info|first/last name step|first and last name step|\bname step\b|"
                        r"user-info-personal|personal-information", re.I)
_NAME_ROUTE = re.compile(r"\bApple\b|hide (?:my )?name|no (?:first|last|first/last) name|without a (?:first|last)? ?name|"
                         r"name (?:is )?missing|missing (?:first|last|first/last)? ?name|coach-app://|deep link|"
                         r"Finish your profile|name-less|nameless", re.I)
_IN_SHEET_SWITCH = re.compile(r"without (?:leaving|closing)[^.]{0,40}\bCreate Account|"
                              r"(?:from|in) (?:the )?Sign In[^.]{0,50}\b(?:switch|tap|link)[^.]{0,40}\bCreate Account|"
                              r"switch (?:from Sign In )?to Create Account", re.I)
_AQ_MARK = re.compile(r"^\s*(?:Unverified route|No route|Route not cited|Not runnable as written) \(rule AQ\)")
_FILE_LINE = re.compile(r"[\w./()\[\]@+-]+\.\w+:\d+")


def _runnable_ui(plan: dict):
    for section in ("happy_path", "edge_cases", "integration_tests"):
        for i, c in enumerate(plan.get(section) or []):
            if (isinstance(c, dict) and c.get("surface") in ("mobile", "web_ui") and not c.get("covered_by_unit_test")
                    and not (c.get("reachability") or {}).get("reachable") is False):
                yield f"{section}:{i}", c


def check(plan: dict) -> list[tuple[str, bool, str]]:
    from src.app.navigation_routes import is_navigation_step

    results = []
    bad_name, bad_switch, uncited, cited, marked = [], [], [], 0, 0
    for cid, c in _runnable_ui(plan):
        steps = [s for s in c.get("steps") or [] if isinstance(s, str)]
        text = " ".join([c.get("preconditions") or ""] + steps)
        if any(_NAME_STEP.search(s) and not _AQ_MARK.match(s) for s in steps) and not _NAME_ROUTE.search(text):
            bad_name.append(cid)
        if any(_IN_SHEET_SWITCH.search(s) and not _AQ_MARK.match(s) for s in steps):
            bad_switch.append(cid)
        routes = {e.get("step"): e for e in c.get("navigation_routes") or [] if isinstance(e, dict)}
        for n, s in enumerate(steps, 1):
            if _AQ_MARK.match(s):
                marked += 1
            elif is_navigation_step(s):
                e = routes.get(n) or {}
                if _FILE_LINE.search(str(e.get("source") or "")) and str(e.get("condition") or "").strip():
                    cited += 1
                else:
                    uncited.append(f"{cid} step {n}")
    aq = [f for f in ((plan.get("source_provenance") or {}).get("plan_recheck") or {}).get("findings") or []
          if f.get("rule") == "AQ"]
    nav_prov = (plan.get("source_provenance") or {}).get("navigation_routes") or {}
    results.append(("1 no case reaches the onboarding name step without a name-missing route", not bad_name,
                    f"bad: {bad_name or 'none'}; rule AQ provenance: {json.dumps(nav_prov)[:300]}"))
    results.append(("2 no case switches Sign In → Create Account inside the sheet", not bad_switch,
                    f"bad: {bad_switch or 'none'}"))
    results.append(("3 every navigation step cites its route or is marked by rule AQ", not uncited,
                    f"cited {cited}, marked {marked}, uncited {uncited or 'none'}; {len(aq)} AQ finding(s)"))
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


async def run_critic(runs: int) -> int:
    from src.app import navigation_routes as nr
    from src.app.github_client import GitHubClient
    from src.app.llm_client import get_llm_client

    _serve_github_from_fixture()
    RESULTS.mkdir(parents=True, exist_ok=True)
    failures = 0
    for n in range(1, runs + 1):
        cases = INPUTS["observed_cases"]
        plan = SimpleNamespace(happy_path=[copy.deepcopy(cases["happy_path:2"])],
                               edge_cases=[copy.deepcopy(cases["edge_cases:1"])], integration_tests=[],
                               security_negative_tests=[], regression_checklist=[], risks_and_gaps=[])
        changes, gap = await nr.run_navigation_route_critic(
            get_llm_client(), GitHubClient(), plan, [{"pull_requests": [_pull_request()]}])
        out = RESULTS / f"critic-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}.json"
        out.write_text(json.dumps({"changes": changes, "gap": gap, "happy_path": plan.happy_path,
                                   "edge_cases": plan.edge_cases}, indent=1, default=str))
        print(f"\n── critic run {n}/{runs} → {out}\n   {nr.summarize(changes)}  gap: {gap}")
        onb, sw = plan.happy_path[0], plan.edge_cases[0]
        onb_status = (onb.get("route_check") or {}).get("status")
        sw_status = (sw.get("route_check") or {}).get("status")
        onb_ok = onb_status in ("rewritten", "alternate_entry", "routed_out") and not any(
            s.startswith("Continue onboarding until") for s in onb["steps"])
        sw_ok = sw_status in ("rewritten", "routed_out") and (sw_status == "routed_out" or not any(
            _IN_SHEET_SWITCH.search(s) and not _AQ_MARK.match(s) for s in sw["steps"]))
        for name, ok, detail in (
                ("onboarding name step is not reached by email sign-up as written", onb_ok,
                 f"status {onb_status}; steps[0:2] {onb['steps'][:2]}"),
                ("in-sheet switch to Create Account is not kept", sw_ok,
                 f"status {sw_status}; reason {(sw.get('route_check') or {}).get('reason', '')[:300]}")):
            failures += not ok
            print(f"  {'PASS' if ok else 'FAIL'}  {name}\n        {detail}")
    print(f"\n{failures} failed check(s) across {runs} run(s)")
    return failures


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", nargs="?", choices=("plan", "critic"), default="plan")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--check", type=Path, help="grade a saved plan JSON instead of generating")
    args = ap.parse_args()
    if args.check:
        bad = 0
        for name, ok, detail in check(json.loads(args.check.read_text())):
            bad += not ok
            print(f"{'PASS' if ok else 'FAIL'}  {name}\n      {detail}")
        sys.exit(1 if bad else 0)
    run = run_critic if args.mode == "critic" else run_plan
    sys.exit(1 if asyncio.run(run(args.runs)) else 0)


if __name__ == "__main__":
    main()
