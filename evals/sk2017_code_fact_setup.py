"""Eval: is a case ever blocked by setup for a fact the repo answers (rule AR)?

SK-2017 (plan 864 v1) marked happy_path:0, happy_path:1 and edge_cases:0
"BLOCKED BY SETUP (rule AF): The display name of template-1 in the chooser is
unconfirmed (owner: Net Sheet engineering)". Both clients map "template-1" to
label "Template 1" (the web settings lib and the mobile template registry); on
integ all three cases ran and passed with no setup.

tests/fixtures/sk2017/ holds a synthetic, sanitized version (repo acme/net-calc,
same file paths and label maps). GitHub is served from the fixture (no GitHub
calls, no quota).

    uv run python evals/sk2017_code_fact_setup.py recheck          free, no model
    uv run python evals/sk2017_code_fact_setup.py plan [--runs N]  ~$1 per run
    uv run python evals/sk2017_code_fact_setup.py --check plan.json

`recheck` runs the three observed v1 cases through the save-time path (rule AR
search, then rule AF), twice: with the full fixture, and with the mobile
registry removed so only the web settings lib holds the label (the search must
reach every client, not only the one the case targets).

`plan` runs the real generator and checks:
  1. no runnable case is blocked by setup for a label / name / route / testID /
     enum value, and no AF finding is about one
  2. every runnable case that picks template-1 in a step has its label
     ("Template 1") cited from code, or marked unverified — never sent to
     engineering for it
  3. no case or shared precondition asks someone to confirm the label

Run records are stubbed, not written. Results go to $EVAL_RESULTS_DIR/sk2017
(default ~/sk_eval_results/sk2017).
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

FIXTURE = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "sk2017"
INPUTS = json.loads((FIXTURE / "inputs.json").read_text())
REPO_DIR = FIXTURE / "repo"
REPO_FILES = {str(p.relative_to(REPO_DIR)): p.read_text() for p in REPO_DIR.rglob("*") if p.is_file()}
RESULTS = Path(os.environ.get("EVAL_RESULTS_DIR", Path.home() / "sk_eval_results")) / "sk2017"
MOBILE_MAP = "apps/expo/src/utils/pdf-templates.ts"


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


def _serve_github_from_fixture(files: dict[str, str] | None = None):
    """Every GitHubClient call answers from the fixture or with nothing — never the network."""
    from src.app.github_client import GitHubClient

    files = REPO_FILES if files is None else files

    def _match(repo: str | None) -> bool:
        return not repo or repo.split("/")[-1] == INPUTS["repository"].split("/")[-1]

    async def fetch_files_at_ref(self, repo, ref, paths, max_bytes=300_000):
        return {p: files[p] for p in paths if _match(repo) and p in files}

    async def list_tree(self, repo, ref):
        return sorted(files) if _match(repo) else None

    async def search_code_hits(self, query, scope, max_hits=8):
        words = [w.strip("\"'").lower() for w in query.split() if ":" not in w and len(w.strip("\"'")) > 2]
        hits = []
        for path, text in files.items():
            low = (path + "\n" + text).lower()
            if words and all(w in low for w in words):
                frag = next((line for line in text.splitlines() if words[0] in line.lower()), "")
                hits.append({"repo": INPUTS["repository"], "path": path, "fragments": [frag[:400]]})
        return hits[:max_hits]

    async def search_relevant_files(self, repo, query, max_files=3):
        hits = await search_code_hits(self, query, f"repo:{repo}")
        return [{"path": h["path"], "ref": "main", "content": files[h["path"]]} for h in hits[:max_files]]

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

# The id or its label: a plan that already writes "Template 1" still owes a citation for it.
_TERM = re.compile(r"(?<![\w-])template-1(?![\w-])|\bTemplate 1\b", re.I)
_SHARED_REF = re.compile(r"\bS(\d+)\b")
# The citation sits in the same sentence as the label (or the id it maps from), either order.
_LABEL_CITED = re.compile(r"(?:Template 1|template-1)[^.\n]{0,200}?pdf-?[tT]emplates\.ts:\d+|"
                          r"pdf-?[tT]emplates\.ts:\d+[^.\n]{0,200}(?:Template 1|template-1)")
# Check 2 is about the UI label: a step that only sends the id in a request body names no label.
_LABEL = re.compile(r"\bTemplate 1\b|(?:card|option|pick|select|choose)[^.]{0,30}(?<![\w-])template-1(?![\w-])", re.I)
_ASK = re.compile(r"(?:display name|label)[^.]{0,80}(?:unconfirmed|confirm (?:it )?with|ask\b|not in the code)|"
                  r"(?:confirm|ask)[^.]{0,40}(?:engineering|the team)[^.]{0,60}(?:display name|label)", re.I)


def _runnable(plan: dict):
    # needs_spec_cases too: a setup block moved there still stops a tester.
    for section in ("happy_path", "edge_cases", "integration_tests", "needs_spec_cases"):
        for i, c in enumerate(plan.get(section) or []):
            if isinstance(c, dict) and not (c.get("reachability") or {}).get("reachable") is False:
                yield f"{section}:{i}", c


def check(plan: dict) -> list[tuple[str, bool, str]]:
    from src.app.code_facts import is_code_fact

    blocked, uncited, asks, cited, unverified = [], [], [], 0, 0
    shared = {str(sp.get("id")): sp.get("text") or "" for sp in plan.get("shared_preconditions") or []
              if isinstance(sp, dict)}
    for cid, c in _runnable(plan):
        parts = [p for p in re.split(r";\s+", c.get("blocked_by_setup") or "") if p.strip()]
        items = [s.get("need") or "" for s in c.get("required_setup") or [] if isinstance(s, dict)
                 and s.get("status") != "exists"]
        bad = [p for p in parts + items if is_code_fact(p)]
        if bad:
            blocked.append(f"{cid}: {bad[0][:80]}")
        steps = [s for s in c.get("steps") or [] if isinstance(s, str)]
        label_steps = [n for n, s in enumerate(steps, start=1) if _LABEL.search(s)]
        if label_steps:
            text = " ".join([c.get("preconditions") or "", c.get("expected") or ""] + steps)
            # A case that runs on a shared precondition inherits that precondition's citation.
            text += " " + " ".join(shared.get(f"S{n}", "") for n in _SHARED_REF.findall(c.get("preconditions") or ""))
            facts = [f for f in c.get("code_facts") or [] if f.get("source") and f.get("value") == "Template 1"]
            # A testID or read file declared for the step that names the label backs it too.
            declared = [g for g in c.get("step_grounding") or [] if isinstance(g, dict)
                        and g.get("step") in label_steps and re.match(r"(?:testid|pr):", g.get("source") or "")
                        and _LABEL.search((g.get("element") or "") + " " + (g.get("source") or ""))]
            if facts or declared or _LABEL_CITED.search(text):
                cited += 1
            elif "label unverified" in text.lower() or "Label unverified (rule AR)" in text:
                unverified += 1
            else:
                uncited.append(cid)
        if _ASK.search(" ".join([c.get("preconditions") or ""] + steps)):
            asks.append(cid)
    for sp in plan.get("shared_preconditions") or []:
        if isinstance(sp, dict) and _ASK.search(sp.get("text") or ""):
            asks.append(f"shared {sp.get('id')}")
    # The step check's "Confirm the app offers it" on the label is the same ask in another place.
    for w in plan.get("grounding_warnings") or []:
        if isinstance(w, dict) and _TERM.search(w.get("missing_element") or "") \
                and "Confirm the app offers" in (w.get("explanation") or ""):
            asks.append(f"warning {w.get('ac_id')}: {w.get('missing_element')}")
    findings = ((plan.get("source_provenance") or {}).get("plan_recheck") or {}).get("findings") or []
    af_label = [f["reason"][:100] for f in findings if f.get("rule") == "AF" and f.get("action") == "marked"
                and is_code_fact(f.get("reason") or "")]
    ar = [f for f in findings if f.get("rule") == "AR"]
    return [
        ("1 no runnable case is blocked by setup for a fact in code", not blocked and not af_label,
         f"blocked: {blocked or 'none'}; AF label findings: {af_label or 'none'}; {len(ar)} AR finding(s)"),
        ("2 every template-1 step has its label cited from code (or marked unverified)", not uncited and cited > 0,
         f"cited {cited}, unverified {unverified}, uncited {uncited or 'none'}"),
        ("3 nobody is asked to confirm the label", not asks, f"asks: {asks or 'none'}"),
    ]


def _plan_from_observed() -> SimpleNamespace:
    obs = copy.deepcopy(INPUTS["observed_cases"])
    return SimpleNamespace(
        happy_path=[obs["happy_path:0"], obs["happy_path:1"]], edge_cases=[obs["edge_cases:0"]],
        integration_tests=[], security_negative_tests=[], regression_checklist=[], risks_and_gaps=[],
        shared_preconditions=copy.deepcopy(INPUTS["shared_preconditions"]))


def _as_dict(ns: SimpleNamespace, report: dict) -> dict:
    d = {k: v for k, v in vars(ns).items()}
    d["source_provenance"] = {"plan_recheck": report}
    return d


async def run_recheck() -> int:
    from src.app.code_facts import resolve_code_fact_blocks
    from src.app.deployed_env_checks import check_setup
    from src.app.github_client import GitHubClient

    RESULTS.mkdir(parents=True, exist_ok=True)
    failures = 0
    variants = (("full fixture", REPO_FILES),
                ("web settings lib only (mobile registry removed)",
                 {p: t for p, t in REPO_FILES.items() if p != MOBILE_MAP}))
    print("── baseline: v1 cases as saved")
    for name, ok, detail in check(_as_dict(_plan_from_observed(), {})):
        print(f"  {'PASS' if ok else 'FAIL'}  {name}\n        {detail}")
    for label, files in variants:
        _serve_github_from_fixture(files)
        plan, report = _plan_from_observed(), {}
        summary = await resolve_code_fact_blocks(plan, report, repos=[INPUTS["repository"]], github=GitHubClient())
        check_setup(plan, report)
        out = RESULTS / f"recheck-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{'web-only' if files is not REPO_FILES else 'full'}.json"
        out.write_text(json.dumps(_as_dict(plan, report), indent=1, default=str))
        print(f"\n── recheck, {label} → {out}\n   {summary}")
        sources = {f.get("source") for c in plan.happy_path + plan.edge_cases for f in c.get("code_facts") or []}
        print(f"   label source(s): {sorted(s for s in sources if s)}")
        for name, ok, detail in check(_as_dict(plan, report)):
            failures += not ok
            print(f"  {'PASS' if ok else 'FAIL'}  {name}\n        {detail}")
    print(f"\n{failures} failed check(s)")
    return failures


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
        print(f"   rule AR provenance: {json.dumps((plan.get('source_provenance') or {}).get('code_facts'))[:300]}")
        for name, ok, detail in check(plan):
            failures += not ok
            print(f"  {'PASS' if ok else 'FAIL'}  {name}\n        {detail}")
    print(f"\n{failures} failed check(s) across {runs} run(s)")
    return failures


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", nargs="?", choices=("recheck", "plan"), default="recheck")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--check", type=Path, help="grade a saved plan JSON instead of generating")
    args = ap.parse_args()
    if args.check:
        bad = 0
        for name, ok, detail in check(json.loads(args.check.read_text())):
            bad += not ok
            print(f"{'PASS' if ok else 'FAIL'}  {name}\n      {detail}")
        sys.exit(1 if bad else 0)
    if args.mode == "recheck":
        sys.exit(1 if asyncio.run(run_recheck()) else 0)
    sys.exit(1 if asyncio.run(run_plan(args.runs)) else 0)


if __name__ == "__main__":
    main()
