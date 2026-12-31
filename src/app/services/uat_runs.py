"""Runs of a ticket's live plan by an unattended runner, and the results they record.

A run is pinned to the plan that is live in the tracker when it starts, split
into legs (one per runner profile its cases need), and closed by `finalize`,
which gives every case a result or a reason. The runner itself reaches this
module only through the HTTP routes in ``uat_routes`` — via the MCP server in
``src/uat_mcp`` — and never writes to the tracker.

Runner profiles are local configuration (``UAT_RUNNER_PROFILES_FILE``), keyed
by profile name::

    {"mobile": {"repos": ["acme/mobile-app"], "surfaces": ["mobile"],
                "agent": "qa-runner", "cwd": "/abs/path/to/mobile-app",
                "settings": "/abs/path/to/allowlist.json",
                "context": {"simulator_udid": "..."},
                "http_allowed_hosts": ["api.integ.example.com"],
                "http_allowed_methods": ["GET", "HEAD"]}}

``http_allowed_methods`` is optional; unset means any method. A read-only
profile lists GET and HEAD, and ``http_request`` refuses anything else before
sending it.

A case's ``surface`` decides which profile runs it; the repos it exercises
(``build_targets.targets_for_case``) decide whether it can run yet.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import uuid
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo.errors import DuplicateKeyError

from .. import backend_check
from ..build_targets import build_targets, targets_for_case
from ..config import settings
from ..db.base import utcnow
from ..db.models.case_result import CaseResult
from ..db.models.uat_run import NOT_RUN_CODES, RERUNNABLE_CODES, UatRun
from ..db.mongo import next_id
from ..jira_client import JiraClient
from ..repositories.uat_run_repository import RunRefused
from ..repositories import (
    case_result_repository, plan_repository, ticket_lease_repository, uat_run_repository,
)
from . import progress_key as progress_key_service
from . import live_plan, related_tickets

logger = logging.getLogger(__name__)

QUEUE_CLAIMS = "uat_queue_claims"
QUEUE_LEASE_SECONDS = 180
QUEUE_WORK_TIMEOUT_SECONDS = 120

EVIDENCE_KINDS = frozenset({"assertion", "screenshot", "video_ts", "unit_test", "http", "log",
                            backend_check.EVIDENCE_KIND})


# ---------------------------------------------------------------------------
# Runner profiles
# ---------------------------------------------------------------------------


def load_profiles(path: str | None = None) -> dict[str, dict]:
    """The runner profiles, or {} when none are configured.

    A file that exists but cannot be read is an error, not "no profiles":
    every case would otherwise be reported ``no_runner_profile`` for a typo.
    """
    raw = path if path is not None else settings.uat_runner_profiles_file
    if not raw:
        return {}
    p = Path(os.path.expanduser(raw))
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError) as e:
        raise RunRefused("profiles_unreadable", f"{p} could not be read: {e}", status=500)
    if not isinstance(data, dict):
        raise RunRefused("profiles_unreadable", f"{p} must hold a JSON object", status=500)
    return {name: prof for name, prof in data.items() if isinstance(prof, dict)}


def env_labels(test_env: str | None) -> list[str]:
    """The run's environment names in order: its own, else UAT_TEST_ENV."""
    raw = test_env if test_env and test_env.strip() else (settings.uat_test_env or "")
    return [e.strip() for e in raw.split(",") if e.strip()]


def profile_for_env(profile: dict, test_env: str | None) -> dict:
    """``profile`` as it runs in the run's environment.

    A profile may hold per-environment overrides::

        "envs": {"staging": {"http_allowed_hosts": ["mcp-staging.example.com"],
                             "context": {"mcp_connector": "...staging..."}}}

    A key matches when it is one of the run's environment names, else when it
    is in the same family (``staging`` for ``staging-west``). Its keys replace
    the profile's, except ``context``, which is merged (the override wins).
    With no run environment (UAT_TEST_ENV) or no matching key the profile is
    used as written, so integ runs never change (n43). ``envs`` itself is
    never handed on.
    """
    from ..deploy_check import env_family

    base = {k: v for k, v in profile.items() if k != "envs"}
    envs = profile.get("envs")
    if not test_env or not isinstance(envs, dict):
        return base
    labels = env_labels(test_env)
    fams = [env_family(e) for e in labels]
    key = next((k for k in labels if isinstance(envs.get(k), dict)), None)
    if key is None:
        key = next((k for k, v in envs.items()
                    if isinstance(v, dict) and env_family(k) and env_family(k) in fams), None)
    if key is None:
        return base
    over = envs[key]
    out = {**base, **{k: v for k, v in over.items() if k != "context"}}
    if isinstance(over.get("context"), dict):
        out["context"] = {**(base.get("context") or {}), **over["context"]}
    return out


def profile_env_problem(name: str, profile: dict, test_env: str | None) -> str | None:
    """Why `profile` cannot run a leg in the run's environment, or None.

    A run on another environment family than UAT_TEST_ENV's needs an ``envs``
    override for it: the profile's own hosts, logins and app are the default
    environment's, so running it as written would test the wrong one.
    """
    from ..deploy_check import env_family, families_for

    envs = profile.get("envs")
    if envs is not None:
        if not isinstance(envs, dict) or not all(isinstance(v, dict) for v in envs.values()):
            return f"profile {name}: envs must map an environment name to an object of overrides"
        bad = [k for k in envs if env_family(k) is None]
        if bad:
            return f"profile {name}: envs key {', '.join(bad)} is not an integ, staging or prod name"
    if not test_env:
        return None
    if set(families_for("uat", env_labels(test_env))) == set(families_for("uat", env_labels(None))):
        return None
    if profile_for_env(profile, test_env) != {k: v for k, v in profile.items() if k != "envs"}:
        return None
    return (f"profile {name} has no envs override for {test_env}; as written it tests "
            f"{settings.uat_test_env or 'integ'} (add envs.{env_labels(test_env)[0]} with that "
            "environment's hosts)")


def _profile_for(case: dict, repos: list[str], profiles: dict[str, dict]) -> str | None:
    """The profile that runs `case`: it covers the case's surface and, when the
    case exercises repos, the first of them (the one its surface runs on)."""
    surface = case.get("surface") or ""
    if not surface:
        # Regression items are bare strings with no surface: whoever covers the
        # repo runs them, when exactly one profile does.
        covering = [n for n, p in profiles.items() if repos and repos[0] in (p.get("repos") or [])]
        return covering[0] if len(covering) == 1 else None
    on_surface = [n for n, p in profiles.items() if surface in (p.get("surfaces") or [])]
    if repos:
        for name in on_surface:
            if repos[0] in (profiles[name].get("repos") or []):
                return name
        for name in on_surface:
            if set(repos) & set(profiles[name].get("repos") or []):
                return name
        return None
    # No repo to go by (a plan written from the spec alone): only an
    # unambiguous surface match is used, never a guess between two.
    return on_surface[0] if len(on_surface) == 1 else None


# ---------------------------------------------------------------------------
# Builds
# ---------------------------------------------------------------------------


def _build_for(target: dict, prs: list[dict], test_env: str | None = None) -> dict:
    """Whether `target`'s change is in the build the runner will test.

    One of: included, not_included, unverifiable (a source exists and could not
    be read), unverified (no source configured, or none for UAT_TEST_ENV: the runner's UI gate is the only
    check), pr_not_merged.

    Plus, for integ (n30): ``build_line``, the branch line each integ copy's
    tag names, and ``wrong_build``, the warning for each copy on a line QA
    does not test on (``build_line.check``). The status is left as read: a
    reskin build can contain the fix and still not be the build to test.
    """
    out = _build_status(target, prs, test_env)
    if out["status"] == "pr_not_merged":
        return out
    from .. import build_line
    from ..deploy_check import families_for

    if "integ" not in families_for("uat", env_labels(test_env)):
        return out
    copies = [d for d in target.get("deploy") or [] if d.get("ships") is not False]
    checks = build_line.for_target(target, copies)
    if checks:
        out["build_line"] = [{k: c[k] for k in ("env", "tag", "line", "state")} for c in checks]
        out["wrong_build"] = build_line.wrong(checks)
    return out


def _build_status(target: dict, prs: list[dict], test_env: str | None = None) -> dict:
    repo = target["repo"]
    gate = (target.get("gate") or {}).get("prs")
    # Only the PRs that are this ticket's change (build_targets.gate_prs): an
    # open PR for another ticket that merged this one's branch is linked here
    # too, and once said "not merged" about SK-3235's merged fix.
    repo_prs = gate if gate is not None else [p for p in prs if p.get("repository") == repo]
    open_prs = [p for p in repo_prs if (p.get("status") or "").upper() == "OPEN"]
    out = {"repo": repo, "merge_commit": target.get("commit"), "platform": target.get("platform"),
           "pr_numbers": [p.get("number") for p in repo_prs if p.get("number")],
           "status": "unverified", "source": "unverified", "env": None,
           "deployed_commit": None, "detail": None, "checked_at": utcnow().isoformat()}
    # An open PR older than the ticket's newest merged PR is superseded
    # (build_targets): mentioned, never "not merged" (SK-2321's #1467).
    superseded = {p.get("number"): p.get("note_reason") or "superseded"
                  for p in (target.get("gate") or {}).get("superseded") or [] if p}
    still_open = [p for p in open_prs if p.get("number") not in superseded]
    if still_open:
        nums = ", ".join(f"#{p.get('number')}" for p in still_open)
        return {**out, "status": "pr_not_merged", "detail": f"{repo} {nums} not merged"}
    if open_prs:
        out["open_prs"] = f"{repo} " + "; ".join(
            f"#{p.get('number')} still open (not merged; {superseded[p.get('number')]})"
            for p in open_prs)
    deploys = target.get("deploy") or []
    if not deploys:
        return {**out, "detail": "no deploy-state source configured; the UI gate is the only check"}
    # Repos name the same environment differently (integ, integ-west), so the
    # setting is an ordered list and each repo uses the first name it has.
    # A label may carry the image it is (``integ-west (agent-coach-api)``) or
    # its cluster (``integ.integ-west``); with no exact name, any copy in the
    # same environment family is the environment under test (h4: agent-coach
    # and broker-wrapped had integ copies the exact match never saw).
    from ..deploy_check import env_family

    wanted = env_labels(test_env)
    setting = (f"the run's environment {test_env}" if test_env and test_env.strip()
               else f"UAT_TEST_ENV={settings.uat_test_env}")
    have = {d.get("env") for d in deploys}
    env = next((e for e in wanted if any(_env_base(d.get("env")) == e for d in deploys)), None)
    if env is not None:
        chosen = [d for d in deploys if _env_base(d.get("env")) == env]
    elif wanted:
        fams = {env_family(e) for e in wanted} - {None}
        chosen = [d for d in deploys if env_family(d.get("env")) in fams]
    else:
        chosen = deploys
    if not chosen:
        # No source for the environment under test is the same as no source at
        # all: the runner's UI gate is the only check. Blocking here stopped
        # SK-3071, SK-3127, SK-3210 and SK-3211 before any runner started,
        # because their repos only have staging/prod sources.
        envs = ", ".join(sorted(str(e) for e in have))
        return {**out, "detail": f"{repo} has no deploy-state source for {setting} "
                                 f"(has: {envs}); the UI gate is the only check"}
    if gate is not None and not gate:
        return _no_own_change(out, target, chosen)
    if len(chosen) > 1 and not wanted:
        envs = ", ".join(sorted(str(d.get("env")) for d in chosen))
        return {**out, "status": "unverifiable", "source": "deploy_state",
                "detail": f"UAT_TEST_ENV is not set and {repo} deploys to {envs}"}
    if len(chosen) > 1:
        return _build_from_copies(out, chosen)
    d = chosen[0]
    out.update(source="deploy_state", env=d.get("env"), deployed_commit=d.get("deployed_commit"))
    if d.get("error") or d.get("included") is None:
        return {**out, "status": "unverifiable",
                "detail": d.get("error") or d.get("detail") or _NOTHING_COMPARED}
    if d.get("included"):
        # A cherry-picked fix says how it was found.
        return {**out, "status": "included", "detail": d.get("detail")}
    why = f" ({d['detail']})" if d.get("detail") else ""
    return {**out, "status": "not_included",
            "detail": f"{d.get('env')} runs {d.get('tag') or d.get('deployed_commit')}, "
                      f"which does not contain {(out['merge_commit'] or '')[:7]}{why}"}


#: The fallback when a copy's answer is unknown and no reason was recorded.
#: Every compare that runs and cannot decide records its own detail, so this
#: only means no PR of this ticket was compared. It used to read "comparison
#: failed" (p3), naming a GitHub call that never happened.
_NOTHING_COMPARED = "no PR of this ticket was compared with this build"


def _no_own_change(out: dict, target: dict, chosen: list[dict]) -> dict:
    """Every PR linked in this repo is another ticket's (``build_targets.gate_prs``
    sets them all aside), so no commit of this ticket's change exists and
    nothing was compared. The cases run, and the runner's UI gate is the only
    check, as with no deploy source. The sign-off check says the same
    (``deploy_check``: "no linked PR is this ticket's change").

    p3 (2026-12-22): seven skyslope-mcp verification tickets whose work merged
    under SK-3021 / SK-2963 (SK-3479 run 284 among them) reached the
    "comparison failed" fallback, a compare that never ran, and 61 cases were
    held as blocked_environment. What the same deploy read says about the other
    ticket's PRs is added as a note. It never decides this ticket's build.
    """
    from ..build_targets import foreign_title_keys

    g = target.get("gate") or {}
    aside = [p for p in g.get("set_aside") or [] if p]
    keys = g.get("keys") or []
    owners = sorted({k for p in aside for k in foreign_title_keys(p.get("title"), keys)})
    whose = f"{'/'.join(owners)}'s" if owners else "another ticket's"
    this = "/".join(keys) or "this ticket"
    copies = [d for d in chosen if d.get("ships") is not False] or chosen
    where = ", ".join(f"{d.get('env')} ({d.get('tag') or d.get('deployed_commit') or 'unread'})"
                      for d in copies)
    nums = ", ".join(f"#{p.get('number')}" for p in aside)
    detail = (f"no PR linked in {out['repo']} is {this}'s change"
              + (f" ({nums}: {whose})" if nums else "")
              + f", so there is no commit of it to compare with {where}; "
                "the cases run and the runner's UI gate is the only check")
    notes = []
    for d in copies:
        if d.get("error"):
            notes.append(f"{d.get('env')} could not be read: {d['error']}")
            continue
        seen = d.get("set_aside_prs") or []
        has = [f"#{p['number']}" for p in seen if p.get("included") is True]
        lacks = [f"#{p['number']}" for p in seen if p.get("included") is False]
        unread = [f"#{p['number']}" + (f" ({p['detail']})" if p.get("detail") else "")
                  for p in seen if p.get("included") is None]
        parts = ([f"contains {', '.join(has)}"] if has else []) + \
                ([f"does not contain {', '.join(lacks)}"] if lacks else []) + \
                ([f"could not tell for {', '.join(unread)}"] if unread else [])
        if parts:
            notes.append(f"{d.get('env')} {'; '.join(parts)}")
    if notes:
        detail += f". For reference only, {whose} PRs: " + "; ".join(notes)
    out.update(source="no_ticket_commit", env=", ".join(str(d.get("env")) for d in copies),
               deployed_commit=", ".join(sorted({str(d.get("deployed_commit")) for d in copies
                                                 if d.get("deployed_commit")})) or None)
    return {**out, "status": "unverified", "detail": detail}


def _env_base(label: str | None) -> str:
    """``integ-west`` for ``integ-west (agent-coach-api)``."""
    return re.sub(r"\s*\(.*\)\s*$", "", str(label or "")).strip()


def _build_from_copies(out: dict, chosen: list[dict]) -> dict:
    """Several copies in the environment under test (a monorepo's images, or
    one per cluster): the same rule as the sign-off deploy check. Copies that
    do not ship the change are left out; any copy without the fix is
    ``not_included``, any unreadable one ``unverifiable``."""
    copies = [d for d in chosen if d.get("ships") is not False] or chosen
    labels = ", ".join(sorted(str(d.get("env")) for d in copies))
    out.update(source="deploy_state", env=labels,
               deployed_commit=", ".join(sorted({str(d.get("deployed_commit")) for d in copies
                                                 if d.get("deployed_commit")})) or None)
    missing = [d for d in copies if not d.get("error") and d.get("included") is False]
    unknown = [d for d in copies if d.get("error") or d.get("included") is None]
    if missing:
        where = "; ".join(f"{d.get('env')} runs {d.get('tag') or d.get('deployed_commit')}" for d in missing)
        return {**out, "status": "not_included",
                "detail": f"{where}, which does not contain {(out['merge_commit'] or '')[:7]}"}
    if unknown:
        why = "; ".join(f"{d.get('env')}: {d.get('error') or d.get('detail') or _NOTHING_COMPARED}"
                        for d in unknown)
        return {**out, "status": "unverifiable", "detail": why}
    notes = "; ".join(d["detail"] for d in copies if d.get("detail"))
    return {**out, "status": "included", "detail": notes or None}


async def read_ticket_builds(ticket_key: str, *, jira: JiraClient | None = None,
                             test_env: str | None = None) -> dict:
    """The ticket's PRs, build targets and per-repo build answer, read now.

    ``test_env`` (a run's own environment) picks which deployment each build
    answer is read from; None means UAT_TEST_ENV.

    Raises the Jira error family when the ticket cannot be read: without its PRs
    no case can be routed, so the caller refuses the run rather than guessing.
    """
    from . import plan_service

    issue = await (jira or JiraClient()).get_issue(ticket_key)
    dev = plan_service.development_info_to_dict(issue.development_info) or {}
    prs = [p for p in dev.get("pull_requests") or [] if isinstance(p, dict)]
    prs = [p for p in prs if (p.get("status") or "").upper() != "DECLINED"]
    # Which PRs are this ticket's change (tagged with its key), before
    # anything is read at their commits: the dev panel also lists PRs of
    # other tickets that merged this one's branch.
    await plan_service._annotate_ticket_match({"pull_requests": prs}, [ticket_key.upper()])
    deployments = await plan_service._discover_deployments(dev)
    deploy_state = await plan_service._read_deploy_state(dev, deployments)
    targets = build_targets(prs, None, deploy_state,
                            deployments.get("deployments_repos") or settings.deployments_repos)
    # Which part of each change is a mobile app (SK-3488): the sign-off
    # deploy check notes a mobile-only change instead of reading a deploy.
    from .. import mobile_build

    await mobile_build.annotate_mobile_apps(targets)
    # Why a repo may show no deploy entry although it has a source: discovery
    # could not read a deployments repo, or the read itself failed (the reader
    # returns [] then). Said, so "no source" is never read as "nothing to check".
    deploy_errors = list(deployments.get("errors") or [])
    sources = {**(deployments.get("deploy_sources") or {}), **settings.deploy_state_sources}
    read_repos = {d.get("repo") for d in deploy_state}
    for repo in sorted({p.get("repository") for p in prs if p.get("repository") in sources}):
        if repo not in read_repos:
            deploy_errors.append(f"the deploy state of {repo} could not be read")
    return {
        "deploy_errors": deploy_errors,
        "issue_type": issue.issue_type,
        "summary": getattr(issue, "summary", None),
        "status": issue.status,
        "dev_status_unavailable": bool(getattr(issue, "dev_status_unavailable", False)),
        "targets": targets,
        "builds": [_build_for(t, prs, test_env) for t in targets],
        "pr_count": len(prs),
    }


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------


def route_cases(cases: list[dict], targets: list[dict], builds: list[dict],
                profiles: dict[str, dict],
                mobile_builds: dict[tuple[str, str], dict] | None = None) -> dict[str, dict]:
    """``{case_id: {"leg", "repos", "not_run"}}`` for every non-optional case.

    ``leg`` is None exactly when ``not_run`` says why the case will not run in
    this run. Optional cases (already unit-tested) are left out: they are not
    part of the checklist a run is reviewed against.

    A mobile case on a repo whose build answer is not the app's own (a
    monorepo's web deploy, n47) takes its answer from ``mobile_builds``
    (``mobile_build.check_profiles``), never from the repo's deploy: anything
    but "included" is Not Run ``wrong_build``, and a pair nobody checked is
    treated as unverified. Such a case carries ``builds`` with that answer.
    """
    from .. import mobile_build

    build_by_repo = {b["repo"]: b for b in builds}
    target_by_repo = {t["repo"]: t for t in targets}
    routing: dict[str, dict] = {}
    for c in cases:
        if c.get("optional"):
            continue
        case = c.get("case") if isinstance(c.get("case"), dict) else {"title": c.get("case")}
        repos = [t["repo"] for t in targets_for_case(case, targets)]
        entry = {"leg": None, "repos": repos, "not_run": None,
                 "surface": case.get("surface"), "title": c.get("title")}
        leg = _profile_for(case, repos, profiles)
        blocked = None
        mobile_answers: dict[str, dict] = {}
        for repo in repos:
            b = build_by_repo.get(repo) or {}
            wrong = "; ".join(b.get("wrong_build") or [])
            t = target_by_repo.get(repo) or {"repo": repo}
            cfg = mobile_build.config_for(profiles.get(leg) if leg else None, repo)
            if (leg and "mobile" in (profiles[leg].get("surfaces") or [])
                    and mobile_build.needs_check(t, cfg) and mobile_build.is_mobile_case(case, cfg)):
                v = (mobile_builds or {}).get((leg, repo)) or mobile_build.unchecked(leg, t)
                mobile_answers[repo] = v
                if b.get("status") == "pr_not_merged":
                    blocked = {"code": "pr_not_merged", "detail": b.get("detail")}
                else:
                    # The app's own build, never the web deploy's answer.
                    blocked = blocked or mobile_build.not_run_for(v)
                continue
            if b.get("status") == "pr_not_merged":
                blocked = {"code": "pr_not_merged", "detail": b.get("detail")}
            elif b.get("status") == "not_included":
                detail = f"{repo}: {b.get('detail')}" + (f"; {wrong}" if wrong else "")
                blocked = blocked or {"code": "waiting_for_build", "detail": detail}
            elif wrong:
                # Integ runs another branch's build (n30): wait for a dev build
                # like for a deploy, rechecked by the dispatcher.
                blocked = blocked or {"code": "waiting_for_build", "detail": f"{repo}: {wrong}"}
            elif b.get("status") == "unverifiable":
                blocked = blocked or {"code": "blocked_environment",
                                      "detail": f"build unverifiable for {repo}: {b.get('detail')}"}
        if mobile_answers:
            entry["builds"] = [mobile_answers.get(r) or build_by_repo[r]
                               for r in repos if r in mobile_answers or r in build_by_repo]
        if case.get("surface") == "manual_only":
            entry["not_run"] = {"code": "not_automatable", "detail": "the plan marks this case manual only"}
        elif blocked:
            entry["not_run"] = blocked
        elif leg is None:
            what = ", ".join(repos) if repos else f"surface {case.get('surface') or 'unknown'}"
            entry["not_run"] = {"code": "no_runner_profile", "detail": f"no runner profile covers {what}"}
        else:
            entry["leg"] = leg
        routing[c["id"]] = entry
    return routing


# ---------------------------------------------------------------------------
# Cases already passed
# ---------------------------------------------------------------------------


def _same_case_after_remap(remap: Any, from_plan: int, case_id: str) -> bool:
    """Whether `case_id` on plan `from_plan` is the same case on the run's plan.

    Only the run plan's own ``progress_remap`` can say so, and only for the
    plan it was regenerated from, under an unchanged key, with the id mapped
    to itself confidently. Anything else (a longer chain, a moved id, a weak
    match) is not known to be the same case.
    """
    if not isinstance(remap, dict) or remap.get("key_changed"):
        return False
    if remap.get("previous_plan_id") != from_plan:
        return False
    for m in remap.get("mapping") or []:
        if m.get("from") == case_id:
            return m.get("to") == case_id and bool(m.get("confident"))
    return False


def _fmt_at(dt) -> str | None:
    if dt is None:
        return None
    return _aware(dt).strftime("%Y-%m-%d %H:%M UTC")


def is_swarm(result) -> bool:
    """A result Swarm (the outside test team) produced: actor name ``swarm``
    or a ``swarm…`` source (pilot #1 recorded ``swarm-pilot``)."""
    name = str(((getattr(result, "actor", None) or {}).get("name")) or "").strip().lower()
    source = str(getattr(result, "source", None) or "").lower()
    return name == "swarm" or source.startswith("swarm")


def agent_label(result) -> str:
    """Which agent a reader is told produced `result`: Swarm when known,
    otherwise the local runner."""
    return "Swarm" if is_swarm(result) else "the runner"


def skip_for(state, *, run_plan_id: int, remap: Any = None) -> dict | None:
    """The `skipped` entry for a case whose effective result is a pass that
    makes running it again pointless, or None when it should be routed.

    Skipped: a person's pass, or an agent's pass a person approved (both are
    counting passes under ``case_states``), recorded against the run's plan
    or carried to it. Routed: a legacy mark (``legacy_unknown`` cannot tell a
    person from a script), any fail, clear or Not Run, and a pass recorded on
    another plan that the run plan's remap does not confirm is the same case
    (a same-key regeneration can make an id name another case).
    """
    from ..repositories.test_plan_progress_repository import CaseState

    if not isinstance(state, CaseState):
        return None
    r = state.effective
    if not isinstance(r, CaseResult) or r.status != "passed":
        return None
    actor = r.actor or {}
    kind = actor.get("kind")
    if kind not in ("human", "agent"):
        return None
    if r.plan_id != run_plan_id and not (
        r.plan_id is not None and _same_case_after_remap(remap, r.plan_id, r.case_id)
    ):
        return None
    if kind == "human":
        by = actor.get("name") or actor.get("email") or "a person"
    else:
        who = agent_label(r)
        by = f"{who} (run {r.run_id}, approved)" if r.run_id else f"{who} (approved)"
    at = _fmt_at(r.created_at)
    return {"code": "already_passed", "by": by, "actor_kind": kind, "at": at,
            "result_id": r.id, "plan_id": r.plan_id,
            "detail": f"already passed by {by}" + (f" at {at}" if at else "")}


def _plan_remap(body: Any) -> Any:
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except (ValueError, TypeError):
            return None
    return body.get("progress_remap") if isinstance(body, dict) else None


async def already_passed(db: AsyncIOMotorDatabase, run: UatRun, *, body: Any = None) -> dict[str, dict]:
    """``{case_id: skipped entry}`` for every case the run need not run.

    Read from the run's progress key through ``case_states``, the one
    precedence rule, so it agrees with the checklist and the results view.
    """
    from ..repositories import test_plan_progress_repository

    if body is None:
        found = await plan_repository.get_plan_with_cases(db, plan_id=run.plan_id)
        body = found[0].body if found is not None else None
    remap = _plan_remap(body)
    states = await test_plan_progress_repository.states_for_key(db, progress_key=run.progress_key)
    since = getattr(run, "passes_since", None)
    since = _aware(since) if since is not None else None
    out = {}
    for cid, state in states.items():
        entry = skip_for(state, run_plan_id=run.plan_id, remap=remap)
        if entry is None:
            continue
        # A retest after the ticket came back to testing: a pass from before
        # that was on the build that failed, so the case runs again.
        if since is not None:
            at = getattr(state.effective, "created_at", None)
            if at is None or _aware(at) < since:
                continue
        out[cid] = entry
    return out


def shown_skipped(case_ids, latest: dict[str, CaseResult], passed: dict[str, dict]) -> dict[str, dict]:
    """The cases of `case_ids` a reader sees as "already passed": a counting pass,
    and nothing from this run that is a verdict of its own.

    A case the router skipped, or one a person passed after it was routed
    while this run has only an agent Not Run (or nothing) for it: Not Run is
    "no evidence" and never stands over a pass. An agent pass or fail from
    this run is still shown as the run's result; the reviewer decides.
    """
    out = {}
    for cid in case_ids:
        if cid not in passed:
            continue
        r = latest.get(cid)
        if r is None or ((r.actor or {}).get("kind") == "agent" and r.status == "not_run"):
            out[cid] = passed[cid]
    return out


# ---------------------------------------------------------------------------
# Start
# ---------------------------------------------------------------------------


async def _live_run_plan(db, ticket_key: str):
    """``(run, plan, role)`` a UAT run of `ticket_key` runs, or None.

    Built on ``live_plan.resolve_live_plan``, the one rule for which live
    plan counts: the ticket's own plan, else a group plan it hosts, else one
    it is a member of. A run takes the counted plan when it is the ticket's
    own, or a watcher group plan the ticket hosts
    (``related_tickets.is_watcher_group``), so related tickets planned
    together are tested in one run, on the host. A member is tested in the
    host's run, and a batch a person put together is not run unattended:
    whether it replaces each ticket's own testing is their call.
    """
    found = await live_plan.resolve_live_plan(db, ticket_key)
    if found is None:
        return None
    if found.role == live_plan.OWN:
        return found
    if found.role == live_plan.GROUP_HOST and related_tickets.is_watcher_group(found.run):
        return found
    return None


async def _refuse_without_live_plan(db, key: str) -> None:
    """Raise the reason `key` has no run of its own to start.

    A member of a watcher group whose plan is hosted on another ticket is
    tested in the host's run: ``covered_by_group``, not a failure. Anything
    else is still waiting for its plan to be posted; the reason says when a
    plan is already generated or generating, so nobody regenerates it.
    """
    res = await live_plan.resolve(db, key, with_pending=True)
    group = next((lp for lp in res.live
                  if lp.role == live_plan.GROUP_MEMBER and related_tickets.is_watcher_group(lp.run)), None)
    if group is not None:
        host = group.host_key
        raise RunRefused(
            "covered_by_group",
            f"{key} is tested in {host}'s run: group plan {group.plan.id} "
            f"({', '.join(group.run.ticket_keys)}) is hosted there",
            host_key=host,
        )
    if res.ambiguous:
        raise RunRefused("waiting_for_plan_post",
                         f"{key} has {len(res.ambiguous)} live plans of the same kind "
                         f"({', '.join(str(lp.plan.id) for lp in res.ambiguous)}); "
                         "which one counts needs a person")
    if res.pending is not None:
        raise RunRefused("waiting_for_plan_post",
                         f"{key} has no plan live in the tracker yet: {res.pending['message']}; "
                         "wait for it to post")
    raise RunRefused("waiting_for_plan_post",
                     f"{key} has no plan of its own live in the tracker; post one first")


async def queue_run(db: AsyncIOMotorDatabase, *, ticket_key: str, trigger: str = "sweep",
                    dry_run: bool = False, budget_usd: float | None = None,
                    ticket_status: str | None = None) -> UatRun | None:
    """Queue a run of the ticket's live plan for the dispatcher. A DB write only.

    Returns None, writing nothing, when this plan already has a run that was
    not cancelled: one run per plan version, so a reviewed or rejected run is
    not repeated by the next sweep. Refuses like ``start_run`` when no own plan
    is live or a run is already active. Older runs of the ticket still awaiting
    review are superseded: the ticket has one review, the newest run's.
    A concurrent queue request for the same ticket returns None while the
    holder checks and publishes the run.
    """
    key = ticket_key.upper()
    return await _with_queue_claim(db, key, lambda: _queue_run(
        db, key, trigger=trigger, dry_run=dry_run, budget_usd=budget_usd,
        ticket_status=ticket_status,
    ))


async def _with_queue_claim(db, key: str, work):
    """Run ``work()`` holding the ticket's queue claim, or None when another
    queue request holds it (it is checking and publishing a run)."""
    owner = uuid.uuid4().hex
    claims = db[QUEUE_CLAIMS]
    deadline = asyncio.get_running_loop().time() + QUEUE_WORK_TIMEOUT_SECONDS
    if not await ticket_lease_repository.claim(
        claims, ticket_key=key, owner=owner, lease_seconds=QUEUE_LEASE_SECONDS
    ):
        return None
    keep_lease = False
    try:
        async with asyncio.timeout_at(deadline):
            return await work()
    except (TimeoutError, asyncio.CancelledError):
        # Mongo may still be applying an in-flight insert.
        keep_lease = True
        raise
    finally:
        if not keep_lease:
            try:
                await ticket_lease_repository.release(claims, ticket_key=key, owner=owner)
            except Exception:
                logger.exception("uat: could not release queue claim for %s", key)


async def _queue_run(db, key, *, trigger, dry_run, budget_usd, ticket_status):
    found = await _live_run_plan(db, key)
    if found is None:
        await _refuse_without_live_plan(db, key)
    run_row, plan = found[:2]
    prior = await db[UatRun.__collection__].find_one(
        {"ticket_key": key, "plan_id": plan.id, "status": {"$ne": "cancelled"}})
    if prior is not None:
        return None
    return await _create(
        db, key, run_row, plan, trigger=trigger, dry_run=dry_run,
        budget_usd=budget_usd, status="queued", ticket_status=ticket_status,
    )


async def requeue_run(db: AsyncIOMotorDatabase, source: UatRun, *, trigger: str,
                      ticket_status: str | None = None,
                      passes_since: datetime | None = None) -> UatRun | None:
    """Queue a fresh run of `source`'s plan once its build landed (``auto_rebuild``).

    ``queue_run`` keeps one run per plan version, so a run that closed on a
    wrong build would never be repeated by the sweep; this is the one path
    that repeats it, for the watcher's automatic re-run. Refuses
    (``RunRefused``) when the plan that is live now is not the run's (the
    sweep queues a new version itself), when a newer run of the ticket exists,
    or when a run is active. None when another queue request holds the claim.
    The new run records ``requeued_from`` and supersedes `source`. It keeps
    `source`'s ``passes_since`` unless `passes_since` is given (a retest after
    the ticket came back to testing, ``retest_reentry``).
    """
    key = source.ticket_key.upper()

    async def work():
        found = await _live_run_plan(db, key)
        if found is None:
            await _refuse_without_live_plan(db, key)
        run_row, plan = found[:2]
        if plan.id != source.plan_id:
            raise RunRefused("plan_changed", f"{key}'s live plan is {plan.id} v{plan.version}, not run "
                             f"{source.id}'s plan {source.plan_id}; the sweep queues the new version")
        newer = await db[UatRun.__collection__].find_one(
            {"_id": {"$gt": source.id}, "$or": [{"ticket_key": key}, {"covered_keys": key}]}, {"_id": 1})
        if newer is not None:
            raise RunRefused("newer_run", f"run {newer['_id']} is newer than run {source.id} for {key}",
                             run_id=newer["_id"])
        return await _create(db, key, run_row, plan, trigger=trigger, dry_run=source.dry_run,
                             budget_usd=source.budget_usd, status="queued",
                             ticket_status=ticket_status, test_env=source.test_env,
                             requeued_from=source.id,
                             passes_since=passes_since or getattr(source, "passes_since", None))

    return await _with_queue_claim(db, key, work)


def evidence_folder_name(ticket_key: str) -> str:
    """The ticket's folder under the evidence root: ``SK-2867`` -> ``sk2867``.

    The qa-runner agent (formerly uat-runner) has always written to ``~/uat-walkthroughs/sk<number>``,
    and ~190 ticket folders use that form. Runs queued here used the raw key
    until 2026-11-03, so seven tickets ended up with both ``SK-2867/`` and
    ``sk2867/``. ``scripts/impact_metrics.py`` (``sk(\\d+)``) also never counted
    the dashed folders as AI-tested.
    """
    return ticket_key.strip().lower().replace("-", "")


async def _create(db, key, run_row, plan, *, trigger, dry_run, budget_usd, status,
                  ticket_status=None, test_env: str | None = None,
                  requeued_from: int | None = None,
                  passes_since: datetime | None = None) -> UatRun:
    run = UatRun(
        ticket_key=key, plan_id=plan.id, plan_version=plan.version, test_env=test_env,
        requeued_from=requeued_from, passes_since=passes_since,
        progress_key=progress_key_service.build_progress_key(list(run_row.ticket_keys or []), plan.body),
        trigger=trigger, dry_run=dry_run, budget_usd=budget_usd, status=status, dispatched=False,
        covered_keys=(
            [str(k).upper() for k in run_row.ticket_keys]
            if related_tickets.is_watcher_group(run_row) else []
        ),
    )
    # A dispatcher can claim a queued run as soon as it is inserted.
    # Populate every queue field before insert so no later save can undo its claim.
    run.id = await next_id(UatRun.__collection__)
    run.evidence_dir = str(
        Path(os.path.expanduser(settings.uat_evidence_root)) / evidence_folder_name(key) / f"run-{run.id}"
    )
    if status == "queued":
        run.ticket_snapshot = {"status": ticket_status}
        run.not_before = utcnow()
    try:
        run = await uat_run_repository.create(db, run)
    except uat_run_repository.ActiveRunExists as e:
        raise RunRefused("run_active", f"run {e.run_id} is already active for {key}", run_id=e.run_id)
    # A ticket has one review: the newest run's. Older runs nobody reviewed
    # would otherwise sit in the review count forever.
    await db[UatRun.__collection__].update_many(
        {"ticket_key": key, "_id": {"$lt": run.id}, "status": "awaiting_review"},
        {"$inc": {"revision": 1}, "$set": {"status": "superseded", "status_reason": f"run {run.id} on plan v{plan.version} replaced it",
                  "updated_at": utcnow()}})
    return run


async def start_run(db: AsyncIOMotorDatabase, *, ticket_key: str, trigger: str = "command",
                    dry_run: bool = False, budget_usd: float | None = None,
                    jira: JiraClient | None = None, profiles: dict | None = None,
                    test_env: str | None = None) -> UatRun:
    """Pin a run to the ticket's live plan and route every case, now.

    Refuses (never queues silently) when the plan is not posted, when another
    run is active, or when the ticket cannot be read. ``test_env`` runs it on
    another environment than UAT_TEST_ENV (``staging``): builds are read there
    and each leg uses its profile's override for it (``profile_for_env``).
    """
    key = ticket_key.upper()
    test_env = normalize_test_env(test_env)
    found = await _live_run_plan(db, key)
    if found is None:
        await _refuse_without_live_plan(db, key)
    run_row, plan = found[:2]
    existing = await uat_run_repository.active_for_ticket(db, ticket_key=key)
    if existing is not None:
        raise RunRefused("run_active", f"run {existing.id} is already {existing.status} for {key}",
                         run_id=existing.id)
    profiles = load_profiles() if profiles is None else profiles
    ticket = await _read_ticket(key, jira, db, test_env=test_env)
    run = await _create(db, key, run_row, plan, trigger=trigger, dry_run=dry_run,
                        budget_usd=budget_usd, status="running", test_env=test_env)
    return await route_round(db, run, ticket=ticket, profiles=profiles)


def normalize_test_env(test_env: str | None) -> str | None:
    """A run's own environment, or None for UAT_TEST_ENV. Refused when a name
    is not an integ, staging or prod environment: a typo would otherwise read
    no build at all and every case would run unchecked."""
    from ..deploy_check import env_family

    labels = [e.strip() for e in (test_env or "").split(",") if e.strip()]
    if not labels:
        return None
    bad = [e for e in labels if env_family(e) is None]
    if bad:
        raise RunRefused("bad_test_env", f"{', '.join(bad)} is not an integ, staging or prod "
                         "environment name", status=400)
    if len({env_family(e) for e in labels}) > 1:
        raise RunRefused("bad_test_env", f"{test_env} names more than one environment; a run "
                         "tests one", status=400)
    return ",".join(labels)


def _is_integ(test_env: str | None) -> bool:
    from ..deploy_check import families_for

    return "integ" in families_for("uat", env_labels(test_env))


async def _read_ticket(key: str, jira: JiraClient | None, db=None, run_id: int | None = None,
                       test_env: str | None = None) -> dict:
    try:
        # Only a run's own environment is passed: every other caller (and the
        # tests' stand-ins) reads UAT_TEST_ENV as before.
        extra = {"test_env": test_env} if test_env else {}
        ticket = await read_ticket_builds(key, jira=jira, **extra)
    except Exception as e:
        raise RunRefused("ticket_unreadable",
                         f"{key} could not be read ({type(e).__name__}: {e}); no case was routed",
                         status=503)
    # Integ waits track integ builds; a staging run's answers are not about integ.
    if db is not None and not ticket["dev_status_unavailable"] and _is_integ(test_env):
        from . import integ_waits

        await integ_waits.safely(integ_waits.observe, db, key, ticket["builds"], source="build_check",
                                 jira=jira, run_id=run_id)
    if ticket["dev_status_unavailable"]:
        raise RunRefused("ticket_unreadable",
                         f"the tracker did not return {key}'s pull requests; builds cannot be checked",
                         status=503)
    return ticket


def _open(r: CaseResult | None, rounds: int) -> bool:
    """Whether a case still needs running in the next round."""
    if r is None:
        return True
    code = (r.not_run or {}).get("code") if r.status == "not_run" else None
    if code == "waiting_for_build":
        return True
    # The one infrastructure retry: a case the runner never finished.
    return code == "run_aborted" and rounds < 2


async def route_round(db: AsyncIOMotorDatabase, run: UatRun, *, ticket: dict | None = None,
                      jira: JiraClient | None = None, profiles: dict | None = None) -> UatRun:
    """Read the builds and route every case still open into this round's legs.

    Open: no result yet, waiting for a build, or (once) left unfinished by a
    runner that died. Cases that cannot run get their reason recorded now, so
    the review shows them from the start; a reason already recorded is not
    written again. With nothing to run the run closes (awaiting review, or
    waiting for a build).

    A case that already has a counting pass (``already_passed``: a person's,
    or an approved agent's, on this plan) is skipped, every round: it gets no
    leg and no Not Run, and its routing says who passed it and when. So a case
    a person passes while the run waits is not routed again.
    """
    profiles = load_profiles() if profiles is None else profiles
    profiles = {n: profile_for_env(p, run.test_env) for n, p in profiles.items()}
    ticket = ticket or await _read_ticket(run.ticket_key, jira, db, run.id, test_env=run.test_env)
    found = await plan_repository.get_plan_with_cases(db, plan_id=run.plan_id)
    if found is None:
        raise RunRefused("plan_missing", f"plan {run.plan_id} of run {run.id} is gone", status=500)
    cases = progress_key_service.cases_by_id(found[0].body)
    from .. import mobile_build

    mobile = await mobile_build.check_profiles(profiles, ticket["targets"])
    routing = route_cases(cases, ticket["targets"], ticket["builds"], profiles, mobile)
    passed = await already_passed(db, run, body=found[0].body)
    results = await uat_run_repository.results_for_run(db, run.id)
    latest = latest_by_case(results)
    through = max((r.id for r in results), default=0)
    skipped = shown_skipped(routing, latest, passed)
    open_ids = [cid for cid in routing
                if cid not in skipped and _open(latest.get(cid), run.rounds)]
    run.rounds += 1
    run.issue_type = run.issue_type or ticket["issue_type"]
    run.builds = ticket["builds"]
    run.ticket_snapshot = {**(run.ticket_snapshot or {}), "pr_count": ticket["pr_count"],
                           "status": (run.ticket_snapshot or {}).get("status") or ticket["status"],
                           "environment": run.test_env or settings.uat_test_env}
    for cid in routing:
        if cid in skipped:
            run.routing[cid] = {**routing[cid], "leg": None, "not_run": None, "skipped": skipped[cid]}
        else:
            run.routing.setdefault(cid, routing[cid])
    pending: set[str] = set()
    for cid in open_ids:
        r = routing[cid]
        run.routing[cid] = r
        if r["leg"]:
            name = r["leg"]
            prof = profiles[name]
            leg = run.legs.setdefault(name, {
                "repos": prof.get("repos") or [], "surfaces": prof.get("surfaces") or [],
                "agent": prof.get("agent"), "cwd": prof.get("cwd"), "case_ids": [],
                "cost_usd": 0.0, "permission_denials": []})
            if name not in pending:
                # One opaque capability per leg per round. The server binds it
                # to the dispatch generation, including manual (unleased) runs.
                leg.update(attempt_id=uuid.uuid4().hex, lease_generation=(run.lease or {}).get("generation"),
                           case_ids=[], pid=None, host=None)
            if cid not in leg["case_ids"]:
                leg["case_ids"].append(cid)
            leg.update(status="pending", owed_through=through, round=run.rounds)
            pending.add(name)
    # Running until _close says otherwise, which it does at once with nothing
    # pending this round.
    run.status = "running"
    run.not_before = None
    await uat_run_repository.save(db, run)
    for cid in open_ids:
        r = routing[cid]
        prev = latest.get(cid)
        if r["not_run"] and not (prev is not None and prev.not_run == r["not_run"]):
            await _record(db, run, case_id=cid, status="not_run", not_run=r["not_run"],
                          actor={"kind": "agent", "name": "router"}, source="router")
    if not pending:
        await _close(db, run)
        run = await uat_run_repository.get(db, run.id)
    return run


# ---------------------------------------------------------------------------
# Results
# ---------------------------------------------------------------------------


async def _record(db, run: UatRun, *, case_id: str, status: str, actor: dict, source: str,
                  **extra: Any) -> CaseResult:
    fields = dict(
        progress_key=run.progress_key.upper(), plan_id=run.plan_id, case_id=case_id,
        status=status, actor=actor, source=source, run_id=run.id,
        case_title=(run.routing.get(case_id) or {}).get("title"), **extra,
    )
    if source in ("runner", "review", "gap_runner"):
        # This conditional write is the acceptance point. Finalization first
        # seals the leg against the same revision and drains any accepted row.
        result = CaseResult(id=await next_id(CaseResult.__collection__), **fields)
        expected = {"status": "awaiting_review"}
        if source == "runner":
            leg = result.leg
            expected = {
                "status": "running", "rounds": run.rounds,
                f"legs.{leg}.status": {"$in": ["pending", "running"]},
                f"legs.{leg}.round": run.rounds,
                f"legs.{leg}.attempt_id": result.attempt_id,
                f"legs.{leg}.case_ids": case_id,
            }
            if run.lease:
                expected["lease.generation"] = run.legs[leg].get("lease_generation")
                expected["lease.expires_at"] = {"$gt": utcnow()}
            else:
                expected["lease"] = None
        await uat_run_repository.change(db, run, {"pending_result": result.to_doc()}, expected=expected)
        await uat_run_repository.flush_result(db, run.id)
    else:
        result = await case_result_repository.record(db, **fields)
    if status == "failed":
        from .uat_bug_drafts import sync_run_drafts

        try:
            view = await run_view(db, run)
            results = await uat_run_repository.results_for_run(db, run.id)
            await sync_run_drafts(db, run, view["cases"], results)
        except Exception:
            # The result is already durable. Review can retry draft generation.
            logger.exception("UAT run %s: could not draft bug for result %s", run.id, result.id)
    return result


def _check_evidence(evidence: Any) -> list[dict]:
    if not isinstance(evidence, list):
        return []
    return [e for e in evidence if isinstance(e, dict) and e.get("kind") in EVIDENCE_KINDS
            and (e.get("ref") or e.get("text"))]


def validate_result(payload: dict) -> tuple[str, list[dict], dict | None]:
    """``(status, evidence, not_run)`` of an agent result, or RunRefused.

    A pass or failure needs evidence; a Not Run needs a known code and a detail.
    Shared by dispatcher legs and the gap worker (``uat_gap``).
    """
    status = payload.get("status")
    if status not in ("passed", "failed", "not_run"):
        raise RunRefused("bad_status", "status must be passed, failed or not_run", status=422)
    evidence = _check_evidence(payload.get("evidence"))
    not_run = None
    if status in ("passed", "failed") and not evidence:
        raise RunRefused("evidence_required",
                         f"a {status} result needs evidence: at least one item with kind "
                         f"({', '.join(sorted(EVIDENCE_KINDS))}) and a ref or text", status=422)
    if status == "not_run":
        nr = payload.get("not_run") or {}
        code = nr.get("code")
        allowed = ", ".join(sorted(NOT_RUN_CODES))
        if not code:
            raise RunRefused("reason_required",
                             f"a not_run result needs not_run.code (one of {allowed})", status=422)
        if code not in NOT_RUN_CODES:
            raise RunRefused("reason_required",
                             f"not_run code {code!r} is not allowed; use one of {allowed}", status=422)
        if not (nr.get("detail") or "").strip():
            raise RunRefused("reason_required",
                             f"not_run code {code!r} needs a non-empty not_run.detail", status=422)
        not_run = {"code": nr["code"], "detail": nr["detail"].strip()}
    return status, evidence, not_run


async def record_result(db: AsyncIOMotorDatabase, run: UatRun, *, leg: str, payload: dict) -> dict:
    """Record one runner result on `run`. Idempotent on ``client_id``.

    Refused: a case outside the run or routed to another leg, a pass or failure
    with no evidence, a Not Run without a known code and a detail, any write to
    a run a person has already decided.
    """
    client_id = payload.get("client_id")
    attempt = payload.get("attempt_id")
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    async def replay():
        dup = await uat_run_repository.result_by_client_id(db, client_id)
        if not dup:
            return None
        if (dup.run_id != run.id or dup.leg != leg or dup.source != "runner"
                or dup.attempt_id != attempt or dup.payload_digest != digest):
            raise RunRefused("client_id_conflict", "that client id belongs to a different result")
        return {"recorded": False, "duplicate": True, "result_id": dup.id}

    await uat_run_repository.flush_result(db, run.id)
    if client_id and (ack := await replay()):
        return ack
    if run.status != "running":
        raise RunRefused("run_closed", f"run {run.id} is {run.status}; nothing more is recorded")
    if leg not in run.legs:
        raise RunRefused("unknown_leg", f"run {run.id} has no leg {leg!r}", status=422)
    case_id = payload.get("case_id")
    route = run.routing.get(case_id)
    if route is None:
        raise RunRefused("unknown_case_id", f"{case_id!r} names no case in this run", status=422,
                         known=sorted(run.legs[leg].get("case_ids") or []))
    if route.get("skipped"):
        raise RunRefused("case_skipped",
                         f"{case_id} was not routed: {route['skipped'].get('detail')}", status=422)
    if route.get("leg") != leg:
        where = route.get("leg") or f"no leg ({(route.get('not_run') or {}).get('code')})"
        raise RunRefused("wrong_leg", f"{case_id} is routed to {where}, not {leg}", status=422)
    status, evidence, not_run = validate_result(payload)
    await check_backend_evidence(db, run, case_id, status, evidence)
    info = run.legs[leg]
    if (not attempt or attempt != info.get("attempt_id") or info.get("round") != run.rounds
            or info.get("status") not in ("pending", "running") or case_id not in info.get("case_ids", [])
            or info.get("lease_generation") != (run.lease or {}).get("generation")):
        raise RunRefused("stale_attempt", "this leg is closed or belongs to another attempt")
    actor = {"kind": "agent", "name": run.legs[leg].get("agent"), "leg": leg, "run_id": run.id}
    try:
        row = await _record(
            db, run, case_id=case_id, status=status, actor=actor, source="runner",
            not_run=not_run, evidence=evidence, leg=leg, client_id=client_id,
            attempt_id=attempt, payload_digest=digest,
            flaky=bool(payload.get("flaky")), attempts=int(payload.get("attempts") or 1),
            started_at=payload.get("started_at"), finished_at=payload.get("finished_at"),
            observed_environment=payload.get("observed_environment"), observed_build=payload.get("observed_build"),
            failure_group=payload.get("failure_group"),
        )
    except (DuplicateKeyError, RunRefused):
        if client_id:
            await uat_run_repository.flush_result(db, run.id)
            if ack := await replay():
                return ack
        raise
    return {"recorded": True, "duplicate": False, "result_id": row.id}


async def _plan_cases(db, run: UatRun) -> dict[str, dict]:
    found = await plan_repository.get_plan_with_cases(db, plan_id=run.plan_id)
    body = None
    if found is not None:
        try:
            body = json.loads(found[0].body) if found[0].body else None
        except (ValueError, TypeError):
            body = None
    return {c["id"]: c for c in progress_key_service.cases_by_id(body)}


def _backend_hint(case: dict | None, route: dict, run: UatRun) -> dict | None:
    return backend_check.derive_backend_check((case or {}).get("case"), repos=route.get("repos") or [],
                                              builds=run.builds)


async def case_backend_check(db, run: UatRun, case_id: str) -> dict | None:
    """The backend-check hint the run view gives ``case_id``, or None."""
    return _backend_hint((await _plan_cases(db, run)).get(case_id), run.routing.get(case_id) or {}, run)


async def check_backend_evidence(db, run: UatRun, case_id: str, status: str, evidence: list[dict]) -> None:
    """RunRefused when a result's backend evidence cannot carry its status: a
    backend effect is not passed on the screen alone, and a check that could
    not be made is neither a pass nor a failure (backend_check.gate)."""
    hint = await case_backend_check(db, run, case_id) if status == "passed" else None
    why = backend_check.gate(status, evidence, hint)
    if why:
        raise RunRefused("backend_check", why, status=422, backend_check=hint)


def latest_by_case(results: list[CaseResult]) -> dict[str, CaseResult]:
    out: dict[str, CaseResult] = {}
    for r in results:
        out[r.case_id] = r
    return out


def owed_cases(run: UatRun, leg: str, latest: dict[str, CaseResult]) -> list[str]:
    """The cases `leg` owes a result for in its current round.

    A case with no result, or one still routed to this leg whose latest result
    is rerunnable and predates the round (it waited for a build that has
    landed, or its runner died). A rerunnable result written during the round
    closes it like any other. A case skipped as already passed is owed by no
    leg, even if an earlier round gave it one.
    """
    info = run.legs.get(leg) or {}
    through = int(info.get("owed_through") or 0)
    out = []
    for cid in info.get("case_ids") or []:
        if (run.routing.get(cid) or {}).get("skipped"):
            continue
        r = latest.get(cid)
        if r is None:
            out.append(cid)
        elif (r.status == "not_run" and (r.not_run or {}).get("code") in RERUNNABLE_CODES
              and (r.id or 0) <= through and (run.routing.get(cid) or {}).get("leg") == leg):
            out.append(cid)
    return out


def counts(results: list[CaseResult], skipped=(), unresolved=()) -> dict[str, int]:
    """The run's tally. A skipped case counts once, as ``skipped``, whatever
    the run recorded for it before it was skipped; an `unresolved` case (its
    skip was withdrawn and nothing ran it) counts as Not Run."""
    skipped, unresolved = set(skipped), set(unresolved)
    out = {"passed": 0, "failed": 0, "not_run": len(unresolved), "skipped": len(skipped)}
    for cid, r in latest_by_case(results).items():
        if cid not in skipped and cid not in unresolved and r.status in out:
            out[r.status] += 1
    return out


# ---------------------------------------------------------------------------
# Reading a run
# ---------------------------------------------------------------------------


def _result_view(r: CaseResult) -> dict:
    out = {"case_id": r.case_id, "status": r.status, "not_run": r.not_run,
           "evidence": r.evidence, "leg": r.leg, "source": r.source, "flaky": r.flaky,
           "recorded_at": r.created_at.isoformat() if r.created_at else None}
    if getattr(r, "build_proof", None):
        # A gap worker cleared a wrong_build with a proven build (uat_gap).
        out["build_proof"] = r.build_proof
        out["observed_build"] = r.observed_build
    return out


async def _skips(db, run: UatRun, latest: dict[str, CaseResult], *,
                 body: Any = None) -> tuple[dict[str, dict], set[str]]:
    """`(skipped, unresolved)` as of now.

    ``skipped``: the cases shown as already passed (`shown_skipped`), with
    who passed them and when, read fresh so the review never repeats a pass
    that was since withdrawn. ``unresolved``: cases the router skipped whose
    pass was withdrawn afterwards, with nothing recorded by this run: no one
    tested them, so they read as Not Run, never as passed.
    """
    skipped = shown_skipped(run.routing, latest, await already_passed(db, run, body=body))
    unresolved = {cid for cid, route in run.routing.items()
                  if route.get("skipped") and cid not in skipped and cid not in latest}
    return skipped, unresolved


async def run_view(db: AsyncIOMotorDatabase, run: UatRun, *, leg: str | None = None) -> dict:
    """The run as its runner (one leg) or a reviewer (no leg) needs it.

    For a leg: its cases in full, each with the builds of the repos it
    exercises and any result already recorded — a rerun skips those.
    For a reviewer: every case, a skipped one with ``skipped`` (who passed it
    and when) and no result, so a router Not Run never shows over a pass.
    """
    from .. import runner_capabilities, video_walkthrough

    found = await plan_repository.get_plan_with_cases(db, plan_id=run.plan_id)
    body = None
    if found is not None:
        try:
            body = json.loads(found[0].body) if found[0].body else None
        except (ValueError, TypeError):
            body = None
    cases = {c["id"]: c for c in progress_key_service.cases_by_id(body)}
    results = latest_by_case(await uat_run_repository.results_for_run(db, run.id))
    skipped, unresolved = await _skips(db, run, results, body=body)
    builds = {b["repo"]: b for b in run.builds}
    # A runner sees only what its leg owes this round, with no earlier result:
    # a case rerun after a build landed is not "already done".
    owed = owed_cases(run, leg, results) if leg else []
    ids = owed if leg else list(run.routing)
    view_cases = []
    for cid in ids:
        route = run.routing.get(cid) or {}
        c = cases.get(cid) or {}
        view_cases.append({
            "id": cid, "section": c.get("section"), "title": c.get("title") or route.get("title"),
            "surface": route.get("surface"), "leg": route.get("leg"),
            "repos": route.get("repos") or [],
            # A mobile case's answer is the app's build (n47), not the repo's deploy.
            "builds": route.get("builds") or [builds[r] for r in route.get("repos") or [] if r in builds],
            "case": c.get("case"),
            # A backend effect to confirm from logs (backend_check.py), or None.
            "backend_check": _backend_hint(c, route, run),
            "routed_not_run": route.get("not_run"),
            "skipped": skipped.get(cid),
            # The router skipped it, and the pass it skipped for was withdrawn.
            "skip_withdrawn": route.get("skipped") if cid in unresolved else None,
            "result": (_result_view(results[cid])
                       if cid in results and cid not in owed and cid not in skipped else None),
        })
    out = {
        "run_id": run.id, "ticket_key": run.ticket_key, "plan_id": run.plan_id,
        # None: UAT_TEST_ENV. The runner applies its profile's override for it.
        "test_env": run.test_env,
        "plan_version": run.plan_version, "progress_key": run.progress_key,
        "status": run.status, "status_reason": run.status_reason, "dry_run": run.dry_run,
        "evidence_dir": run.evidence_dir, "issue_type": run.issue_type,
        "builds": run.builds, "legs": run.legs, "cases": view_cases, "revision": run.revision,
        "counts": counts(list(results.values()), skipped, unresolved),
        # The plan's S1..Sn, which a case cites by id (runner_capabilities, n73).
        "shared_preconditions": runner_capabilities.shared_preconditions(body),
    }
    if leg:
        out["leg"] = leg
        out["how_to_see_it"] = (body or {}).get("how_to_see_it") if isinstance(body, dict) else None
        walkthrough = video_walkthrough.walkthrough_from_plan_body(body)
        out["video_walkthrough"] = {
            **walkthrough,
            "chapters": [
                {**chapter, "order": order}
                for order, chapter in enumerate(walkthrough["chapters"], 1)
                if chapter["case_id"] in owed
            ],
        }
        # Results this leg still owes. finish_run refuses to call it done while
        # any remain; finalize fills them as run_aborted.
        out["missing"] = owed
    return out


# ---------------------------------------------------------------------------
# Continue / cancel / finish
# ---------------------------------------------------------------------------


async def should_continue(db: AsyncIOMotorDatabase, run: UatRun, *,
                          jira: JiraClient | None = None) -> dict:
    """Whether the runner should start its next case.

    Stops when the run was cancelled, when the pinned plan is no longer the
    live one, or when the ticket moved out of the status it had at start. A
    check that could not be made is reported as unchecked, never as passed.
    """
    if run.status != "running":
        return {"continue": False, "reason": run.status_reason or run.status, "checks": {}}
    checks: dict[str, Any] = {}

    async def stop(reason, code="run_cancelled"):
        try:
            await cancel(db, run.model_copy(deep=True), reason=reason, code=code)
        except Exception as exc:
            checks["cancellation_pending"] = True
            checks["cancellation_error"] = f"{type(exc).__name__}: {exc}"
            logger.exception("UAT run %s stopped; retry cancellation: %s", run.id, reason)
        return {"continue": False, "reason": reason, "checks": checks}

    try:
        found = await asyncio.wait_for(_live_run_plan(db, run.ticket_key), timeout=10)
    except Exception as e:
        checks["plan_live"] = None
        checks["plan_live_error"] = f"{type(e).__name__}: {e}"
    else:
        live_id = found[1].id if found else None
        checks["plan_live"] = live_id == run.plan_id
        if live_id != run.plan_id:
            checks.update(pinned_plan_id=run.plan_id, live_plan_id=live_id)
            what = f"superseded by plan {live_id} v{found[1].version}" if found else "no plan is live"
            return await stop(f"stale_plan: {what}", "plan_changed")
    started = (run.ticket_snapshot or {}).get("status")
    try:
        now = await asyncio.wait_for((jira or JiraClient()).get_issue_status(run.ticket_key), timeout=10)
    except Exception as e:
        checks["ticket_status"] = None
        checks["ticket_status_error"] = f"{type(e).__name__}: {e}"
    else:
        checks["ticket_status"] = now
        if started and now and now != started:
            return await stop(f"ticket moved to {now}")
    if checks["plan_live"] is None or (started and not checks["ticket_status"]):
        return {"continue": False, "reason": "preflight unavailable; retry", "checks": checks,
                "retryable": True}
    return {"continue": True, "reason": None, "checks": checks}


async def cancel(db: AsyncIOMotorDatabase, run: UatRun, *, reason: str,
                 code: str = "run_cancelled") -> UatRun:
    """Stop `run`. Cases without a result are filled when each leg finalizes;
    a queued or waiting run has no runner, so it just stops."""
    if run.status not in ("queued", "running", "waiting_for_build"):
        return run
    await uat_run_repository.flush_result(db, run.id)
    previous = run.status
    run.status = "cancelled"
    run.status_reason = reason
    run.status_detail = code
    run.lease = None
    await uat_run_repository.save(db, run, expected_status=previous)
    return run


async def start_leg(db: AsyncIOMotorDatabase, run: UatRun, leg: str, info: dict) -> None:
    if leg not in run.legs:
        raise RunRefused("unknown_leg", f"run {run.id} has no leg {leg!r}", status=422)
    fields = {"status": "running", "started_at": utcnow().isoformat(),
              **{k: info[k] for k in ("pid", "host", "model", "session_id") if info.get(k) is not None}}
    await uat_run_repository.change(
        db, run, {f"legs.{leg}.{k}": v for k, v in fields.items()},
        expected={"status": "running", f"legs.{leg}.status": "pending",
                  f"legs.{leg}.attempt_id": info["attempt_id"]})


async def finalize_leg(db: AsyncIOMotorDatabase, run: UatRun, leg: str, info: dict, *, recovering: bool = False) -> UatRun:
    """Close one leg: record what it cost and what was refused, and give every
    case it owed a result. When the last leg closes the run awaits review.

    Idempotent: a leg already closed is returned unchanged.
    """
    if leg not in run.legs:
        raise RunRefused("unknown_leg", f"run {run.id} has no leg {leg!r}", status=422)
    attempt = info.get("attempt_id", run.legs[leg].get("attempt_id"))
    await uat_run_repository.flush_result(db, run.id)
    run = await uat_run_repository.get(db, run.id)
    current = run.legs[leg]
    if (run.lease or {}).get("recovering") and not recovering:
        raise RunRefused("stale_attempt", "the dispatcher is recovering this attempt")
    if current.get("attempt_id") != attempt:
        raise RunRefused("stale_attempt", "cannot finalize another attempt")
    if current.get("status") in ("finished", "failed"):
        return run
    if run.status not in ("running", "cancelled"):
        raise RunRefused("run_closed", f"run {run.id} is {run.status}")
    await uat_run_repository.change(
        db, run, {f"legs.{leg}.status": "finalizing"},
        expected={"status": run.status, f"legs.{leg}.attempt_id": attempt,
                  f"legs.{leg}.status": {"$in": ["running", "pending", "finalizing"]}})
    exit_code = info.get("exit_code")
    detail = info.get("detail")
    results = latest_by_case(await uat_run_repository.results_for_run(db, run.id))
    if run.status == "cancelled":
        code, why = run.status_detail or "run_cancelled", run.status_reason or "run cancelled"
    elif info.get("missing_code") in NOT_RUN_CODES:
        code, why = info["missing_code"], detail or info["missing_code"]
    else:
        code, why = "run_aborted", missing_reason(exit_code, detail, info.get("missing_detail"))
    owed = owed_cases(run, leg, results)
    # A case a person passed while the runner worked is skipped, not filled as
    # unfinished: an unfinished case would earn a retry round for nothing.
    passed = shown_skipped(owed, results, await already_passed(db, run)) if owed else {}
    if passed:
        await db[UatRun.__collection__].update_one({"_id": run.id}, {"$set": {
            f"routing.{cid}": {**run.routing[cid], "leg": None, "not_run": None, "skipped": entry}
            for cid, entry in passed.items()}})
    for cid in owed:
        if cid in passed:
            continue
        await _record(db, run, case_id=cid, status="not_run",
                      not_run={"code": code if code in NOT_RUN_CODES else "run_aborted", "detail": why},
                      actor={"kind": "agent", "name": "finalize", "leg": leg}, source="finalize",
                      leg=leg)
    fields = {
        "status": "finished" if exit_code in (0, None) else "failed",
        "finished_at": utcnow().isoformat(), "exit_code": exit_code, "detail": detail,
        # Summed over rounds: a leg rerun after a build landed costs again.
        "cost_usd": round(float(run.legs[leg].get("cost_usd") or 0.0)
                          + float(info.get("cost_usd") or 0.0), 4),
        "permission_denials": list(run.legs[leg].get("permission_denials") or [])
        + list(info.get("permission_denials") or []),
        "session_id": info.get("session_id"), "duration_s": info.get("duration_s"),
        "budget_alert": info.get("budget_alert"),
    }
    if info.get("account_guard") is not None:
        fields["account_guard"] = info["account_guard"]
    await uat_run_repository.change(
        db, run, {f"legs.{leg}.{k}": v for k, v in fields.items()},
        expected={"status": run.status, f"legs.{leg}.status": "finalizing",
                  f"legs.{leg}.attempt_id": attempt})
    run = await uat_run_repository.get(db, run.id)
    if all(l.get("status") in ("finished", "failed") for l in run.legs.values()):
        await _close(db, run)
    return run


def missing_reason(exit_code: int | None, detail: str | None, missing_detail: str | None) -> str:
    """The Not Run detail for a case a leg's runner never recorded.

    Built from what the dispatcher saw (exit code, a problem in the transcript,
    the runner's own last words). Never a bare "runner exited": with nothing
    else to go on it says the cause is unconfirmed and names the exit code.
    """
    parts = [p for p in (detail, missing_detail) if p]
    if exit_code not in (0, None):
        return f"runner exited {exit_code}" + (f": {'; '.join(parts)}" if parts else
                                               "; no transcript reason was reported, so the cause is unconfirmed")
    if parts:
        return "; ".join(parts)
    exit_words = "exit 0" if exit_code == 0 else "exit code not reported"
    return (f"runner finished ({exit_words}) without recording a result for this case; "
            "no transcript reason was reported, so the cause is unconfirmed")


async def _close(db, run: UatRun) -> None:
    """Every leg of this round is done: retry, wait for a build, or review.

    One more round when the runner died before finishing cases (once, the
    infrastructure retry). Waiting when cases wait for a deploy, rechecked by
    the dispatcher, until UAT_BUILD_WAIT_HOURS have passed; then the review
    opens with those cases listed as waiting.
    """
    from datetime import timedelta

    run.cost_usd = round(sum(float(l.get("cost_usd") or 0) for l in run.legs.values()), 4)
    results = await uat_run_repository.results_for_run(db, run.id)
    latest = latest_by_case(results)
    skipped, unresolved = await _skips(db, run, latest)
    run.counts = counts(results, skipped, unresolved)
    # A skipped case waits for nothing and is never retried, whatever an
    # earlier round recorded for it.
    code_of = {cid: (r.not_run or {}).get("code") for cid, r in latest.items()
               if r.status == "not_run" and cid not in skipped}
    waiting = sorted(c for c, code in code_of.items() if code == "waiting_for_build")
    aborted = sorted(c for c, code in code_of.items() if code == "run_aborted")
    failed = [n for n, l in run.legs.items() if l.get("status") == "failed"]
    now = utcnow()
    if run.status == "running":
        run.lease = None
        waited_out = run.waiting_since is not None and (
            now - _aware(run.waiting_since) >= timedelta(hours=settings.uat_build_wait_hours))
        if run.routing and len(skipped) == len(run.routing):
            # Nothing for the runner or a reviewer: no review, no comment, no
            # transition. Not cancelled, so the next sweep does not queue
            # this plan version again.
            run.status = "nothing_to_run"
            run.status_reason = (f"all {len(skipped)} case(s) already passed; nothing for the runner")
        elif aborted and run.rounds < 2:
            run.status = "queued"
            run.not_before = now
            run.status_reason = f"retrying {len(aborted)} case(s) the runner did not finish"
        elif waiting and not waited_out:
            run.waiting_since = run.waiting_since or now
            run.status = "waiting_for_build"
            run.not_before = now + timedelta(minutes=settings.uat_build_recheck_min)
            repos = sorted({(latest[c].not_run or {}).get("detail", "").split(":")[0] for c in waiting} - {""})
            run.status_reason = f"{len(waiting)} case(s) wait for a deploy" + (
                f" of {', '.join(repos)}" if repos else "")
            wrong = [w for b in run.builds or [] for w in b.get("wrong_build") or []]
            if wrong:
                run.status_reason += " (" + "; ".join(dict.fromkeys(wrong)) + ")"
        else:
            run.status = "awaiting_review"
            reasons = []
            if failed:
                reasons.append("runner failed on " + ", ".join(
                    f"{n} (exit {run.legs[n].get('exit_code')})" for n in failed))
            if waiting:
                reasons.append(f"{len(waiting)} case(s) still waiting for a deploy after "
                               f"{settings.uat_build_wait_hours}h")
            run.status_reason = "; ".join(reasons) or None
    await uat_run_repository.save(db, run)


def _aware(dt):
    from datetime import timezone
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
