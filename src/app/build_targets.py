"""Which build a case runs against, and how a tester proves it holds the change.

Evidence rule B puts a check in front of every case that needs a running
build. Until this module that check was one sentence for every case on every
ticket: "confirm this environment runs merged commit <the newest merge> — read
the deployment repo's image tag, the ArgoCD app's image, or the running pod's
image". Two plans showed what that costs, and none of it is specific to them:

* **One commit for every repo.** A ticket that changed a backend and an iOS app
  named the iOS merge commit in the backend's deploy check, because the newest
  merge across all PRs won. A correctly deployed backend would read as blocked.
  Each repo has its own merge commit, and a case is checked against the repos
  it exercises.
* **An exact tag instead of containment.** The plan copied the image tag from a
  deployments-repo PR (a deploy that happened once) into the case. The
  environment was by then running a later master build that contained the
  merge, which is correct. A build passes when its commit *contains* the merge
  commit, an ancestor check, whatever the tag is called.
* **The wrong platform.** Every case of an iOS-only change started by checking a
  container image or an ArgoCD app, neither of which exists for an iOS app. An
  app build is checked by the installed app's version and the commit it was
  built from.

This module decides, per repo, what platform it ships on and how a tester reads
what is running, and builds the check step for a case from the repos that case
exercises. It also finds where builds and pipelines are recorded when no one
configured it: a deployments repo (a ticket PR into one, ``DEPLOYMENTS_REPOS``,
or the repos ``DEPLOY_STATE_SOURCES`` already points at) holds each service's
per-environment values file and, on some teams, its CI pipeline.

As everywhere in the evidence checks, "could not read" stays distinct from
"no": a value this module could not find is left out of the step, never guessed.
"""

from __future__ import annotations

import logging
import posixpath
import re
from typing import Iterable

logger = logging.getLogger(__name__)

PLATFORMS = ("backend", "ios", "android", "web", "unknown")

#: Surfaces map to the platforms a case on them can exercise.
_SURFACE_PLATFORMS = {
    "mobile": ("ios", "android"),
    "backend_http": ("backend",),
    "web_ui": ("web",),
}


# ---------------------------------------------------------------------------
# Platform
# ---------------------------------------------------------------------------

_WEB_MARKERS = re.compile(
    r"(^|/)(next\.config\.[cm]?[jt]s|vite\.config\.[cm]?[jt]s|angular\.json|svelte\.config\.[jt]s"
    r"|nuxt\.config\.[jt]s|remix\.config\.[jt]s|astro\.config\.mjs|gatsby-config\.[jt]s"
    r"|public/index\.html|src/index\.html)$"
)
_BACKEND_MARKERS = re.compile(
    r"(^|/)(Dockerfile[^/]*|serverless\.ya?ml|Procfile|go\.mod|pom\.xml|[^/]+\.csproj|manage\.py"
    r"|stack\.ya?ml|template\.ya?ml)$"
)


def detect_platform(tree: Iterable[str], changed: Iterable[str] = ()) -> str:
    """``ios``, ``android``, ``web``, ``backend`` or ``unknown`` for a repo.

    Read from the repo tree when there is one, else from the changed files.
    An app project wins over a Dockerfile: an iOS repo with a tooling image is
    still shipped to testers as an app build.
    """
    paths = list(tree) or list(changed)
    changed = list(changed)
    if any(p.endswith(".xcodeproj/project.pbxproj") or posixpath.basename(p) in ("project.yml", "Package.swift")
           for p in paths) and any(p.endswith((".swift", ".m", ".mm")) for p in paths + changed):
        return "ios"
    if not tree and any(p.endswith((".swift", ".m", ".xib", ".storyboard")) for p in changed):
        return "ios"
    if any(posixpath.basename(p) == "AndroidManifest.xml" for p in paths):
        return "android"
    if any(_WEB_MARKERS.search(p) for p in paths):
        return "web"
    if any(_BACKEND_MARKERS.search(p) for p in paths):
        return "backend"
    if any(p.endswith((".tsx", ".jsx", ".vue", ".svelte")) for p in changed):
        return "web"
    if any(p.endswith((".ts", ".js", ".py", ".go", ".cs", ".java", ".rb")) for p in changed):
        return "backend"
    return "unknown"


# ---------------------------------------------------------------------------
# App versions — what an app build at the merge commit reports
# ---------------------------------------------------------------------------

_VERSION_KEY = re.compile(r"\bMARKETING_VERSION\s*[=:]\s*[\"']?([0-9][0-9A-Za-z.\-]*)")
_BUILD_KEY = re.compile(r"\bCURRENT_PROJECT_VERSION\s*[=:]\s*[\"']?([0-9][0-9A-Za-z.\-]*)")
_BUNDLE_KEY = re.compile(r"\bPRODUCT_BUNDLE_IDENTIFIER\s*[=:]\s*[\"']?([A-Za-z0-9.\-_$(){}]+)")
_GRADLE_NAME = re.compile(r"\bversionName\s*=?\s*[\"']([^\"']+)[\"']")
_GRADLE_CODE = re.compile(r"\bversionCode\s*=?\s*(\d+)")
_GRADLE_APP_ID = re.compile(r"\bapplicationId\s*=?\s*[\"']([^\"']+)[\"']")


def _vkey(v: str) -> tuple:
    return tuple(int(x) if x.isdigit() else -1 for x in re.split(r"[.\-]", v))


def version_files(tree: Iterable[str], platform: str) -> list[str]:
    """The files an app's version is set in, most authoritative first."""
    tree = list(tree)
    if platform == "ios":
        # project.pbxproj is what Xcode builds and what fastlane's
        # get_version_number reads; project.yml (XcodeGen) is its source when
        # the project is generated, and may only carry a base value.
        pbx = sorted((p for p in tree if p.endswith(".xcodeproj/project.pbxproj")
                      and "Pods/" not in p), key=len)
        yml = sorted((p for p in tree if posixpath.basename(p) == "project.yml"), key=len)
        return pbx[:1] + yml[:1]
    if platform == "android":
        return sorted((p for p in tree if re.search(r"(^|/)app/build\.gradle(\.kts)?$", p)), key=len)[:1] or \
            sorted((p for p in tree if posixpath.basename(p) in ("build.gradle", "build.gradle.kts")), key=len)[:2]
    if platform == "web":
        return ["package.json"] if "package.json" in tree else []
    return []


def parse_app_version(platform: str, files: dict[str, str]) -> dict | None:
    """``{"version", "build", "bundle_ids", "file"}`` from the files read, or None.

    For iOS the highest MARKETING_VERSION in the first file that sets one: test
    and extension targets often keep Xcode's 1.0.0 beside the app's real one.
    """
    for path, text in files.items():
        text = text or ""
        if platform == "ios":
            versions = [v for v in _VERSION_KEY.findall(text) if "$" not in v]
            if not versions:
                continue
            builds = [b for b in _BUILD_KEY.findall(text) if "$" not in b]
            bundles = sorted({b.strip("\"'") for b in _BUNDLE_KEY.findall(text)
                              if "$" not in b and not re.search(r"tests?$", b, re.I)})
            return {"version": max(versions, key=_vkey),
                    "build": max(builds, key=_vkey) if builds else None,
                    "bundle_ids": bundles, "file": path}
        if platform == "android":
            name = _GRADLE_NAME.search(text)
            if not name:
                continue
            code = _GRADLE_CODE.search(text)
            app = _GRADLE_APP_ID.search(text)
            return {"version": name.group(1), "build": code.group(1) if code else None,
                    "bundle_ids": [app.group(1)] if app else [], "file": path}
        if platform == "web":
            m = re.search(r'"version"\s*:\s*"([^"]+)"', text)
            if m:
                return {"version": m.group(1), "build": None, "bundle_ids": [], "file": path}
    return None


# ---------------------------------------------------------------------------
# Deployments repos — where builds and pipelines are recorded
# ---------------------------------------------------------------------------

_DEPLOY_FILE = re.compile(r"(^|/)(values[^/]*\.ya?ml|Chart\.ya?ml|kustomization\.ya?ml|[^/]+\.tfvars)$")


def short_name(repo: str) -> str:
    return (repo or "").rsplit("/", 1)[-1]


def is_deployments_repo(repo: str, changed: Iterable[str], configured: Iterable[str] = ()) -> bool:
    """A repo that records deployments rather than holding code that ships.

    Configured repos always are. Otherwise a PR into it changes only
    deployment files (values files, charts, kustomizations, tfvars), or the
    repo is named for it (``*-deployments``, ``gitops``).
    """
    if repo in set(configured):
        return True
    name = short_name(repo).lower()
    if re.search(r"deploy|gitops|argocd|helm-?charts", name):
        return True
    changed = [c for c in changed if c]
    return bool(changed) and all(_DEPLOY_FILE.search(c) for c in changed)


def find_deploy_values(tree: Iterable[str], repo_name: str) -> dict[str, str]:
    """``{env: path}`` for a service's per-environment values files.

    The common layout is ``<team>/<service>/<env>/values.yaml``. Pipeline
    definitions sit under a ``pipelines`` directory and are not deployments.
    """
    out: dict[str, str] = {}
    pat = re.compile(rf"(?:^|/){re.escape(repo_name)}/([^/]+)/values\.ya?ml$")
    for p in tree:
        if "/pipelines/" in f"/{p}" or "/_" in f"/{p}":
            continue
        m = pat.search(p)
        if m:
            out.setdefault(m.group(1), p)
    return dict(sorted(out.items()))


def find_pipeline_files(tree: Iterable[str], repo_name: str) -> list[str]:
    """CI pipeline definitions for a service kept in a deployments repo.

    ``<team>/pipelines/<service>/values.yaml`` (an Argo Workflows pipeline
    chart), or any YAML under a ``pipelines``/``workflows`` directory named for
    the service.
    """
    pat = re.compile(rf"(?:^|/)(?:pipelines|workflows|ci)/(?:[^/]+/)*{re.escape(repo_name)}"
                     rf"(?:/[^/]+|\.ya?ml)$")
    return sorted(p for p in tree if pat.search(p) and p.endswith((".yaml", ".yml")))


def find_sibling_pipelines(tree: Iterable[str], repo_name: str) -> list[str]:
    """Pipelines for the repo's other apps: ``<team>/pipelines/<repo>-<app>/values.yaml``.

    n40 / SK-3463: skyslope/agent-calculator ships four images, each with its
    own pipeline (``agent-calculator`` builds apps/server,
    ``agent-calculator-web`` apps/web, and so on). The values directory named
    exactly for the repo is only the API; a web change runs in
    ``agent-calculator-web``. Read from the tree, so a repo whose name matches
    still never needs a code search.
    """
    pat = re.compile(rf"(?:^|/)pipelines/{re.escape(repo_name)}(?:-[^/]+)?/values\.ya?ml$")
    return sorted(p for p in tree if pat.search(p))


def names_repo(text: str, repo_name: str) -> bool:
    """Whether a pipeline file is triggered by ``repo_name`` (not just near it)."""
    return bool(re.search(rf"(?:repoName|repo|repository|repo_name)\s*:\s*[\"']?(?:[\w.-]+/)?"
                          rf"{re.escape(repo_name)}[\"']?\s*$", text or "", re.M))


# ---------------------------------------------------------------------------
# Services a code repo ships under another name
# ---------------------------------------------------------------------------
#
# SK-3059 / SK-2835: skyslope/broker-wrapped ships as the images
# ``skysights-api`` (apps/broker-wrapped-api/Dockerfile) and
# ``skysights-admin-ui``. Nothing in the deployments repo is named
# "broker-wrapped" except the pipeline trigger (``repoName: broker-wrapped``),
# so a name match found no deployment source, and the plan fell back to a
# ticket comment that said "not deployed yet" — which stayed authoritative
# after the change shipped. The pipeline that builds a repo names the image
# (``harborRepoName``), the Argo app (``app-name``) and the Dockerfile; the
# app's per-environment values files carry the tag.

_PIPE_KEY_RE = re.compile(r"^\s*-?\s*(harborRepoName|app-name|dockerfile|subfolder-path|argocdLink)\s*:\s*"
                          r"[\"']?([^\"'\s#]+)", re.M)
# The Argo app a pipeline links to: ``...resource=name%3A*.digisign-api`` or ``name:*.x``.
_ARGO_APP_RE = re.compile(r"name(?:%3A|:)\*?\.?([A-Za-z0-9][A-Za-z0-9_.-]*)", re.I)
_API_NAME = re.compile(r"(?:^|[-_/])(?:api|server|backend|gateway|service|svc|worker)(?:$|[-_/])", re.I)
_FUNCTIONS_NAME = re.compile(r"(?:^|[-_/])(?:functions?|lambdas?|cloud-functions)(?:$|[-_/])", re.I)
_WEB_NAME = re.compile(r"(?:^|[-_/])(?:ui|web|frontend|site|portal|dashboard|spa|www|admin-ui)(?:$|[-_/])", re.I)

#: What a deployable is called in a build check, by kind.
DEPLOYABLE_KIND_LABEL = {"api": "API container", "web": "web app container", "service": "container",
                         "functions": "serverless functions deploy"}


def deployable_kind(*names: str | None) -> str:
    """``api``, ``web`` or ``service`` from a service, image or directory name."""
    joined = " ".join(n for n in names if n)
    for n in names:
        if n and _FUNCTIONS_NAME.search(posixpath.basename(n.rstrip("/")) or n):
            return "functions"
    for n in names:
        if n and _WEB_NAME.search(posixpath.basename(n.rstrip("/")) or n):
            return "web"
    for n in names:
        if n and _API_NAME.search(posixpath.basename(n.rstrip("/")) or n):
            return "api"
    return "web" if _WEB_NAME.search(joined) else "api" if _API_NAME.search(joined) else "service"


def parse_service_pipeline(text: str, path: str) -> list[dict]:
    """The services a pipeline definition builds: ``[{"service", "image", "dockerfile", "context"}]``.

    The service is the Argo app it deploys (``app-name``), else the image
    (``harborRepoName``), else the pipeline's directory name.
    """
    found: dict[str, list[str]] = {}
    for k, v in _PIPE_KEY_RE.findall(text or ""):
        if "{{" in v:
            continue
        found.setdefault(k, [])
        if v not in found[k]:
            found[k].append(v)
    image = (found.get("harborRepoName") or [None])[0]
    names = found.get("app-name") or ([image] if image else [posixpath.basename(posixpath.dirname(path))])
    dockerfile = (found.get("dockerfile") or [None])[0]
    context = posixpath.dirname(dockerfile.lstrip("./")) if dockerfile else None
    if not context and found.get("subfolder-path"):
        # A monorepo pipeline builds from a folder (``subfolder-path:
        # docs/apidocs``) with no dockerfile key: that folder is the context.
        context = found["subfolder-path"][0].strip("./").strip("/") or None
    out = [{"service": n, "image": image or n, "dockerfile": dockerfile, "context": context or None,
            "kind": deployable_kind(n, context)} for n in names if n]
    if not found.get("app-name") and out:
        # The image may be named after an old repo (``digisign.apidocs``) while
        # its values live under the Argo app's name (``digisign-api``). Offer
        # that name too, as an alias tried only when the image name has no
        # values directory.
        for link in found.get("argocdLink") or []:
            m = _ARGO_APP_RE.search(link)
            if m and m.group(1) not in names:
                out.append({**out[0], "service": m.group(1), "alias_of": out[0]["service"],
                            "kind": deployable_kind(m.group(1), context)})
                break
    return out


_NON_SHIPPING = re.compile(r"(^|/)(docs?|\.github)/|\.(md|mdx|txt)$|(^|/)(AGENTS|CLAUDE|README|CHANGELOG)[^/]*$", re.I)


def ships_change(context: str | None, changed: Iterable[str], service: str | None = None) -> bool | None:
    """Whether a deployable built from ``context`` carries any of ``changed``.

    True when a changed file is under its directory; False when every
    shipping file is under a sibling directory (another app in the same
    monorepo); None when it cannot be told (root lockfiles, shared packages,
    no context known) — never guessed either way.
    """
    ctx_dir = (context or "").strip("/")
    # A file under the build context ships, even when the context itself sits
    # under docs/ (a service built from docs/apidocs); its prose files don't.
    files = [f for f in changed if f and (not _NON_SHIPPING.search(f) or (
        ctx_dir and f.startswith(ctx_dir + "/") and not _NON_SHIPPING.search(f[len(ctx_dir) + 1:])))]
    if not context:
        # One shared Dockerfile built per app (``--build-arg APP=<name>``):
        # a changed file in a directory named for the service ships in it.
        if service and any(f"/{service}/" in f"/{f}" for f in files):
            return True
        return None
    ctx = context.strip("/")
    if any(f.startswith(ctx + "/") for f in files):
        return True
    parent = posixpath.dirname(ctx)
    if files and parent and all(f.startswith(parent + "/") and not f.startswith(ctx + "/") for f in files):
        return False
    return None


def deployables_from_paths(changed: Iterable[str]) -> list[dict]:
    """The app directories a monorepo change ships from: ``[{"context", "kind"}]``.

    One entry per ``apps/<name>``-style directory with a shipping file in
    it; empty when the repo is not laid out that way.
    """
    dirs: list[str] = []
    for f in changed:
        if not f or _NON_SHIPPING.search(f):
            continue
        m = re.match(r"^((?:apps|services|packages/apps|cmd)/[^/]+)/", f)
        if m and m.group(1) not in dirs:
            dirs.append(m.group(1))
    return [{"context": d, "kind": deployable_kind(d), "service": posixpath.basename(d)} for d in sorted(dirs)]


def deployable_from_paths(changed: Iterable[str]) -> dict | None:
    """The one app directory a change ships from, when there is exactly one."""
    found = deployables_from_paths(changed)
    return found[0] if len(found) == 1 else None


async def _services_by_trigger(github, code: str, deploy_repos: list[str],
                               trees: dict[str, list[str]], out: dict) -> None:
    """Fill ``deploy_sources`` / ``deploy_services`` for a repo whose name no
    values directory matches, from the pipelines its pushes trigger.

    One code search over every deployments repo (``"repoName: <name>"``),
    then a read of each hit. A search that could not run is an error, never
    "no deployment".
    """
    search = getattr(github, "search_code_hits", None)
    listed = [d for d in deploy_repos if trees.get(d) is not None]
    if search is None or not listed:
        return
    name = short_name(code)
    try:
        # A monorepo's pushes can trigger dozens of pipelines (DigiSign: 22).
        hits = await search(f'"repoName: {name}"', " ".join(f"repo:{d}" for d in listed), max_hits=100)
    except Exception as e:
        out["errors"].append(f"could not search {', '.join(listed)} for the pipelines that build {code} "
                             f"under another name ({type(e).__name__}), so its deployments were not read")
        return
    by_drepo: dict[str, list[str]] = {}
    for h in hits or []:
        d, p = h.get("repo"), h.get("path") or ""
        if d in listed and "/pipelines/" in f"/{p}" and p in set(trees[d]):
            by_drepo.setdefault(d, []).append(p)
    for drepo, paths in by_drepo.items():
        texts = await github.fetch_files_at_ref(drepo, None, sorted(set(paths)))
        for p in sorted(set(paths)):
            if p not in texts:
                out["errors"].append(f"could not read {drepo}/{p}, a pipeline that may deploy {code}")
                continue
            if not names_repo(texts[p], name):
                continue
            found_here: set[str] = set()
            for svc in parse_service_pipeline(texts[p], p):
                if svc.get("alias_of") in found_here:
                    continue
                values = find_deploy_values(trees[drepo], svc["service"])
                if not values:
                    continue
                found_here.add(svc["service"])
                srcs = out["deploy_sources"].setdefault(code, {})
                svcs = out["deploy_services"].setdefault(code, {})
                for env, vpath in values.items():
                    label = f"{env} ({svc['service']})"
                    if label in srcs:
                        continue
                    srcs[label] = f"{drepo}/{vpath}"
                    svcs[label] = {**svc, "pipeline": f"{drepo}/{p}",
                                   "values_dir": posixpath.dirname(posixpath.dirname(vpath))}


def _add_sibling_services(code: str, drepo: str, tree: list[str], paths: list[str],
                          texts: dict[str, str], out: dict) -> None:
    """Add a repo's other apps (``<repo>-web``, ``<repo>-admin``) as deploy
    sources, and say which image the name-matched source is.

    Only pipelines that the repo's pushes trigger (``repoName: <repo>``)
    count: ``<repo>-foo`` may be another repo's service. With fewer than two
    images found nothing changes, since a repo's one image carries all of it.
    A pipeline that could not be read is an error, never "not deployed".
    """
    name = short_name(code)
    svcs: list[tuple[dict, dict, str]] = []
    for p in paths:
        if p not in texts:
            out["errors"].append(f"could not read {drepo}/{p}, a pipeline that may deploy {code}")
            continue
        if not names_repo(texts[p], name):
            continue
        found_here: set[str] = set()
        for svc in parse_service_pipeline(texts[p], p):
            if svc.get("alias_of") in found_here:
                continue
            values = find_deploy_values(tree, svc["service"])
            if values and all(s["service"] != svc["service"] for s, _, _ in svcs):
                svcs.append((svc, values, p))
                found_here.add(svc["service"])
    if len(svcs) < 2:
        return
    srcs = out["deploy_sources"].setdefault(code, {})
    services = out["deploy_services"].setdefault(code, {})
    by_path = {v: k for k, v in srcs.items()}
    for svc, values, p in svcs:
        info = {**svc, "pipeline": f"{drepo}/{p}"}
        for env, vpath in values.items():
            source = f"{drepo}/{vpath}"
            label = by_path.get(source) or f"{env} ({svc['service']})"
            if srcs.setdefault(label, source) != source:
                continue
            services[label] = {**info, "values_dir": posixpath.dirname(posixpath.dirname(vpath))}


async def discover_deployments(github, pull_requests: list[dict] | None, *,
                               configured_sources: dict | None = None,
                               deployments_repos: Iterable[str] = ()) -> dict:
    """Deploy sources and CI pipelines for the ticket's code repos.

    Returns::

        {"deployments_repos": [...],
         "deploy_sources": {code_repo: {env: "owner/repo/path"}},
         "deploy_services": {code_repo: {env: {"service", "image", "dockerfile",
                                               "context", "kind", "pipeline"}}},
         "pipelines": {code_repo: [{"source": "owner/repo/path", "text": str}]},
         "errors": [str]}

    Configured ``DEPLOY_STATE_SOURCES`` win for a repo they name; discovery
    only fills repos nobody configured. A repo no values directory is named
    after is matched through the pipelines it triggers (``deploy_services``
    says which image each source is). A deployments repo whose tree could not
    be listed is an error, never "nothing deployed".
    """
    configured_sources = configured_sources or {}
    out = {"deployments_repos": [], "deploy_sources": {}, "deploy_services": {}, "pipelines": {},
           "errors": []}
    if github is None:
        return out
    by_repo: dict[str, list[str]] = {}
    for pr in pull_requests or []:
        if isinstance(pr, dict) and pr.get("repository"):
            by_repo.setdefault(pr["repository"], []).extend(
                f.get("filename") for f in (pr.get("files_changed") or [])
                if isinstance(f, dict) and f.get("filename"))
    configured_repos = set(deployments_repos) | {
        "/".join(src.split("/", 2)[:2]) for envs in configured_sources.values()
        for src in (envs or {}).values() if src.count("/") >= 2}
    deploy_repos = sorted(configured_repos | {r for r, ch in by_repo.items()
                                              if is_deployments_repo(r, ch, configured_repos)})
    code_repos = [r for r in by_repo if r not in deploy_repos]
    out["deployments_repos"] = deploy_repos
    if not code_repos or not deploy_repos:
        return out
    trees: dict[str, list[str] | None] = {}
    for drepo in deploy_repos:
        tree = await github.list_tree(drepo, "HEAD")
        trees[drepo] = tree
        if tree is None:
            out["errors"].append(f"could not list {drepo}, so deployments and pipelines recorded "
                                 "there were not checked")
            continue
        pipeline_paths: dict[str, list[str]] = {}
        sibling_paths: dict[str, list[str]] = {}
        for code in code_repos:
            name = short_name(code)
            if code not in configured_sources:
                found = find_deploy_values(tree, name)
                if found:
                    srcs = out["deploy_sources"].setdefault(code, {})
                    for env, path in found.items():
                        # Two deployments repos may both record a "staging":
                        # keep both copies (a public one and a worker, say)
                        # instead of dropping the second.
                        key = env if srcs.get(env, f"{drepo}/{path}") == f"{drepo}/{path}" \
                            else f"{env} ({short_name(drepo)})"
                        srcs.setdefault(key, f"{drepo}/{path}")
                    siblings = find_sibling_pipelines(tree, name)
                    if any(posixpath.basename(posixpath.dirname(p)) != name for p in siblings):
                        sibling_paths[code] = siblings[:8]
            paths = find_pipeline_files(tree, name)
            if paths:
                pipeline_paths[code] = paths[:4]
        wanted = sorted({p for ps in pipeline_paths.values() for p in ps}
                        | {p for ps in sibling_paths.values() for p in ps})
        texts = await github.fetch_files_at_ref(drepo, None, wanted) if wanted else {}
        for code, paths in sibling_paths.items():
            _add_sibling_services(code, drepo, tree, paths, texts, out)
        for code, paths in pipeline_paths.items():
            for p in paths:
                if p not in texts:
                    out["errors"].append(f"could not read {drepo}/{p}, a pipeline that may run "
                                         f"{code}'s tests")
                    continue
                if names_repo(texts[p], short_name(code)) or f"/{short_name(code)}/" in f"/{p}":
                    out["pipelines"].setdefault(code, []).append(
                        {"source": f"{drepo}/{p}", "text": texts[p]})
    for code in code_repos:
        if code in configured_sources or out["deploy_sources"].get(code):
            continue
        await _services_by_trigger(github, code, deploy_repos, trees, out)
    return out


# ---------------------------------------------------------------------------
# Targets — one per code repo
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Build gate — which PR is this ticket's change
# ---------------------------------------------------------------------------
#
# A PR reaches a ticket from Jira's dev-status panel or from a URL pasted in
# the description or a comment ("this regressed in #4021"). Neither proves the
# PR implements the ticket: GitHub links a PR to every key in its branch,
# title or commits, so a PR for another ticket that merged this one's branch
# in shows up in this ticket's panel too. SK-3235's panel lists
# agent-calculator #1444 "SK-3237 SK-3238 fix(expo): …" (branch
# fix/sk-3237-value-wrap) because two SK-3235 branches were merged into it,
# and the sign-off deploy check flagged SK-3235 for that open PR while the
# real fix, #1517, was merged.
#
# So a PR is this ticket's change only when it is TAGGED with the key: its
# branch starts with it (after prefixes like ``feat/`` or a user name), or its
# title starts with it (``SK-1:``, ``[SK-1]``, ``fix(SK-1):``,
# ``feat: SK-1 …``, ``SK-1/SK-2 …``) or ends with it as a tag
# (``fix(expo): … (SK-1)``). A PR tagged with other keys belongs to those
# tickets (``other``), whatever its body, later title words or commits say.
# Only a PR tagged with no key at all is matched on its commits.

#: Values of ``pr["ticket_match"]`` (set by ``annotate_ticket_match``).
#: ``other``: the branch or title is tagged with other tickets' keys only.
#: ``unread``: nothing is tagged and the PR's commits could not be read,
#: which is not the same as "they do not name it".
IMPLEMENTS = ("branch", "title", "commit")

_KEY = r"[A-Za-z][A-Za-z0-9]{0,9}-\d+"
_KEY_RE = re.compile(rf"(?<![A-Za-z0-9]){_KEY}(?!\d)")
# One key at the start of a title, with the brackets and joiners around it:
# "SK-1 ", "[SK-1]", "(SK-1)", "SK-1/", "SK-1, ", "SK-1 & ", "SK-1:".
_LEAD_KEY = re.compile(rf"\s*[\[(]?\s*({_KEY})(?!\d)\s*[\])]?\s*(?:[:/,&+|;–—-]+|\band\b)?\s*", re.I)
# A conventional-commit head: "fix: ", "feat(scope)!: ".
_CC_HEAD = re.compile(r"^\s*([a-z]+)(?:\(([^)]*)\))?!?:\s*", re.I)
# A trailing tag: "… (SK-1)", "… [SK-1, SK-2]".
_TAIL_TAG = re.compile(rf"[\[(]\s*({_KEY}(?:\s*[,/&+]\s*{_KEY})*)\s*[\])]\s*\.?\s*$", re.I)


def names_key(text: str | None, key: str) -> bool:
    """``SK-12`` in text, not ``SK-123``; branches often write ``sk-12``."""
    if not text or not key:
        return False
    return bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(key)}(?!\d)", text, re.I))


def _is_key(key: str, projects: set[str] | None) -> bool:
    """A ticket key of a known project. Without the project list,
    ``release-2026`` or ``hotfix-12`` in a branch would read as keys."""
    return projects is None or key.rsplit("-", 1)[0].upper() in projects


def _keys_in(text: str, projects: set[str] | None = None) -> list[str]:
    return [k.upper() for k in _KEY_RE.findall(text or "") if _is_key(k, projects)]


def _lead_keys(text: str, projects: set[str] | None = None) -> list[str]:
    keys, pos = [], 0
    while True:
        m = _LEAD_KEY.match(text, pos)
        if not m or m.end() == pos or not _is_key(m.group(1), projects):
            return keys
        keys.append(m.group(1).upper())
        pos = m.end()


def ticket_projects(keys: Iterable[str]) -> set[str]:
    """The projects whose keys count as tags: the wanted keys' own, and the
    team's (``WORKFLOW_PROJECT_PREFIXES``, ``WATCH_PROJECTS``)."""
    out = {k.rsplit("-", 1)[0].upper() for k in keys if k and "-" in k}
    try:
        from .config import settings
        for p in list(settings.workflow_project_prefixes or []) + list(settings.watch_projects or []):
            if p and str(p).strip():
                out.add(str(p).strip().rstrip("-").upper())
    except Exception:  # settings are optional here
        pass
    return out


def title_keys(title: str | None, projects: set[str] | None = None) -> tuple[list[str], str | None]:
    """``(keys, where)``: the ticket keys a PR title is tagged with.

    ``where`` is ``start`` (leading keys, after an optional conventional-commit
    head, or the head's scope), ``tag`` (a bracketed tag ending the title) or
    None. A key only mentioned mid-title is not a tag.
    """
    text = (title or "").strip()
    head = _CC_HEAD.match(text)
    if head:
        scope = (head.group(2) or "").strip()
        if scope and _lead_keys(scope, projects) and not _KEY_RE.sub("", scope).strip(" ,/&+|;"):
            return _keys_in(scope, projects), "start"
        lead = _lead_keys(text[head.end():], projects)
    else:
        lead = _lead_keys(text, projects)
    if lead:
        return lead, "start"
    tail = _TAIL_TAG.search(text)
    if tail and _keys_in(tail.group(1), projects):
        return _keys_in(tail.group(1), projects), "tag"
    return [], None


def branch_keys(branch: str | None, projects: set[str] | None = None) -> list[str]:
    """The keys a branch starts with: the first path segment that holds a key
    must start with it (``feat/SK-1-x``, ``ss/SK-1_x``, ``SK-1-SK-2-x``)."""
    for seg in (branch or "").split("/"):
        if not _keys_in(seg, projects):
            continue
        keys, rest = [], seg
        while True:
            m = re.match(rf"[-_.\s]*({_KEY})(?!\d)", rest)
            if not m or not _is_key(m.group(1), projects):
                return keys
            keys.append(m.group(1).upper())
            rest = rest[m.end():]
    return []


def _slash(keys: Iterable[str]) -> str:
    return "/".join(keys)


def match_ticket_reason(pr: dict, keys: Iterable[str],
                        commit_messages: list[str] | None = None) -> tuple[str, str]:
    """``(match, reason)`` for one PR: ``match`` is ``branch``, ``title``,
    ``commit``, ``other``, ``none`` or ``unread``; ``reason`` says why in a
    few words ("branch starts with SK-2435")."""
    wanted = [k.upper() for k in keys if k]
    want = _slash(wanted) or "the ticket key"
    projects = ticket_projects(wanted)
    bkeys = branch_keys(pr.get("source_branch"), projects)
    tkeys, where = title_keys(pr.get("title"), projects)
    hit = next((k for k in wanted if k in bkeys), None)
    if hit:
        return "branch", f"branch starts with {hit}"
    hit = next((k for k in wanted if k in tkeys), None)
    if hit:
        return "title", (f"title starts with {hit}" if where == "start"
                         else f"title is tagged ({hit})")
    if bkeys or tkeys:
        parts = []
        if bkeys:
            parts.append(f"branch starts with {_slash(bkeys)}")
        if tkeys:
            parts.append(f"title {'starts with' if where == 'start' else 'is tagged'} {_slash(tkeys)}")
        return "other", f"{' and '.join(parts)}, not {want}"
    if commit_messages is None:
        return "unread", "branch and title carry no ticket tag and its commits could not be read"
    hit = next((k for k in wanted if any(names_key(m, k) for m in commit_messages)), None)
    if hit:
        return "commit", f"branch and title carry no ticket tag; its commits name {hit}"
    return "none", f"neither its branch, title nor commits name {want}"


def match_ticket(pr: dict, keys: Iterable[str], commit_messages: list[str] | None = None) -> str:
    """``branch``, ``title``, ``commit``, ``other``, ``none`` or ``unread`` for one PR."""
    return match_ticket_reason(pr, keys, commit_messages)[0]


async def annotate_ticket_match(github, prs: list[dict] | None, keys: Iterable[str]) -> None:
    """Set ``ticket_match`` and ``ticket_match_reason`` on each PR dict in place.

    A PR borrowed from a sibling (``borrowed_from``) is matched against the
    sibling's key, since that is the ticket it was written for. Commits are
    read only for a PR whose branch and title are tagged with no key at all.
    """
    keys = [k for k in keys if k]
    for pr in prs or []:
        if not isinstance(pr, dict):
            continue
        mine = [pr["borrowed_from"]] if pr.get("borrowed_from") else keys
        if not mine:
            continue
        if pr.get("ticket_keys") == mine and pr.get("ticket_match") not in (None, "unread"):
            continue  # matched earlier in this run (source scoping); no second commit read
        pr["ticket_keys"] = mine
        found, why = match_ticket_reason(pr, mine, [])
        if found in ("branch", "title", "other"):
            pr["ticket_match"], pr["ticket_match_reason"] = found, why
            continue
        messages = None
        if github is not None and pr.get("url"):
            try:
                messages = await github.fetch_pr_commit_messages(pr["url"])
            except Exception as e:  # never block a plan on this read
                logger.warning("could not read commits of %s: %s", pr.get("url"), e)
        pr["ticket_match"], pr["ticket_match_reason"] = match_ticket_reason(pr, mine, messages)
    _set_aside_foreign_titled(prs or [])


#: Strong matches: the PR itself is tagged with the ticket.
TAGGED = ("branch", "title")


def foreign_title_keys(title: str | None, keys: Iterable[str]) -> list[str]:
    """Keys a title is tagged with, of ANY project, written in upper case as
    Jira writes them, when none of them is one of `keys`; else []."""
    found, _ = title_keys(title, None)
    found = [k for k in found if k in (title or "")]  # "AP-3913", never "utf-8"
    wanted = {k.upper() for k in keys if k}
    return found if found and not wanted & set(found) else []


def _set_aside_foreign_titled(prs: list) -> None:
    """Once a ticket has a PR tagged with its key, a PR whose title is tagged
    with another project's key, and that names the ticket at most in its
    commits, is that other ticket's change (n60, SK-3196).

    ``title_keys`` knows only the team's projects, so ``AP-3913 fix: …`` (an
    open draft in skyslope/digisign built on SK-3196's commits) read as
    untagged, matched SK-3196 by its commits, and held intake on
    pr_state_unknown and the sign-off check on "not merged"; its sibling
    ``AP-4851 fix: …`` (no SK-3196 commit) still gated the monorepo's deploy
    check as an untagged open question. A ticket with no tagged PR keeps such
    PRs, as before (other-key-only tickets keep theirs).
    """
    groups: dict[tuple, list[dict]] = {}
    for pr in prs:
        if isinstance(pr, dict) and pr.get("ticket_keys"):
            groups.setdefault(tuple(pr["ticket_keys"]), []).append(pr)
    for keys, group in groups.items():
        if not any(p.get("ticket_match") in TAGGED for p in group):
            continue
        for pr in group:
            found = pr.get("ticket_match")
            if found not in ("commit", "none", "unread"):
                continue
            other = foreign_title_keys(pr.get("title"), keys)
            if other:
                pr["ticket_match"] = "other"
                pr["ticket_match_reason"] = (
                    f"title starts with {_slash(other)}, not {_slash(keys)}"
                    + (f"; its commits name {_slash(keys)}, which has its own tagged PR"
                       if found == "commit" else ""))


def gate_prs(prs: list[dict]) -> tuple[list[dict], list[dict], bool]:
    """``(gate, set_aside, verified)`` for one repo's PRs.

    PRs never annotated (older callers, stored plans) all count, as before.
    When some PR is tagged with the ticket, only those gate the build; the
    rest are set aside and reported. A PR tagged with other tickets
    (``other``) never gates it. When none is tagged with the ticket, the
    untagged ones still gate it, because the repo is on the ticket, but the
    plan asks whether they are the change instead of stating it; when every
    PR belongs to another ticket the gate is empty.
    """
    if not any("ticket_match" in p for p in prs):
        return list(prs), [], True
    named = [p for p in prs if p.get("ticket_match") in IMPLEMENTS]
    if named:
        return named, [p for p in prs if p not in named], True
    untagged = [p for p in prs if p.get("ticket_match") != "other"]
    return untagged, [p for p in prs if p not in untagged], False


def _pr_ref(pr: dict) -> str:
    return f"PR #{pr['number']}" if pr.get("number") else (pr.get("url") or "a linked PR")


def merge_commit_for(prs: list[dict]) -> str | None:
    """The repo's own merge commit: its newest merged PR's, else an open head."""
    merged = [p for p in prs if (p.get("status") or "").upper() == "MERGED" and p.get("merge_commit_sha")]
    if merged:
        return max(merged, key=lambda p: p.get("merged_at") or "")["merge_commit_sha"]
    return next((p.get("head_sha") for p in prs if p.get("head_sha")), None)


def build_targets(pull_requests: list[dict] | None, repo_evidence: list[dict] | None = None,
                  deploy_state: list[dict] | None = None,
                  deployments_repos: Iterable[str] = ()) -> list[dict]:
    """One target per code repo the ticket changed::

        {"repo", "commit", "platform", "changed": [paths], "app": parse_app_version(...),
         "deploy": [{"env", "source", "tag", "deployed_commit", "included", "error"}]}

    Deployments repos are not targets: nothing a tester runs is built from them.
    """
    deployments_repos = set(deployments_repos)
    by_repo: dict[str, list[dict]] = {}
    for pr in pull_requests or []:
        if isinstance(pr, dict) and pr.get("repository"):
            by_repo.setdefault(pr["repository"], []).append(pr)
    evidence = {e.get("repo"): e for e in repo_evidence or [] if isinstance(e, dict)}
    targets = []
    for repo, prs in by_repo.items():
        changed = sorted({f.get("filename") for pr in prs for f in (pr.get("files_changed") or [])
                          if isinstance(f, dict) and f.get("filename")})
        if repo in deployments_repos or is_deployments_repo(repo, changed):
            continue
        e = evidence.get(repo) or {}
        gate, set_aside, verified = gate_prs(prs)
        gate_ids = {_pr_id(p) for p in gate}
        aside_ids = {_pr_id(p) for p in set_aside}
        commit = merge_commit_for(gate) or e.get("ref")
        merged = sorted((p for p in gate if (p.get("status") or "").upper() == "MERGED"
                         and p.get("merge_commit_sha")), key=lambda p: p.get("merged_at") or "")
        first = merged[0] if merged else next((p for p in gate if p.get("head_sha")), None)
        # An open PR OLDER than this ticket's newest merged PR is superseded
        # (SK-2321: docs-only #1467 left open beside merged fix #1514). It
        # neither blocks nor decides inclusion; it is only mentioned. A NEWER
        # open PR is work the ticket still needs (SK-3235's #1517 after #1438).
        # An open PR whose files are all tests or docs never blocks either,
        # whatever its order (Ram, 2026-12-14: "tests/docs don't block").
        newest_no = max((p["number"] for p in merged if isinstance(p.get("number"), int)), default=None)
        superseded = []
        for p in gate:
            if (p.get("status") or "").upper() != "OPEN":
                continue
            if tests_or_docs_only(p):
                superseded.append({**p, "note_reason": "only changes tests or docs"})
            elif (newest_no is not None and isinstance(p.get("number"), int)
                  and p["number"] < newest_no):
                superseded.append({**p, "note_reason": f"older than merged #{newest_no}"})
        superseded_ids = {_pr_id(p) for p in superseded}
        platform = e.get("platform") or detect_platform((), changed)
        deploy = []
        for d in deploy_state or []:
            if d.get("repo") != repo:
                continue
            # Only this ticket's PRs decide whether its change is deployed:
            # a set-aside PR (another ticket's, still open) is never in a
            # build and once made SK-3235's merged fix read as missing.
            # Only the gate's PRs, always: a PR the deploy read saw that is
            # not among this ticket's PRs at all (SK-3031's declined backport
            # #244) says nothing about whether its fix is deployed.
            mine = [p for p in d.get("prs") or [] if _pr_id(p) in gate_ids
                    and _pr_id(p) not in superseded_ids]
            inc = [p.get("included") for p in mine]
            deploy.append({"env": d.get("env"), "source": d.get("source"), "tag": d.get("tag"),
                           "deployed_commit": d.get("deployed_commit"), "error": d.get("error"),
                           "included": (None if not inc or None in inc else all(inc)),
                           # Why, per PR, when the read says more than yes/no:
                           # a cherry-pick found, or why it could not tell.
                           "detail": "; ".join(f"#{p.get('number')}: {p['detail']}" for p in mine
                                               if p.get("detail")) or None,
                           # The repo moved (REPO_MOVES): where it was compared.
                           "moved": next((p["moved"] for p in mine if p.get("moved")), None),
                           "role": d.get("role"), "hosts": d.get("hosts") or [],
                           "signals": d.get("signals") or [],
                           "service": d.get("service"), "kind": d.get("kind"),
                           "context": d.get("context"), "dockerfile": d.get("dockerfile"),
                           "ships": d.get("ships"),
                           # What the same read said about the set-aside PRs
                           # (another ticket's). Only ever a note: it never
                           # decides this ticket's build (SK-3479, p3).
                           "set_aside_prs": [{"number": p.get("number"), "included": p.get("included"),
                                              "detail": p.get("detail") or None}
                                             for p in d.get("prs") or [] if _pr_id(p) in aside_ids]})
        targets.append({"repo": repo, "commit": commit, "platform": platform, "changed": changed,
                        "app": e.get("app_version"), "deploy": deploy,
                        "capabilities": e.get("capabilities"),
                        "commands": e.get("commands"),
                        "gate": {
                            "pr": _gate_entry(first),
                            "later": [_gate_entry(p) for p in merged[1:]],
                            "set_aside": [_gate_entry(p) for p in set_aside],
                            # Every PR that gates the build, merged or not:
                            # an open one among them means the fix is not
                            # merged (uat_runs._build_for), a set-aside one
                            # says nothing about this ticket.
                            "prs": [_gate_entry(p) for p in gate],
                            "superseded": [{**_gate_entry(p), "note_reason": p["note_reason"]}
                                           for p in superseded],
                            "verified": verified,
                            "keys": sorted({k for p in prs for k in (p.get("ticket_keys") or [])}),
                        }})
    return targets


_DOC_EXTS = (".md", ".mdx", ".rst", ".adoc", ".txt")
_DOC_DIRS = frozenset({"docs", "doc"})
_TEST_TREE_DIRS = frozenset({"test", "tests", "__tests__", "spec", "specs", "__specs__",
                             "e2e", "cypress", "playwright", "__mocks__", "fixtures"})


def is_test_or_doc_path(path: str) -> bool:
    """A file that cannot change what a build runs: a test (or a file inside a
    test tree, like an e2e harness or its config) or documentation."""
    from .evidence_checks import is_test_path

    parts = [x for x in (path or "").split("/") if x]
    if not parts:
        return False
    if parts[-1].lower().endswith(_DOC_EXTS) or parts[0].lower() in _DOC_DIRS:
        return True
    return is_test_path(path) or any(x.lower() in _TEST_TREE_DIRS for x in parts[:-1])


def tests_or_docs_only(pr: dict) -> bool:
    """Every file the PR changes is a test or documentation. Unknown files
    (none listed) are never assumed to be."""
    files = [f.get("filename") for f in pr.get("files_changed") or []
             if isinstance(f, dict) and f.get("filename")]
    return bool(files) and all(is_test_or_doc_path(f) for f in files)


def _pr_id(pr: dict):
    return pr.get("number") or pr.get("url")


def _gate_entry(pr: dict | None) -> dict | None:
    if not pr:
        return None
    return {"number": pr.get("number"), "url": pr.get("url"), "title": pr.get("title"),
            "sha": pr.get("merge_commit_sha") or pr.get("head_sha"),
            "merged": (pr.get("status") or "").upper() == "MERGED",
            "status": (pr.get("status") or "").upper() or None,
            "repo": pr.get("repository"),
            "match": pr.get("ticket_match"), "reason": pr.get("ticket_match_reason"),
            # The branches a build of this change may come from (build_line).
            "source_branch": pr.get("source_branch"),
            "destination_branch": pr.get("destination_branch")}


def gate_sentence(t: dict) -> str:
    """Which PR this repo's check is for, cited by number and commit.

    The commit a case checks containment of is the newest one the ticket
    needs; when that is not the implementing PR's own merge, it is labelled
    "build must be at or after", never presented as the change itself.
    """
    g = t.get("gate") or {}
    pr = g.get("pr")
    keys = "/".join(g.get("keys") or []) or "the ticket key"
    if not pr:
        foreign = [p for p in g.get("set_aside") or [] if p]
        if not foreign:
            return ""
        named = "; ".join(f"{_pr_ref(p)}: {p.get('reason') or 'tagged with another ticket'}"
                          for p in foreign)
        return (f"No PR linked in {t.get('repo')} is this ticket's change ({named}), so no "
                f"commit of it is this ticket's build gate.")
    what = "merge commit" if pr["merged"] else "head commit (not merged yet)"
    if g.get("verified", True):
        out = f"This ticket's change is {_pr_ref(pr)} ({what} {_sha(pr['sha'])})."
    else:
        why = ("its commits could not be read" if pr.get("match") == "unread"
               else "its commits do not name it either")
        out = (f"Open question: {_pr_ref(pr)} ({what} {_sha(pr['sha'])}) is linked to this ticket, "
               f"but its branch and title are not tagged with {keys} and {why}; confirm it is this "
               f"ticket's change before trusting this check.")
    # Every merged PR the plan grounds on is named, not only the first and
    # the newest: SK-3084's check named PR #30's merge alone while the build
    # under test also carried #31.
    later = [p for p in g.get("later") or [] if p and p.get("sha")]
    if later:
        last = later[-1]
        named = ", ".join(f"{_pr_ref(p)} (merge commit {_sha(p['sha'])})" for p in later)
        out += (f" Later PRs for this ticket also merged: {named}. Build must be at or after "
                f"{_sha(last['sha'])} ({_pr_ref(last)}, the newest), which is the commit checked here.")
    for p in g.get("set_aside") or []:
        if not p:
            continue
        if p.get("match") == "other":
            why = f"it belongs to another ticket ({p.get('reason') or 'its branch or title is tagged with another key'})"
        elif p.get("match") == "unread":
            why = "its branch and title are not tagged with it and its commits could not be read"
        else:
            why = "neither its branch, title nor commits name it"
        out += (f" {_pr_ref(p)} is also linked to {keys}, but {why}, so its commit is not "
                f"this ticket's build gate; if this build needs it too, that is an open question.")
    return out


# ---------------------------------------------------------------------------
# Which repos a case exercises
# ---------------------------------------------------------------------------

_PATH_TOKEN = re.compile(r"(?<![\w/.-])((?:[\w@.+-]+/)*[\w@+-][\w.+-]*\.[A-Za-z]{1,6})(?::\d+(?:-\d+)?)?")


def cited_paths(text: str) -> list[str]:
    """File paths named in free text (``src/a.ts:12``, ``SceneDelegate.swift``)."""
    return [m.group(1) for m in _PATH_TOKEN.finditer(text or "")
            if not re.match(r"^\d+(\.\d+)+$", m.group(1)) and not m.group(1).startswith(("e.g", "i.e"))]


def path_matches(cited: str, changed: str) -> bool:
    """A cited path names a changed file: equal, or one is a path suffix of the other."""
    cited, changed = cited.strip("`'\" ").lstrip("./"), changed.lstrip("./")
    if not cited or not changed:
        return False
    if cited == changed:
        return True
    if "/" in cited:
        return changed.endswith("/" + cited) or cited.endswith("/" + changed)
    return posixpath.basename(changed) == cited


def _case_paths(case: dict) -> list[str]:
    paths = []
    for g in case.get("grounded_in") or []:
        if isinstance(g, str) and g.startswith("pr:"):
            paths.append(g[3:])
    for k in ("expected_source", "expected", "preconditions", "trigger", "unit_test_ref"):
        if isinstance(case.get(k), str):
            paths += cited_paths(case[k])
    for s in case.get("steps") or []:
        if isinstance(s, str):
            paths += cited_paths(s)
    return paths


def _distinct(name: str) -> bool:
    """A repo name that will not match ordinary prose (`mobile-api`, not `web`)."""
    return len(name) >= 8 or bool(re.search(r"[-_.]", name)) and len(name) >= 5


def targets_for_case(case: dict, targets: list[dict]) -> list[dict]:
    """The repos a case exercises, the one its surface runs on first.

    From the files the case cites (``grounded_in``, ``expected_source``, step
    text) matched against each repo's changed files, then from its surface. A
    case that cites nothing on a ticket with one repo exercises that repo.
    """
    if len(targets) <= 1:
        return list(targets)
    paths = _case_paths(case)
    text = " ".join(str(v) for k, v in case.items() if k in (
        "title", "preconditions", "environment", "expected", "trigger") and isinstance(v, str))
    text += " " + " ".join(s for s in case.get("steps") or [] if isinstance(s, str))
    # A case that names a repo ("the mobile-api integ deployment") exercises it
    # even when every file it cites is in another one.
    hit = [t for t in targets if any(path_matches(p, c) for p in paths for c in t["changed"])
           or (_distinct(short_name(t["repo"]))
               and re.search(rf"(?<![\w/-]){re.escape(short_name(t['repo']))}(?![\w-])", text))]
    surface = _SURFACE_PLATFORMS.get(case.get("surface") or "", ())
    on_surface = [t for t in targets if t["platform"] in surface]
    if hit:
        return sorted(hit, key=lambda t: t["platform"] not in surface)
    return on_surface or list(targets)


# ---------------------------------------------------------------------------
# The check step
# ---------------------------------------------------------------------------

def _sha(commit: str | None) -> str:
    return (commit or "")[:7]


def _compare_cmd(repo: str, sha: str, deployed: str = "<deployed commit>") -> str:
    return f"`gh api repos/{repo}/compare/{sha}...{deployed} --jq .status`"


def _deploy_status(d: dict) -> str:
    if d.get("error"):
        return f"{d['env']}: could not check ({d['error']})"
    if d.get("included") is True:
        return f"{d['env']} runs {d['tag']}, which contains it"
    if d.get("included") is False:
        return f"{d['env']} runs {d['tag']}, which does NOT contain it"
    if d.get("tag"):
        return f"{d['env']} runs {d['tag']} (containment not checked)"
    return ""


def choose_deployments(t: dict, surface: dict | None = None) -> dict:
    """Which of a repo's deployments the build check reads (rule AJ).

    ``{"primary", "internal", "extra", "confirm"}``: ``primary`` are the
    entries the check names, ``internal`` the worker / cron copies listed
    apart, ``extra`` copies whose role is unknown beside a serving one, and
    ``confirm`` the sentence asking which deployment serves the host when
    the values files do not show it. Entries without a role (stored before
    deployments were classified) keep the old behaviour: every entry.
    """
    from .deployment_roles import _deploy_repo, app_hosts, host_phrase, partition

    surface = surface or {}
    hosts = surface.get("hosts") or []
    # An image that carries none of the changed files (another app in the
    # same monorepo) is not where the change runs.
    # When some images are known to carry it, the check reads only those.
    every = list(t.get("deploy") or [])
    deploy = ([d for d in every if d.get("ships") is True]
              or [d for d in every if d.get("ships") is not False] or every)
    p = partition(deploy, hosts)
    out = {"primary": deploy, "internal": [], "extra": [], "confirm": ""}
    if not p["classified"]:
        return out
    where = host_phrase(app_hosts(hosts, t["repo"]))
    if p["serving"]:
        # Cases also call other services (an identity provider, analytics),
        # so a host no copy routes is not a question; the re-check records
        # it as unconfirmed instead.
        out["primary"] = p["matched"] or p["serving"]
        out["internal"] = p["internal"]
        out["extra"] = p["unknown"]
        return out
    out["primary"] = p["unknown"]
    out["internal"] = p["internal"]
    # Copies in one deployments repo with no host or worker flag are usually
    # just its environments (integ, staging, prod), which the case's
    # environment picks between: no question to ask. Copies spread over
    # several deployments repos, or beside an internal one, are not.
    spread = len({_deploy_repo(d) for d in p["unknown"]}) > 1
    if not p["unknown"]:
        out["confirm"] = (f" No deployment read for {t['repo']} routes {where}: every copy found is "
                          f"internal. Confirm which deployment serves {where} (it may be recorded in a "
                          f"deployments repo that was not read) and check that one.")
    elif p["internal"] or spread:
        out["confirm"] = (f" Confirm which deployment serves {where} before reading its tag: none of "
                          f"these values files routes a host"
                          + (" (chart defaults may)" if len(p["unknown"]) > 1 else "") + ".")
    return out


def deployable_label(t: dict, entries: list[dict] | None = None) -> str:
    """What ships the change: ``the skysights-api API container (built from
    apps/broker-wrapped-api/Dockerfile)``. From the matched deployments-repo
    manifests first, else from the one app directory the diff touches. Empty
    when neither says."""
    entries = entries if entries is not None else (t.get("deploy") or [])
    svcs: dict[str, dict] = {}
    for d in sorted(entries, key=lambda d: d.get("ships") is not True):
        if d.get("service") and d.get("ships") is not False:
            svcs.setdefault(d["service"], d)
    if svcs:
        sure = [d for d in svcs.values() if d.get("ships") is True]
        parts = [f"the {name} {DEPLOYABLE_KIND_LABEL.get(d.get('kind') or '', 'container')}"
                 + (f" (built from {d['dockerfile']})" if d.get("dockerfile") else "")
                 for name, d in svcs.items() if not sure or d in sure]
        if len(parts) > 3:
            names = [n for n, d in svcs.items() if not sure or d in sure]
            return (f"one of the {len(names)} images built from this repo that may carry the change "
                    f"({', '.join(names[:3])} and {len(names) - 3} more; check the one the case calls)")
        return " and ".join(parts)
    found = deployables_from_paths(t.get("changed") or [])
    if len(found) == 1:
        return (f"the {DEPLOYABLE_KIND_LABEL[found[0]['kind']]} built from {found[0]['context']} "
                "(every changed app file is there)")
    if found:
        apps = " or ".join(f"{d['context']} ({DEPLOYABLE_KIND_LABEL[d['kind']]})" for d in found)
        return (f"the image built from the app the case exercises — {apps}" if t.get("deploy") else
                f"the deployable built from the app the case exercises — {apps}; no deployment "
                "source was read to say which serves the cases")
    return ""


def _container_check(t: dict, when: str | None, surface: dict | None = None) -> str:
    from .deployment_roles import describe, internal_note

    sha = _sha(t["commit"])
    what = f"merge commit {sha}" if sha else "the merged change"
    chosen = choose_deployments(t, surface)
    primary = chosen["primary"]
    readable = [d for d in primary if d.get("source") and not d.get("error")]
    if readable:
        where = " or ".join(sorted({d["source"] for d in readable}))
        how = (f"read the image tag in {where} (the tag ends in the commit it was built from, "
               "e.g. `master-<sha>`)")
    elif chosen["internal"] and not primary:
        how = ("read the image tag of the deployment that serves the cases' host (its values file "
               "routes that host), the ArgoCD app's image, or the running pod's image")
    else:
        how = ("read the deployed commit from this environment's deployment values file "
               "(the image tag ends in the commit it was built from), the ArgoCD app's image, "
               "or the running pod's image")
    status = [s for s in map(_deploy_status, primary) if s]
    snapshot = f" As of {when}: {'; '.join(status)}." if status and when else (
        f" Last read: {'; '.join(status)}." if status else "")
    extra = ""
    if chosen["extra"]:
        extra = (" Also found, with no host in its values file: "
                 + "; ".join(f"{describe(d)}" + (f" runs {d['tag']}" if d.get("tag") else "")
                             + (f" (could not check: {d['error']})" if d.get("error") else "")
                             for d in chosen["extra"]) + ".")
    label = deployable_label(t, primary)
    head = f"{t['repo']} — {label}" if label else t["repo"]
    return (f"{head} — confirm the deployed image contains {what}: {how}, then run "
            f"{_compare_cmd(t['repo'], sha or '<merge commit>')}; `ahead` or `identical` means "
            f"the build contains the merge, `behind` or `diverged` means it does not. Any later "
            f"build that contains it passes; the tag does not have to match a particular name."
            f"{snapshot}{chosen['confirm']}{extra}"
            f"{internal_note(chosen['internal'], bool((surface or {}).get('jobs')))}")


def _ios_check(t: dict) -> str:
    sha = _sha(t["commit"])
    app = t.get("app") or {}
    bundle = (app.get("bundle_ids") or ["<bundle id>"])
    bundle_hint = bundle[0] if len(bundle) == 1 else f"<bundle id: one of {', '.join(bundle[:4])}>"
    if app.get("version"):
        floor = (f"CFBundleShortVersionString must be at least {app['version']} (MARKETING_VERSION in "
                 f"{app['file']} at {sha})")
        if app.get("build"):
            floor += f" and CFBundleVersion at least {app['build']} (CURRENT_PROJECT_VERSION there)"
    else:
        floor = (f"CFBundleShortVersionString and CFBundleVersion must be at least the version "
                 f"MARKETING_VERSION / CURRENT_PROJECT_VERSION (project.pbxproj or project.yml) "
                 f"hold at {sha or 'the merge commit'} — the version could not be read when this plan was written")
    return (f"{t['repo']} (iOS app; there is no image or ArgoCD app to check) — confirm the installed "
            f"build contains merge commit {sha}: read its version with `plutil -p \"$(xcrun simctl "
            f"get_app_container booted {bundle_hint})/Info.plist\" | grep -E "
            f"'CFBundleShortVersionString|CFBundleVersion'` (simulator; `xcrun simctl listapps booted` "
            f"lists every installed app with both keys), or the app's About screen / TestFlight build on a "
            f"device. {floor}, and the build must come from a commit that contains {sha}: the TestFlight "
            f"build's source commit, or for a simulator build `git merge-base --is-ancestor {sha} HEAD` in "
            f"the checkout it was built from (exit 0 means it contains the merge).")


def _android_ids(t: dict) -> str:
    """The id to pass to adb: each variant's own (rule Y), else the base id.

    A debug build usually carries an ``applicationIdSuffix``; asking adb for
    the bare ``applicationId`` then finds nothing installed, or the release
    app, and reads as "the build is missing".
    """
    apps = ((t.get("commands") or {}).get("android_apps")) or []
    variants = [v for a in apps for v in a.get("variants") or []]
    if variants and len({v["application_id"] for v in variants}) > 1:
        ids = " / ".join(f"{v['application_id']} ({v['name']})" for v in variants[:6])
        return f"<application id of the installed variant: {ids}>"
    if variants:
        return variants[0]["application_id"]
    app = t.get("app") or {}
    return (app.get("bundle_ids") or ["<application id>"])[0]


def _android_check(t: dict) -> str:
    sha = _sha(t["commit"])
    app = t.get("app") or {}
    pkg = _android_ids(t)
    floor = (f"versionName must be at least {app['version']}"
             + (f" and versionCode at least {app['build']}" if app.get("build") else "")
             + f" ({app['file']} at {sha})") if app.get("version") else (
        f"versionName / versionCode must be at least what build.gradle holds at {sha}")
    return (f"{t['repo']} (Android app; there is no image to check) — confirm the installed build "
            f"contains merge commit {sha}: `adb shell dumpsys package {pkg} | grep -E "
            f"'versionName|versionCode'`. {floor}, and the build must come from a commit that contains "
            f"{sha} (`git merge-base --is-ancestor {sha} <build commit>`).")


def _web_check(t: dict, when: str | None, surface: dict | None = None) -> str:
    if t["deploy"]:
        return _container_check(t, when, surface)
    # A monorepo with a web app in it is detected as "web", but a change
    # that only touches its API app ships in that API's container (SK-3059).
    if any(d["kind"] != "web" for d in deployables_from_paths(t.get("changed") or [])):
        return _container_check(t, when, surface)
    sha = _sha(t["commit"])
    app = t.get("app") or {}
    ver = f" The bundle's version must be at least {app['version']} ({app['file']} at {sha})." if app.get("version") else ""
    return (f"{t['repo']} (web app) — confirm the served build contains merge commit {sha}: read the "
            f"commit the deployed bundle was built from (the app's version endpoint or build metadata, "
            f"or the image tag if it ships as a container), then run "
            f"{_compare_cmd(t['repo'], sha or '<merge commit>')}; `ahead` or `identical` passes.{ver}")


def check_clause(t: dict, when: str | None = None, surface: dict | None = None) -> str:
    """How a tester confirms the build they use contains this repo's merge.

    ``surface`` (``{"hosts": [...], "jobs": bool}``) is what the cases using
    this repo call: the hosts in their steps and whether any tests cron/job
    behaviour. It picks the deployment that serves them (rule AJ).
    """
    if t["platform"] == "ios":
        body = _ios_check(t)
    elif t["platform"] == "android":
        body = _android_check(t)
    elif t["platform"] == "web":
        body = _web_check(t, when, surface)
    else:
        body = _container_check(t, when, surface)
    gate = gate_sentence(t)
    return f"{body} {gate}" if gate else body


def build_check_step(targets: list[dict], when: str | None = None,
                     surfaces: dict[str, dict] | None = None) -> str:
    """The build check at the top of the plan, one clause per repo.

    ``surfaces`` maps a repo to what its cases call (see ``check_clause``).
    """
    clauses = [check_clause(t, when, (surfaces or {}).get(t["repo"])) for t in targets]
    body = clauses[0] if len(clauses) == 1 else " ".join(
        f"({n}) {c}" for n, c in enumerate(clauses, 1))
    return (f"Build check: {body} If it does not, stop: the case is blocked on "
            f"{'a build' if all(t['platform'] in ('ios', 'android') for t in targets) else 'deployment'}.")


def short_requirement(targets: list[dict]) -> str:
    """One line for a checklist prefix: what each repo's build must contain."""
    parts = []
    for t in targets:
        sha = _sha(t["commit"]) or "its merge"
        if t["platform"] in ("ios", "android"):
            ver = (t.get("app") or {}).get("version")
            parts.append(f"the installed {short_name(t['repo'])} app is built from a commit containing {sha}"
                         + (f" (version {ver} or later)" if ver else ""))
        else:
            parts.append(f"the deployed {short_name(t['repo'])} build contains {sha}")
    return "; ".join(parts)


#: An exact image tag pinned as the thing to find: ``image tag
#: SK-2719-in-person-session-4a6351a``, ``(image master-12414e5)``.
_PINNED_TAG_RE = re.compile(
    r"\b(?:running\s+)?(?:image(?:\s+tag)?|tag)\s+`?([A-Za-z0-9][A-Za-z0-9._-]*[-_.][0-9a-f]{7,40})`?",
    re.I,
)


def unpin_tags(text: str, targets: list[dict]) -> tuple[str, int]:
    """Replace an exact image tag a case demands with "a build that contains <merge>".

    The tag a case copies is a deploy that happened once (often the
    deployments-repo PR the ticket links); a later build that contains the
    merge is just as correct, and the exact-tag form would call it blocked.
    """
    shas = [_sha(t["commit"]) for t in targets if t["platform"] not in ("ios", "android") and t["commit"]]
    if not text or not shas:
        return text, 0
    what = "a build that contains merge commit " + " / ".join(shas)
    return _PINNED_TAG_RE.subn(what, text)
