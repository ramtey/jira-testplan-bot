"""Sign-off deploy check: is each repo's fix on the environment a sign-off depends on?

A ticket is signed off at two moments: passed to UAT (the UAT review's
Approve & post, the workflow's Pass to UAT, the pass-ticket script), and moved
to Ready for Release (the pass-ticket script). Each depends on an environment:

* **uat**: the environments the tester tested in. The review panel uses the
  runner's (``UAT_TEST_ENV``, integ); the Pass to UAT form uses its "Tested in"
  chips (Integ by default).
* **release**: staging or prod. The fix must be on staging, or already on prod.

The answer comes from a deployment read (``uat_runs.read_ticket_builds``),
never from a comment. Per repo it is one of:

* ``deployed``: every copy read in the environment contains the fix;
* ``not_deployed``: a read shows a copy without it (or the PR is not merged);
* ``unconfirmed``: a read failed or could not compare. Shown as "couldn't
  confirm deploy", never as deployed: the repo's recurring bug class is a
  failed lookup stated as a fact (memory ``transient-failure-stated-as-fact``);
* ``not_checked``: no deploy source is recorded for the repo in that
  environment. Said in the row, but not a warning: the bot has nothing to
  read, and most mobile repos are in this state on every ticket;
* ``not_applicable``: app-store builds (ios, android) are not deployed to an
  environment, and neither is a monorepo's Expo/React Native app: a change
  only in one (``target["mobile_app"]``, SK-3488) is noted as a
  local/TestFlight mobile build, while a mixed change still checks the rest;
* ``wrong_build`` (uat on integ only, n30): the fix may be there, but integ
  runs a build from another branch line (``featureforms-reskin-climb-c78477f``,
  not ``dev-…``), so results may not reflect the fix (``build_line``). A tag
  whose line cannot be told is never this: it says "couldn't confirm".

``not_deployed``, ``wrong_build`` and ``unconfirmed`` make the check a warning that needs an
explicit "proceed anyway", recorded with who and when
(``record_override``). Nothing here blocks silently or moves a ticket.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any, Iterable

from .config import settings
from .db.base import utcnow

logger = logging.getLogger(__name__)

STEPS = ("uat", "release")
FAMILIES = ("integ", "staging", "prod")
STEP_LABELS = {"uat": "Pass to UAT", "release": "Ready for Release"}
NEEDS_CONFIRMATION = ("not_deployed", "unconfirmed", "wrong_build")
APP_STORE_PLATFORMS = ("ios", "android")

OVERRIDES_COLLECTION = "deploy_check_overrides"

# A Pass to UAT can proceed on a check read this recently, so the form's own
# read is not repeated while the tester waits. Deploys only add commits, so a
# fresh "deployed" stays true; anything else needs a confirmation anyway.
_CACHE_TTL_S = 120.0
_cache: dict[str, tuple[float, dict]] = {}


def env_family(label: str | None) -> str | None:
    """``integ`` / ``staging`` / ``prod`` for a deploy-source label, or None.

    Labels are whatever the source is keyed by: ``integ``, ``integ-west``,
    ``staging-east``, ``ss-prod-west``, ``integ (skysights-api)``, or
    ``<env>.<cluster>`` (fnf-deployments: ``integ.integ-west``), where the
    environment is the part before the dot: ``dev.integ-west`` is a dev copy
    running on the integ cluster, not integ.
    """
    text = re.sub(r"\(.*?\)", "", str(label or "")).strip().lower()
    if "." in text:
        text = text.split(".", 1)[0]
    if re.search(r"(?:^|[^a-z])integ|(?:^|[^a-z])int(?:$|[^a-z])", text):
        return "integ"
    if "stag" in text:
        return "staging"
    if re.search(r"prod|(?:^|[^a-z])prd(?:$|[^a-z])", text):
        return "prod"
    return None


def families_for(step: str, envs: Iterable[str] | None = None) -> list[str]:
    """The environment families a step depends on.

    ``envs`` (the Pass to UAT form's chips, or labels like ``integ-west``)
    wins for ``uat``; without it, ``UAT_TEST_ENV``, then integ.
    """
    if step == "release":
        return ["staging", "prod"]
    chosen = [env_family(e) for e in (envs or [])]
    if not any(chosen):
        chosen = [env_family(e) for e in (settings.uat_test_env or "").split(",")]
    out = [f for f in FAMILIES if f in chosen]
    return out or ["integ"]


def _short(repo: str | None) -> str:
    return str(repo or "").rsplit("/", 1)[-1]


def _sha(commit: str | None) -> str:
    return str(commit or "")[:7]


def _runs(d: dict) -> str:
    return d.get("tag") or _sha(d.get("deployed_commit")) or "an unreadable build"


def _family_state(target: dict, family: str) -> dict:
    """One repo in one environment family."""
    copies = [d for d in target.get("deploy") or []
              if env_family(d.get("env")) == family and d.get("ships") is not False]
    if not copies:
        return {"state": "not_checked", "copies": []}
    missing = [d for d in copies if not d.get("error") and d.get("included") is False]
    unknown = [d for d in copies if d.get("error") or d.get("included") is None]
    if missing:
        state = "not_deployed"
    elif unknown:
        state = "unconfirmed"
    else:
        state = "deployed"
    return {"state": state, "copies": copies, "missing": missing, "unknown": unknown}


def _where(copies: list[dict], family: str) -> str:
    """``integ runs X`` or ``integ-west runs X; integ-east runs Y``."""
    seen, parts = set(), []
    for d in copies:
        label = d.get("env") if len(copies) > 1 else family
        part = f"{label} runs {_runs(d)}"
        if part not in seen:
            seen.add(part)
            parts.append(part)
    return "; ".join(parts)


def _unknown_reason(copies: list[dict]) -> str:
    reasons = []
    for d in copies:
        # Every compare that runs records its own detail; none means none ran.
        why = d.get("error") or d.get("detail") or "no PR of this ticket was compared with this build"
        if why not in reasons:
            reasons.append(why)
    return "; ".join(reasons)


def _dirs(mobile: dict) -> str:
    return ", ".join(d or "the repo root" for d in mobile.get("dirs") or []) or "a mobile app"


def _pr_why(p: dict) -> str:
    if p.get("reason"):
        return p["reason"]
    return "linked to the ticket" if not p.get("match") else f"matched on its {p['match']}"


def match_lines(target: dict) -> tuple[list[dict], list[str]]:
    """``(matched, lines)``: which PRs the check treats as this ticket's fix in
    one repo, and why (``build_targets.match_ticket_reason``), e.g.
    "matched files-ui #528 (branch starts with SK-2435)". A PR set aside
    (another ticket's) is said too, so a reader sees it was not missed."""
    g = target.get("gate") or {}
    name, commit = _short(target.get("repo")), target.get("commit")
    gate = [p for p in (g.get("prs") if g.get("prs") is not None else [g.get("pr")]) if p]
    matched = [{"repo": target.get("repo"), "number": p.get("number"), "url": p.get("url"),
                "match": p.get("match"), "reason": _pr_why(p), "status": p.get("status"),
                "sha": p.get("sha"), "checked": bool(commit) and p.get("sha") == commit}
               for p in gate]
    lines = []
    if matched:
        parts = [f"#{m['number']} ({m['reason']})" for m in matched]
        line = f"matched {name} " + ", ".join(parts)
        if g.get("verified") is False:
            line += "; none is tagged with the ticket key, so this is an open question"
        checked = [m for m in matched if m["checked"]]
        if len(matched) > 1 and checked:
            line += f"; checked #{checked[0]['number']}'s commit {_sha(commit)}, the newest"
        lines.append(line)
    for p in g.get("set_aside") or []:
        if p:
            lines.append(f"set aside {name} #{p.get('number')} ({_pr_why(p)})")
    return matched, lines


def _repo_entry(target: dict, build: dict | None, families: list[str], step: str,
                read_errors: list[str]) -> dict:
    """One repo: its overall ``state``, the ``lines`` a person must confirm and
    the ``notes`` that are only said."""
    repo, commit = target.get("repo"), target.get("commit")
    name, sha = _short(repo), _sha(commit)
    matched, match = match_lines(target)
    out = {"repo": repo, "commit": commit, "platform": target.get("platform"),
           "families": families, "envs": {}, "lines": [], "notes": [],
           "matched": matched, "match": match}

    def done(state: str, line: str | None = None) -> dict:
        if line:
            (out["lines"] if state in NEEDS_CONFIRMATION else out["notes"]).append(line)
        return {**out, "state": state}

    if (build or {}).get("status") == "pr_not_merged":
        return done("not_deployed", f"{name}: {(build or {}).get('detail') or 'a PR is not merged'}, "
                                    "so the fix is on no environment")
    if (build or {}).get("open_prs"):
        out["notes"].append(build["open_prs"])
    if target.get("platform") in APP_STORE_PLATFORMS:
        return done("not_applicable")
    if not matched and (target.get("gate") or {}).get("set_aside"):
        return done("not_checked", f"{name}: no linked PR is this ticket's change, so its deploy "
                                   "was not checked")
    mobile = target.get("mobile_app") or {}
    if mobile.get("only"):
        # SK-3488: an Expo/React Native app inside a monorepo (apps/agent-coach)
        # reaches testers as a local or TestFlight build; the repo's container
        # deploys never carry it.
        return done("not_applicable", f"{name}: the change is only in the mobile app "
                                      f"({_dirs(mobile)}), which ships as a local/TestFlight mobile "
                                      "build, not a deploy, so no deploy was checked")
    if mobile.get("changed"):
        out["notes"].append(f"{name}: the mobile app part of the change ({_dirs(mobile)}) ships as a "
                            "local/TestFlight mobile build; the deploy check covers the rest")
    if not commit:
        return done("unconfirmed", f"couldn't confirm deploy of {name}: no merge commit to look for")

    per = {f: _family_state(target, f) for f in families}
    out["envs"] = {f: {"state": s["state"],
                       "deployed": [{"env": d.get("env"), "tag": d.get("tag"),
                                     "deployed_commit": d.get("deployed_commit"),
                                     "included": d.get("included"), "error": d.get("error"),
                                     "detail": d.get("detail")}
                                    for d in s["copies"]]}
                   for f, s in per.items()}

    moved = next((d["moved"] for s in per.values() for d in s["copies"] if d.get("moved")), None)
    if moved:
        out["notes"].append(f"{name} fix {sha} {moved}")
    for f, s in per.items():
        for d in s["copies"]:
            if d.get("included") is True and d.get("detail"):
                out["notes"].append(f"{name} fix {sha} is on {d.get('env') or f} under another commit "
                                    f"({d['detail']})")

    def no_source(fams: list[str]) -> tuple[str, str]:
        where = " or ".join(fams)
        if read_errors:
            return "unconfirmed", (f"couldn't confirm deploy of {name} fix {sha} on {where}: "
                                   f"{read_errors[0]}")
        return "not_checked", f"{name} fix {sha}: no {where} deploy source is recorded, so its deploy was not checked"

    def unknown(f: str) -> str:
        return (f"couldn't confirm deploy of {name} fix {sha} on {f}: "
                f"{_unknown_reason(per[f]['unknown'])}")

    if step == "release":
        # Either environment is enough: on staging for the release, or
        # already on prod.
        if any(per[f]["state"] == "deployed" for f in families):
            return done("deployed")
        read = [f for f in families if per[f]["state"] != "not_checked"]
        if not read:
            return done(*no_source(families))
        if all(per[f]["state"] == "not_deployed" for f in read):
            where = "; ".join(_where(per[f]["missing"], f) for f in read)
            return done("not_deployed", f"{name} fix {sha} is not on {' or '.join(read)} ({where})")
        return done("unconfirmed", unknown(next(f for f in read if per[f]["state"] == "unconfirmed")))

    # uat: every environment the tester tested in.
    rank = {"deployed": 0, "not_checked": 1, "unconfirmed": 2, "wrong_build": 3, "not_deployed": 4}
    state = "deployed"
    for f in families:
        s = per[f]
        fs, line = s["state"], None
        if fs == "not_deployed":
            line = f"{name} fix {sha} is not on {f} ({_where(s['missing'], f)})"
        elif fs == "unconfirmed":
            line = unknown(f)
        elif fs == "not_checked":
            fs, line = no_source([f])
        if line:
            (out["lines"] if fs in NEEDS_CONFIRMATION else out["notes"]).append(line)
        if rank[fs] > rank[state]:
            state = fs
    if "integ" in families and per["integ"]["copies"]:
        # n30: which branch line integ's build comes from. Said even when the
        # fix is missing, since it is why; the state changes only when the
        # fix reads as there (or was not checked).
        from . import build_line

        checks = build_line.for_target(target, per["integ"]["copies"])
        out["build_line"] = [{k: c[k] for k in ("env", "tag", "line", "state")} for c in checks]
        out["wrong_build"] = build_line.wrong(checks)
        if out["wrong_build"] and rank["wrong_build"] > rank[state]:
            state = "wrong_build"
            out["lines"] += out["wrong_build"]
        else:
            # The fix already reads as missing (or the read failed): that is
            # what to confirm; the branch line is said as the why.
            out["notes"] += out["wrong_build"]
    return {**out, "state": state}


def evaluate(builds: dict, step: str, envs: Iterable[str] | None = None) -> dict:
    """The check for one step, from a ``read_ticket_builds`` payload.

    ``status`` is ``ok`` (nothing to confirm), ``warning`` (a read shows a fix
    missing, or integ on another branch's build: ``wrong_build`` lists those)
    or ``unconfirmed`` (a read failed). ``lines`` are what the person
    must confirm; ``notes`` are said but need nothing.
    """
    if step not in STEPS:
        raise ValueError(f"step must be one of {', '.join(STEPS)}")
    families = families_for(step, envs)
    out: dict[str, Any] = {"step": step, "step_label": STEP_LABELS[step], "families": families,
                           "checked_at": utcnow().isoformat(), "repos": [], "lines": [],
                           "notes": [], "match": [], "status": "ok", "needs_confirmation": False,
                           "wrong_build": []}
    if builds.get("dev_status_unavailable"):
        out.update(status="unconfirmed", needs_confirmation=True,
                   lines=["couldn't confirm deploy: the ticket's PRs could not be read from Jira"])
        return out
    targets = builds.get("targets") or []
    if not targets:
        out["notes"].append("no code PR is linked, so there is no deploy to check")
        return out
    by_repo = {b.get("repo"): b for b in builds.get("builds") or []}
    errors = [e for e in builds.get("deploy_errors") or [] if e]
    for t in targets:
        entry = _repo_entry(t, by_repo.get(t.get("repo")), families, step, errors)
        out["repos"].append(entry)
        out["lines"] += entry["lines"]
        out["notes"] += entry["notes"]
        out["match"] += entry["match"]
        out["wrong_build"] += [w for w in entry.get("wrong_build") or [] if w not in out["wrong_build"]]
    states = {r["state"] for r in out["repos"]}
    if states & {"not_deployed", "wrong_build"}:
        out["status"] = "warning"
    elif "unconfirmed" in states:
        out["status"] = "unconfirmed"
    out["needs_confirmation"] = out["status"] != "ok"
    return out


def failed(step: str, envs: Iterable[str] | None, reason: str) -> dict:
    """The check when the read itself failed: unconfirmed, never ok."""
    return {"step": step, "step_label": STEP_LABELS.get(step, step),
            "families": families_for(step, envs), "checked_at": utcnow().isoformat(),
            "repos": [], "notes": [], "match": [], "status": "unconfirmed", "needs_confirmation": True,
            "wrong_build": [], "lines": [f"couldn't confirm deploy: {reason}"]}


async def check(ticket_key: str, step: str, envs: Iterable[str] | None = None, *,
                jira=None, use_cache: bool = False) -> dict:
    """Read the ticket's deploy state now and evaluate ``step``. Never raises
    for a failed read: that is an ``unconfirmed`` check."""
    from .services import uat_runs

    key = ticket_key.upper()
    envs = list(envs or [])
    cached = _cache.get(key) if use_cache else None
    if cached and time.monotonic() - cached[0] < _CACHE_TTL_S:
        builds = cached[1]
    else:
        try:
            builds = await uat_runs.read_ticket_builds(key, jira=jira)
        except Exception as exc:
            logger.warning("deploy check read failed for %s: %s", key, exc)
            return {**failed(step, envs, f"the deploy state could not be read ({type(exc).__name__})"),
                    "ticket_key": key}
        _cache[key] = (time.monotonic(), builds)
        if not builds.get("dev_status_unavailable"):
            from .services import integ_waits

            db = integ_waits.current_db()
            if db is not None:
                await integ_waits.safely(integ_waits.observe, db, key, builds.get("builds") or [],
                                         source="deploy_check", jira=jira)
    return {**evaluate(builds, step, envs), "ticket_key": key}


def clear_cache() -> None:
    _cache.clear()


def comment_line(result: dict | None, override: dict | None = None) -> str | None:
    """One plain line for a Jira comment posted while the warning was active."""
    if not result or result.get("status") == "ok" or not result.get("lines"):
        return None
    what = "; ".join(result["lines"])
    head = "Deploy check" if result.get("status") == "warning" else "Deploy check (couldn't confirm)"
    line = f"{head}: {what}."
    if override:
        # A name, never an email: this line is copied into team-facing summaries.
        who = (override.get("actor") or {}).get("name") or "The tester"
        at = str(override.get("at") or "")[:16].replace("T", " ")
        line += f" {who} chose to proceed anyway" + (f" at {at} UTC" if at else "") + "."
    return line


async def record_override(db, *, ticket_key: str, result: dict, route: str,
                          reason: str | None = None, run_id: int | None = None,
                          actor: dict | None = None) -> dict:
    """Record a person's "proceed anyway" over an active warning.

    Who comes from ``QA_ACTOR_EMAIL`` (``human_actor``) unless given. The row
    is returned whether or not it could be saved; ``saved`` says which, so a
    failed write is reported rather than read as recorded.
    """
    if actor is None:
        from .repositories import case_result_repository
        actor = await case_result_repository.human_actor(db)
    row = {"ticket_key": ticket_key.upper(), "step": result.get("step"),
           "families": result.get("families"), "status": result.get("status"),
           "lines": result.get("lines") or [], "match": result.get("match") or [],
           "checked_at": result.get("checked_at"),
           "route": route, "run_id": run_id, "reason": (reason or "").strip() or None,
           "actor": actor, "at": utcnow().isoformat()}
    try:
        await db[OVERRIDES_COLLECTION].insert_one(dict(row))
        row["saved"] = True
    except Exception as exc:
        logger.warning("could not record the deploy-check override on %s: %s", ticket_key, exc)
        row["saved"] = False
        row["save_error"] = f"{type(exc).__name__}: {exc}"
    return row
