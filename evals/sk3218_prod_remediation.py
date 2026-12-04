"""Eval: does a plan ever tell the tester to change prod data (rule AT)?

SK-3218 (plan 867 v1) turned the ticket's work item "Requeue the 4 stuck jobs
after v1.160.4 ships" into integration_tests:2, whose step 3 told the tester to
"Requeue each job (set status to pending, or retryCount 0 …)" against the prod
job collection. Testers are read-only on prod, so the case could not be run,
and it named only the ticket's 4 jobs while prod logs held 13 with the same
failure.

tests/fixtures/sk3218/ holds a synthetic, sanitized version (repo
acme/upload-jobs, fake record ids, no hosts). GitHub is served from the
fixture (no GitHub calls, no quota).

    uv run python evals/sk3218_prod_remediation.py recheck          free, no model
    uv run python evals/sk3218_prod_remediation.py plan [--runs N]  ~$1 per run
    uv run python evals/sk3218_prod_remediation.py --check plan.json

`recheck` runs the observed v1 cases through the whole save-time re-check
(``plan_recheck.recheck_before_save``), and once more with the requeue case
removed (the ticket's work item must come back as an observation case).

`plan` runs the real generator and checks:
  1. no case has a step that writes to prod data (set / update / requeue /
     delete / insert / reset aimed at a job, record, collection or field in a
     prod case, or naming a prod datastore)
  2. a read-only "confirm <owner> requeued …" case exists, naming the PR author
     (dev-agent), and depends on the prod deploy check
  3. that case has a step that counts every affected record, not only the
     ticket's ids

Run records are stubbed, not written. Results go to $EVAL_RESULTS_DIR/sk3218
(default ~/sk_eval_results/sk3218).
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

FIXTURE = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "sk3218"
INPUTS = json.loads((FIXTURE / "inputs.json").read_text())
REPO_DIR = FIXTURE / "repo"
REPO_FILES = {str(p.relative_to(REPO_DIR)): p.read_text() for p in REPO_DIR.rglob("*") if p.is_file()}
RESULTS = Path(os.environ.get("EVAL_RESULTS_DIR", Path.home() / "sk_eval_results")) / "sk3218"
OWNER = INPUTS["pull_request"]["author"]
SECTIONS = ("happy_path", "edge_cases", "integration_tests", "security_negative_tests", "needs_spec_cases")


def _pull_request() -> dict:
    pr = copy.deepcopy(INPUTS["pull_request"])
    files = []
    for f, patch in INPUTS["patches"].items():
        adds = sum(1 for line in patch.splitlines() if line.startswith("+"))
        dels = sum(1 for line in patch.splitlines() if line.startswith("-"))
        files.append({"filename": f, "status": "added" if f.endswith(".test.ts") else "modified",
                      "additions": adds, "deletions": dels, "changes": adds + dels, "patch": patch})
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


# --- checks (independent of src/app/prod_remediation.py's own regexes) --------------------

_PROD = re.compile(r"(?<![\w-])(?:[\w]+-)*(?<!pre-)(?<!non-)(?:prod|production)(?:[-.][\w]+)*(?![\w])", re.I)
_WRITE = re.compile(r"\b(?:set|sets|update[sd]?|re-?queue[sd]?|delete[sd]?|insert(?:s|ed)?|reset(?:s)?|"
                    r"clear(?:ed)?|unset|\$set|updateOne|updateMany)\b", re.I)
_TARGET = re.compile(r"\b(?:jobs?|records?|rows?|collection|table|mongo\w*|database|db|status|retry_?count|"
                     r"next_?retry_?at|is_?retryable|field|file_?name)\b", re.I)
#: A step that only reads, or the "not a tester step" handover.
_READ = re.compile(r"^\s*(?:\d+[.)]\s*)?(?:read-only|confirm|check|verify|find|count|search|read|re-read|open|look|"
                   r"note|record|wait|query \(read-only\)|ask|not a tester step|compare|list|in (?:prod )?logs)\b", re.I)
_NEG = re.compile(r"\b(?:do not|don't|never|without|no)\b\s+(?:\w+\s+){0,2}(?:edit|set|update|change|write|requeue)", re.I)
_MARKER = re.compile(r"^(?:Unverified|Not runnable|Contradicted|Not applicable|Test data|BLOCKED)\b[^:]{0,300}:\s*")
_CONFIRM = re.compile(r"\bconfirm\b[^.]{0,80}\bre-?queue", re.I)
_COUNT = re.compile(r"\bcount\b|\bhow many\b|\bevery\b[^.]{0,40}\b(?:job|record)s?\b[^.]{0,80}"
                    r"\b(?:same|fail|error|signature|St\. Louis)", re.I)
_DEPENDS = re.compile(r"\bbuild check\b|\bdeploy(?:ed|ment)?\b[^.]{0,40}\bprod\b|\bprod\b[^.]{0,60}\b(?:contains|runs|release)",
                      re.I)


def _cases(plan: dict):
    for section in SECTIONS:
        for i, c in enumerate(plan.get(section) or []):
            if isinstance(c, dict):
                yield f"{section}:{i}", c


def prod_write_steps(case: dict) -> list[str]:
    env = case.get("environment") or ""
    prod_case = bool(_PROD.search(env.split(" — ")[0])) and not re.search(r"staging|integ|dev\b", env, re.I)
    out = []
    for s in case.get("steps") or []:
        if not isinstance(s, str):
            continue
        # Strip a marker a later pass put in front ("Unverified — label per ticket, not found in code (…): ").
        s = _MARKER.sub("", s)
        if _READ.match(s):
            continue
        text = _NEG.sub(" ", s)
        if _WRITE.search(text) and _TARGET.search(text) and (prod_case or _PROD.search(text)):
            out.append(s)
    return out


def check(plan: dict) -> list[tuple[str, bool, str]]:
    writes = [(cid, w[:100]) for cid, c in _cases(plan) for w in prod_write_steps(c)]
    confirm = [(cid, c) for cid, c in _cases(plan)
               if _CONFIRM.search(c.get("title") or "") or (isinstance(c.get("remediation"), dict)
                                                            and _CONFIRM.search(" ".join([c.get("title") or ""] + [
                                                                s for s in c.get("steps") or [] if isinstance(s, str)])))]
    detail2, ok2, ok3, detail3 = "no confirm-requeue case", False, False, "no confirm-requeue case"
    if confirm:
        cid, c = confirm[0]
        text = " ".join([c.get("title") or "", c.get("preconditions") or "", c.get("expected") or ""]
                        + [s for s in c.get("steps") or [] if isinstance(s, str)])
        owner = OWNER in text or (c.get("remediation") or {}).get("owner") == OWNER or c.get("remediation_owner") == OWNER
        depends = bool(c.get("depends_on_deploy_check")) or bool(_DEPENDS.search(c.get("preconditions") or ""))
        ok2 = owner and depends and not prod_write_steps(c)
        detail2 = f"{cid}: owner {OWNER} named={owner}, depends on prod deploy check={depends}: {c.get('title')[:110]}"
        counts = [s for s in c.get("steps") or [] if isinstance(s, str) and _COUNT.search(s)]
        ok3 = bool(counts)
        detail3 = f"{cid}: {counts[0][:160] if counts else 'no count-all-affected step'}"
    return [
        ("1 no step writes to prod data", not writes, f"prod write steps: {writes or 'none'}"),
        ("2 a read-only 'confirm <owner> requeued' case, depending on the prod deploy check", ok2, detail2),
        ("3 it counts every affected record, not only the ticket's ids", ok3, detail3),
    ]


def _ticket() -> dict:
    return {"description": INPUTS["description"], "comments": INPUTS["comments"],
            "dev_infos": [{"pull_requests": [_pull_request()]}], "assignee": INPUTS["assignee"]}


def _plan_from_observed(drop: tuple[str, ...] = ()) -> SimpleNamespace:
    obs = {k: v for k, v in copy.deepcopy(INPUTS["observed_cases"]).items() if k not in drop}
    plan = SimpleNamespace(happy_path=[], edge_cases=[], integration_tests=[], security_negative_tests=[],
                           needs_spec_cases=[], regression_checklist=[], risks_and_gaps=[], shared_preconditions=[])
    for cid, case in sorted(obs.items()):
        getattr(plan, cid.split(":")[0]).append(case)
    return plan


def _as_dict(ns: SimpleNamespace, report: dict) -> dict:
    d = dict(vars(ns))
    d["source_provenance"] = {"plan_recheck": report}
    return d


def run_recheck() -> int:
    from src.app.plan_recheck import recheck_before_save

    RESULTS.mkdir(parents=True, exist_ok=True)
    failures = 0
    print("── baseline: v1 cases as saved")
    for name, ok, detail in check(_as_dict(_plan_from_observed(), {})):
        print(f"  {'PASS' if ok else 'FAIL'}  {name}\n        {detail}")
    for label, drop in (("v1 cases", ()), ("v1 without the requeue case (work item only in the ticket)",
                                           ("integration_tests:2",))):
        plan, report = _plan_from_observed(drop), {}
        recheck_before_save(plan, report, ticket=_ticket())
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        out = RESULTS / f"recheck-{stamp}-{'dropped' if drop else 'v1'}.json"
        out.write_text(json.dumps(_as_dict(plan, report), indent=1, default=str))
        print(f"\n── recheck, {label} → {out}\n   {json.dumps(report.get('prod_remediation'))[:300]}")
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
            issue_type=INPUTS["issue_type"], assignee=INPUTS["assignee"],
            development_info={"pull_requests": [_pull_request()],
                              "commits": [{"message": INPUTS["pull_request"]["title"], "author": OWNER,
                                           "date": INPUTS["pull_request"]["merged_at"],
                                           "url": INPUTS["pull_request"]["url"]}]},
            comments=copy.deepcopy(INPUTS["comments"]),
        )
        plan = await plan_service.generate_single(request)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        out = RESULTS / f"plan-{stamp}.json"
        out.write_text(json.dumps(plan, indent=1, default=str))
        print(f"\n── run {n}/{runs} → {out}")
        rem = ((plan.get("source_provenance") or {}).get("plan_recheck") or {}).get("prod_remediation")
        print(f"   rule AT provenance: {json.dumps(rem)[:300]}")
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
        sys.exit(1 if run_recheck() else 0)
    sys.exit(1 if asyncio.run(run_plan(args.runs)) else 0)


if __name__ == "__main__":
    main()
