"""The plan's "Security exploratory" list (n38 phase 1).

The diff-triggered security section (``security_surfaces``) only asks for
cases when a ticket's diff touches a route. Old code nobody is changing is
never re-tested that way. This list closes part of that gap: whenever a
ticket's PRs touch a repo that maps to a product in the local authz targets
file, the plan lists

* that product's authz-pair routes (run with ``testplan authz-check``), and
* the open items the file names for each touched repo, as "re-check".

It sits **outside the progress key**, like the plan-shape-v2 out-of-UAT lists:
no case id, no section count in the fingerprint, nothing a tester marks. Its
results live on the UAT run (``security_exploratory`` there), recorded by
``authz-check``. Everything it says comes from the local targets file, never
from this public repo, and it is empty when that file is absent.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

from . import authz_check as ac

KEY = "security_exploratory"


def touched_repos(dev_infos: Iterable[Optional[dict]]) -> set[str]:
    return {str(pr.get("repository")).strip().lower() for dev in dev_infos
            for pr in ((dev or {}).get("pull_requests") or [])
            if isinstance(pr, dict) and pr.get("repository")}


def _load_quiet() -> Optional[dict]:
    try:
        return ac.load_targets(ac.targets_path())
    except (ac.Refused, OSError):
        return None


def build(dev_infos: Iterable[Optional[dict]], config: Optional[dict] = None) -> list[dict]:
    config = config if config is not None else _load_quiet()
    if not config:
        return []
    repos = touched_repos(dev_infos)
    if not repos:
        return []
    out: list[dict] = []
    for product, pcfg in (config.get("products") or {}).items():
        pcfg = pcfg or {}
        mine = {str(r).lower() for r in pcfg.get("repos") or []} & repos
        if not mine:
            continue
        name = ac.product_name(config, product)
        for r in config.get("routes") or []:
            if isinstance(r, dict) and r.get("product") == product and r.get("id"):
                out.append({"product": name, "kind": "authz_pair", "route": str(r["id"]),
                            "title": str(r.get("title") or r["id"]),
                            "check": "Account B reads its own object; account A reads B's (must be denied); "
                                     "anonymous (must be denied).",
                            "how": f"testplan authz-check --route {r['id']}"})
        items = pcfg.get("open_items") or {}
        for repo in sorted(mine):
            for item in next((v for k, v in items.items() if str(k).lower() == repo), None) or []:
                out.append({"product": name, "kind": "open_item", "repo": repo, "title": str(item),
                            "check": "Re-check: still open or fixed?"})
    return out


def attach(test_plan: Any, dev_infos: Iterable[Optional[dict]], config: Optional[dict] = None) -> int:
    """Set the plan's list; returns how many entries it has. Never raises:
    a broken targets file means no list, not a failed plan."""
    try:
        entries = build(list(dev_infos), config)
    except Exception:
        entries = []
    setattr(test_plan, KEY, entries or None)
    return len(entries)
