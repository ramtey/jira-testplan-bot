"""n82 mission-control: every source present, each one missing / corrupt /
stale failing closed, HTML escaping, the secrets-file guard, and the CLI."""

from __future__ import annotations

import builtins
import io
import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from typer.testing import CliRunner

from src.app.services import mission_control as mc

NOW = datetime(2026, 12, 31, 18, 0, tzinfo=timezone.utc)
XSS = '<script>alert("x")</script><img src=x onerror=alert(1)>'


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


def _touch(p: Path, when: datetime) -> None:
    ts = when.timestamp()
    os.utime(p, (ts, ts))


def scorecard_json(generated="2026-12-28 09:16 PST") -> dict:
    def row(metric, unit, cur, prev, **extra):
        return {"metric": metric, "unit": unit,
                "months": {"2026-11": {"value": prev, "note": None}, "2026-12": {"value": cur, **extra}}}

    return {"meta": {"project": "SK", "generated_at": generated,
                     "window": {"first_day": "2026-10-01", "last_day": "2026-12-28"},
                     "months": [{"key": "2026-11", "label": "Nov 2026", "partial": False},
                                {"key": "2026-12", "label": "Dec 2026", "partial": True}]},
            "sections": {
                "escaped": {"rows": [row("Escape rate (tickets with an escape / signed off)", "pct", 2.4, 6.4,
                                         num=4, den=166)]},
                "bounce": {"rows": [row("Bounce rate (bounced / entered)", "pct", 14.7, 11.6)]},
                "uat": {"rows": [row("Case pass %", "pct", 11.9, 1.4, num=227, den=1914),
                                 row("Case Not Run %", "pct", 87.2, 98.5),
                                 row("Shared-env share of Not Run (SK-3503)", "pct", 18.2, 32.3),
                                 row("Hands-off runs (of non-cancelled runs)", "pct", 80.1, 99.2),
                                 row("Median run queued → awaiting review (min)", "minutes", 11.0, 5.7),
                                 row("Median run queued → reviewed / signed off (h)", "hours", 0.8, 92.9)]}}}


SCORECARD_MD = """# Quality scorecard: SK, 2026-10-01 to 2026-12-30

Generated 2026-12-30 10:10 PST by `testplan quality-scorecard`.

## 3. UAT automation and shared-env friction

| Metric | Oct 2026 | Nov 2026 | Dec 2026 (partial) |
|---|---|---|---|
| Case pass % | 3.4% (4/116)[9] | 1.4% (33/2334)[11] | 14.3% (286/2002)[11] |
| Shared-env share of Not Run (SK-3503) | 60.7% (68/112)[9] | 32.4% (745/2298)[12] | 19.0% (323/1699)[12] |
| Hands-off runs (of non-cancelled runs) | 0.0% (0/6)[9] | 99.2% (124/125)[13] | 81.2% (121/149)[13] |
| Median run queued → awaiting review (min) | 1.2 (n=6)[9] | 5.7 (n=125)[14] | 11 (n=149)[14] |
| Fail-back rate (fail / sign-offs) | n/a[7] | n/a[7] | 13.3% (6/45)[8] |
"""


def canary_state(last_run=NOW - timedelta(hours=2), alerts=True) -> dict:
    return {"last_run_utc": _iso(last_run),
            "check1_deploy_lag": {"threshold_hours": 24,
                                  "alerts": ({"agent-coach-api": {"lag_hours": 383.9, "ahead_by": 11}}
                                             if alerts else {}),
                                  "ok": ["files-api"]},
            "check2_loki_60m": {"status": "OK", "breaches": [],
                                "counts": {"files-api": {"http_5xx": 0}}},
            "active_alerts": ["deploy_lag: agent-coach-api (11 commits behind)"] if alerts else []}


FIXTURES_TXT = """vault npe token ok (TTL 0h28m)
✓ present  digisign-fixtures — DigiSign 2-role template + sent 2-order envelope
    template and envelope checked
✓ present  mcp-auth-creds — cred-A / cred-B password + TOTP for MCP auth
✗ missing  sso-vault-binding — JumpCloud group binding opens its Vault path
    caps deny on some/path: not bound
? unknown  coach-qa-account — Coach integ QA account in Vault

2 present · 1 missing · 1 unknown (exit 4)
"""


def radar_run(generated=NOW - timedelta(hours=1), status="ok") -> dict:
    return {"generated_at": generated.isoformat(), "status": status, "reason": None,
            "params": {"orgs": ["acme"], "days": 7, "since": "2026-12-24", "authors": [], "repos": []},
            "search": {"scanned": 120, "matched": 120},
            "prs": [{"repo": "acme/api", "url": "https://github.com/acme/api/pull/1",
                     "overlap": {"checked": True, "with": [{"url": "https://github.com/acme/api/pull/2",
                                                            "shared": ["src/a.ts"]}]}},
                    {"repo": "acme/api", "url": "https://github.com/acme/api/pull/2",
                     "overlap": {"checked": True, "with": [{"url": "https://github.com/acme/api/pull/1",
                                                            "shared": ["src/a.ts"]},
                                                           {"url": "https://github.com/acme/api/pull/3",
                                                            "shared": ["src/a.ts", "docs/x.md"]},
                                                           {"url": "https://github.com/acme/api/pull/4",
                                                            "shared": ["docs/x.md", "README.md"]},
                                                           {"url": "https://github.com/acme/api/pull/5",
                                                            "shared": ["docs/x.md"]}]}}],
            "notes": ["5 detected PR(s) not scored (--limit 100)"] if status == "partial" else [],
            "summary": {"prs_found": 12, "prs_scored": 10, "risk": {"HIGH": 3, "MED": 5, "LOW": 2, "UNKNOWN": 0},
                        "routing": {"Fix CI / Review First": 4, "Needs Live Integ QA": 5, "Unit-Only Safe": 1,
                                    "Not checked": 0}, "overlap_pairs": 2}}


def registry() -> dict:
    return {"generated_at": _iso(NOW - timedelta(hours=1)), "sweep": {"last_success": _iso(NOW)},
            "threads": [{"role": "director", "title": "Director", "status": "working: x"},
                        {"role": "lead", "title": "Lead · Bot: Test Plan Bot", "status": "waiting_on_other: y"},
                        {"role": "routine", "title": "Routine · QA: canary", "status": "done (run): z"},
                        {"role": "worker", "title": "W → Bot · n82 mission control", "status": "working: build"}]}


def plan() -> dict:
    return {"updated_at": _iso(NOW - timedelta(hours=1)),
            "items": [{"id": "n1", "done": True, "priority": "P1"}, {"id": "n2", "done": True, "priority": "P2"},
                      {"id": "n3", "done": False, "priority": "P2"}, {"id": "n4", "done": True}]}


SLACK_CFG = {"owner_user_id": "U123", "ack_mode": "quiet", "allowed_peer_bots": ["B1", "B2"],
             "bot_token": "xoxb-should-never-appear", "workspace_url": "https://x.slack.com"}


@pytest.fixture()
def home(tmp_path) -> dict:
    """A full, fresh set of sources under tmp_path."""
    uat = tmp_path / "uat"
    (uat / "radar").mkdir(parents=True)
    agents = tmp_path / "agents"
    agents.mkdir()
    sc = uat / "n69-quality-scorecard-2026-q4.json"
    sc.write_text(json.dumps(scorecard_json()))
    _touch(sc, NOW - timedelta(days=3))
    (agents / "canary.json").write_text(json.dumps(canary_state()))
    fx = uat / "n75-qafix-live-20261231-d.txt"
    fx.write_text(FIXTURES_TXT)
    _touch(fx, NOW - timedelta(hours=4))
    old_fx = uat / "n75-qafix-live-20261230.txt"
    old_fx.write_text("garbage, older file")
    _touch(old_fx, NOW - timedelta(days=1))
    rj = uat / "radar" / "radar-2026-12-31.json"
    rj.write_text(json.dumps(radar_run()))
    (uat / "radar" / "radar-2026-12-31.html").write_text("<html></html>")
    (agents / "registry.json").write_text(json.dumps(registry()))
    (agents / "plan.json").write_text(json.dumps(plan()))
    (agents / "personal-slack-bot-config.json").write_text(json.dumps(SLACK_CFG))
    (agents / "personal-slack-bot-secrets.json").write_text(json.dumps({"bot_token": "xoxb-secret-file"}))
    paths = mc.Paths(scorecard_glob=str(uat / "n69-quality-scorecard-*"), canary_state=str(agents / "canary.json"),
                     fixtures_glob=str(uat / "n75-qafix-live-*.txt"), radar_glob=str(uat / "radar" / "radar-*.json"),
                     registry=str(agents / "registry.json"), plan=str(agents / "plan.json"),
                     slack_config=str(agents / "personal-slack-bot-config.json"))
    return {"paths": paths, "uat": uat, "agents": agents, "tmp": tmp_path}


def build(home):
    return mc.build(home["paths"], now=NOW)


# ---------------------------------------------------------------------------
# All present
# ---------------------------------------------------------------------------


def test_all_present(home):
    agg = build(home)
    p = agg["panels"]
    assert p["scorecard"]["status"] == "ok"
    m = p["scorecard"]["data"]["metrics"]
    assert m["pass_rate"]["value"] == 11.9 and m["pass_rate"]["prev"] == 1.4
    assert m["shared_env_not_run"]["display"] == "18.2%" and m["hands_off"]["value"] == 80.1
    assert m["escape_rate"]["num"] == 4 and m["cycle_to_signoff_h"]["display"] == "0.8 h"
    assert p["scorecard"]["source"]["timestamp"] == "2026-12-28T17:16:00+00:00"

    assert p["canary"]["status"] == "alert" and "1 deploy-lag" in p["canary"]["reason"]
    assert p["canary"]["data"]["loki"]["status"] == "OK"

    fx = p["fixtures"]
    assert fx["status"] == "attention" and fx["data"]["counts"] == {"present": 2, "missing": 1, "unknown": 1}
    assert [b["state"] for b in fx["data"]["badges"]] == ["present", "present", "missing", "unknown"]
    assert fx["source"]["path"].endswith("n75-qafix-live-20261231-d.txt")  # newest, not the older garbage

    rd = p["radar"]
    assert rd["status"] == "ok" and rd["data"]["scanned"] == 120 and rd["data"]["found"] == 12
    assert rd["data"]["risk"]["HIGH"] == 3 and rd["data"]["routing"]["Needs Live Integ QA"] == 5
    assert rd["data"]["hotspot"] == {"repo": "acme/api", "path": "src/a.ts", "prs": 3}
    assert rd["source"]["html"].endswith("radar-2026-12-31.html")

    oc = p["orchestration"]
    assert oc["status"] == "ok"
    reg = oc["data"]["registry"]
    assert reg["roles"] == {"director": 1, "leads": 1, "routines": 1, "workers": 1, "other": 0}
    assert reg["states"]["working"] == 2 and reg["workers"] == ["W → Bot · n82 mission control"]
    assert oc["data"]["plan"] == {"done": 3, "total": 4, "pct": 75.0, "open_by_priority": {"P2": 1}}
    assert oc["data"]["slack"] == {"ack_mode": "quiet", "allowed_peer_bots": 2}

    assert agg["status"] == "alert"
    kpis = {k["key"]: k for k in agg["kpis"]}
    assert kpis["pass_rate"]["display"] == "11.9%" and kpis["plan"]["display"] == "3/4"
    assert kpis["fixtures"]["display"] == "2/4" and kpis["canary_alerts"]["display"] == "1"
    for panel in p.values():
        assert panel["source"]["path"], panel["key"]


# ---------------------------------------------------------------------------
# Missing / corrupt / stale, per source
# ---------------------------------------------------------------------------


def _assert_closed(agg, key, status, needle):
    panel = agg["panels"][key]
    assert panel["status"] == status, panel
    assert needle in (panel["reason"] or ""), panel["reason"]
    kpis = [k for k in agg["kpis"] if k["panel"] == key and k["key"] != "plan"]
    for k in kpis:
        assert k["value"] is None and k["display"] in ("UNKNOWN", "stale"), k
        assert k["status"] != "ok"
    if status == "unknown":
        assert panel["data"] is None


def test_scorecard_missing(home):
    for f in home["uat"].glob("n69-*"):
        f.unlink()
    _assert_closed(build(home), "scorecard", "unknown", "no file matches")


def test_scorecard_md_newer_than_json_wins(home):
    md = home["uat"] / "n69-quality-scorecard-2026-12-30.md"
    md.write_text(SCORECARD_MD)
    _touch(md, NOW - timedelta(days=5))  # the date in the name beats an older mtime
    panel = build(home)["panels"]["scorecard"]
    assert panel["status"] == "ok" and panel["data"]["format"] == "markdown"
    assert panel["source"]["path"].endswith("n69-quality-scorecard-2026-12-30.md")
    assert panel["source"]["picked_by"] == "date in the file name"
    m = panel["data"]["metrics"]
    assert m["pass_rate"]["display"] == "14.3%" and m["pass_rate"]["prev"] == 1.4
    assert m["pass_rate"]["num"] == 286 and m["pass_rate"]["den"] == 2002
    assert m["shared_env_not_run"]["display"] == "19.0%" and m["hands_off"]["display"] == "81.2%"
    assert m["cycle_to_review_min"]["value"] == 11
    assert panel["data"]["month"] == {"key": None, "label": "Dec 2026", "partial": True}
    assert panel["source"]["timestamp"] == "2026-12-30T18:10:00+00:00"
    assert any("next older: n69-quality-scorecard-2026-q4.json" in n for n in panel["notes"])
    kpis = {k["key"]: k for k in build(home)["kpis"]}
    assert kpis["pass_rate"]["display"] == "14.3%" and kpis["shared_env_not_run"]["display"] == "19.0%"


def test_scorecard_json_newer_than_md_wins(home):
    dated = home["uat"] / "n69-quality-scorecard-2026-12-20.md"  # dated before the JSON's mtime day
    dated.write_text(SCORECARD_MD)
    undated = home["uat"] / "n69-quality-scorecard-2026-q4.md"  # same mtime day as the JSON
    undated.write_text(SCORECARD_MD)
    _touch(undated, NOW - timedelta(days=3, minutes=1))
    panel = build(home)["panels"]["scorecard"]
    assert panel["status"] == "ok" and panel["data"]["format"] == "json"
    assert panel["source"]["path"].endswith("n69-quality-scorecard-2026-q4.json")
    assert panel["source"]["picked_by"] == "file modified time"
    assert panel["data"]["metrics"]["pass_rate"]["display"] == "11.9%"
    assert [c.name for c in mc.scorecard_candidates(str(home["uat"] / "n69-quality-scorecard-*"))] == [
        "n69-quality-scorecard-2026-q4.json", "n69-quality-scorecard-2026-q4.md",
        "n69-quality-scorecard-2026-12-20.md"]


@pytest.mark.parametrize("body", [b"# Quality scorecard\n\nno table here\n", b"\xff\xfe\x00 not utf-8 \x80"])
def test_scorecard_unparsable_newest_md_fails_closed(home, body):
    md = home["uat"] / "n69-quality-scorecard-2026-12-30.md"
    md.write_bytes(body)
    agg = build(home)
    _assert_closed(agg, "scorecard", "unknown", "n69-quality-scorecard-2026-12-30.md")
    reason = agg["panels"]["scorecard"]["reason"]
    # It says which older file it did not fall back to, and shows none of its numbers.
    assert "older n69-quality-scorecard-2026-q4.json not shown" in reason
    assert agg["panels"]["scorecard"]["source"]["path"].endswith("2026-12-30.md")


def test_scorecard_corrupt_newest_json_does_not_fall_back(home):
    (home["uat"] / "n69-quality-scorecard-2026-q4.json").write_text("{not json")
    md = home["uat"] / "n69-quality-scorecard-2026-q4.md"
    md.write_text(SCORECARD_MD)
    _touch(md, NOW - timedelta(days=4))
    agg = build(home)
    _assert_closed(agg, "scorecard", "unknown", "newest scorecard n69-quality-scorecard-2026-q4.json unreadable")
    assert "older n69-quality-scorecard-2026-q4.md not shown" in agg["panels"]["scorecard"]["reason"]


def test_scorecard_corrupt_everything(home):
    (home["uat"] / "n69-quality-scorecard-2026-q4.json").write_text("[]")
    _assert_closed(build(home), "scorecard", "unknown", "unreadable")


def test_scorecard_stale(home):
    (home["uat"] / "n69-quality-scorecard-2026-q4.json").write_text(
        json.dumps(scorecard_json(generated="2026-12-01 09:00 PST")))
    agg = build(home)
    _assert_closed(agg, "scorecard", "stale", "stale (")
    assert agg["panels"]["scorecard"]["data"]["metrics"]  # kept, but shown as last-known only


def test_canary_missing_corrupt_stale(home):
    c = home["agents"] / "canary.json"
    c.unlink()
    _assert_closed(build(home), "canary", "unknown", "not found")
    c.write_text("{oops")
    _assert_closed(build(home), "canary", "unknown", "unparsable")
    c.write_text(json.dumps({"check1_deploy_lag": {}}))
    _assert_closed(build(home), "canary", "unknown", "no last_run_utc")
    c.write_text(json.dumps(canary_state(last_run=NOW - timedelta(hours=27))))
    _assert_closed(build(home), "canary", "stale", "27h")


def test_canary_clean_and_partial(home):
    c = home["agents"] / "canary.json"
    c.write_text(json.dumps(canary_state(alerts=False)))
    assert build(home)["panels"]["canary"]["status"] == "ok"
    st = canary_state(alerts=False)
    st["check2_loki_60m"]["status"] = "UNKNOWN"
    c.write_text(json.dumps(st))
    panel = build(home)["panels"]["canary"]
    assert panel["status"] == "partial" and "Loki" in panel["reason"]
    st = canary_state(alerts=False)
    del st["check1_deploy_lag"]
    c.write_text(json.dumps(st))
    assert build(home)["panels"]["canary"]["status"] == "partial"


def test_fixtures_missing_truncated_mismatch_stale(home):
    fx = home["uat"] / "n75-qafix-live-20261231-d.txt"
    fx.write_text(FIXTURES_TXT.replace("2 present · 1 missing · 1 unknown (exit 4)", ""))
    _touch(fx, NOW - timedelta(hours=1))
    _assert_closed(build(home), "fixtures", "unknown", "no summary line")
    fx.write_text(FIXTURES_TXT.replace("2 present", "3 present"))
    _touch(fx, NOW - timedelta(hours=1))
    _assert_closed(build(home), "fixtures", "unknown", "summary says")
    fx.write_text(FIXTURES_TXT)
    _touch(fx, NOW - timedelta(days=4))
    for f in home["uat"].glob("n75-qafix-live-20261230*"):
        f.unlink()
    _assert_closed(build(home), "fixtures", "stale", "stale (4d")
    fx.unlink()
    _assert_closed(build(home), "fixtures", "unknown", "no file matches")


def test_fixtures_all_present_is_ok(home):
    fx = home["uat"] / "n75-qafix-live-20261231-d.txt"
    fx.write_text("✓ present  a — A\n✓ present  b — B\n\n2 present · 0 missing · 0 unknown (exit 0)\n")
    _touch(fx, NOW - timedelta(hours=1))
    assert build(home)["panels"]["fixtures"]["status"] == "ok"


def test_radar_missing_corrupt_stale_partial_not_checked(home):
    rj = home["uat"] / "radar" / "radar-2026-12-31.json"
    rj.write_text(json.dumps(radar_run(status="partial")))
    panel = build(home)["panels"]["radar"]
    assert panel["status"] == "partial" and "not scored" in panel["reason"]
    rj.write_text(json.dumps({"status": "not_checked", "reason": "GitHub auth failed (401)",
                              "generated_at": NOW.isoformat()}))
    _assert_closed(build(home), "radar", "unknown", "GitHub auth failed")
    rj.write_text(json.dumps({"status": "ok", "generated_at": NOW.isoformat()}))
    _assert_closed(build(home), "radar", "unknown", "summary missing")
    rj.write_text("<<<")
    _assert_closed(build(home), "radar", "unknown", "unparsable")
    rj.write_text(json.dumps(radar_run(generated=NOW - timedelta(days=8))))
    _assert_closed(build(home), "radar", "stale", "stale (8d")
    rj.unlink()
    _assert_closed(build(home), "radar", "unknown", "no file matches")


def _scoped_run(generated=NOW - timedelta(minutes=10)) -> dict:
    run = radar_run(generated=generated)
    run["params"]["authors"] = ["kyle", "morgan"]
    run["summary"]["prs_found"] = 4
    run["summary"]["risk"]["HIGH"] = 1
    return run


def test_radar_org_wide_preferred_over_newer_scoped(home):
    org = home["uat"] / "radar" / "radar-2026-12-31.json"
    _touch(org, NOW - timedelta(hours=1))
    scoped = home["uat"] / "radar" / "radar-2026-12-31-kyle-morgan.json"
    scoped.write_text(json.dumps(_scoped_run()))
    _touch(scoped, NOW - timedelta(minutes=10))
    agg = build(home)
    rd = agg["panels"]["radar"]
    assert rd["status"] == "ok" and rd["source"]["path"].endswith("radar-2026-12-31.json")
    assert rd["source"]["scope"] == "org-wide" and rd["title"] == "Swarm PR radar"
    assert rd["data"]["found"] == 12 and rd["data"]["scope"]["kind"] == "org-wide"
    assert {k["key"]: k for k in agg["kpis"]}["radar_high"]["sub"].startswith("org-wide · ")


@pytest.mark.parametrize("org_state", ["stale", "missing", "filter_recorded"])
def test_radar_scoped_fallback_is_labelled(home, org_state):
    org = home["uat"] / "radar" / "radar-2026-12-31.json"
    if org_state == "stale":
        org.write_text(json.dumps(radar_run(generated=NOW - timedelta(days=8))))
        _touch(org, NOW - timedelta(days=8))
    elif org_state == "missing":
        org.unlink()
    else:  # an org-wide name, but the JSON records an author filter
        org.write_text(json.dumps(_scoped_run(generated=NOW - timedelta(days=9))))
        _touch(org, NOW - timedelta(days=9))
    scoped = home["uat"] / "radar" / "radar-2026-12-31-kyle-morgan.json"
    scoped.write_text(json.dumps(_scoped_run()))
    _touch(scoped, NOW - timedelta(minutes=10))
    agg = build(home)
    rd = agg["panels"]["radar"]
    assert rd["status"] == "ok" and rd["source"]["path"].endswith("radar-2026-12-31-kyle-morgan.json")
    assert rd["source"]["scope"] == "scoped" and rd["data"]["scope"]["kind"] == "scoped"
    assert rd["title"] == "Swarm PR radar (scoped: authors kyle, morgan)"
    assert any(n.startswith("SCOPED snapshot (authors kyle, morgan)") for n in rd["notes"])
    want = {"stale": "org-wide radar-2026-12-31.json is stale (8d", "missing": "no org-wide radar snapshot found",
            "filter_recorded": "records a filter (authors kyle, morgan); treated as scoped"}[org_state]
    assert any(want in n for n in rd["notes"]), rd["notes"]
    assert rd["data"]["found"] == 4
    assert {k["key"]: k for k in agg["kpis"]}["radar_high"]["sub"].startswith("SCOPED · ")
    html = mc.render_html(agg)
    assert "Swarm PR radar (scoped: authors kyle, morgan)" in html and "SCOPED · acme" in html


def test_radar_stale_org_wide_without_scoped_shows_stale(home):
    org = home["uat"] / "radar" / "radar-2026-12-31.json"
    org.write_text(json.dumps(radar_run(generated=NOW - timedelta(days=8))))
    older = home["uat"] / "radar" / "radar-2026-12-20.json"  # an older org-wide run is never a "scoped" fallback
    older.write_text(json.dumps(radar_run(generated=NOW - timedelta(days=11))))
    _touch(older, NOW - timedelta(days=11))
    _assert_closed(build(home), "radar", "stale", "stale (8d")
    assert build(home)["panels"]["radar"]["source"]["path"].endswith("radar-2026-12-31.json")


def test_orchestration_parts_fail_closed(home):
    (home["agents"] / "registry.json").write_text("nope")
    agg = build(home)
    oc = agg["panels"]["orchestration"]
    assert oc["status"] == "partial" and oc["parts"]["registry"]["status"] == "unknown"
    assert oc["data"]["registry"] is None and oc["parts"]["plan"]["status"] == "ok"

    p = plan()
    p["updated_at"] = _iso(NOW - timedelta(days=9))
    (home["agents"] / "plan.json").write_text(json.dumps(p))
    agg = build(home)
    assert agg["panels"]["orchestration"]["parts"]["plan"]["status"] == "stale"
    plan_kpi = next(k for k in agg["kpis"] if k["key"] == "plan")
    assert plan_kpi["display"] == "stale" and plan_kpi["value"] is None

    for f in ("registry.json", "plan.json", "personal-slack-bot-config.json"):
        (home["agents"] / f).unlink()
    agg = build(home)
    assert agg["panels"]["orchestration"]["status"] == "unknown"
    assert next(k for k in agg["kpis"] if k["key"] == "plan")["display"] == "UNKNOWN"


def test_registry_stale(home):
    r = registry()
    r["generated_at"] = _iso(NOW - timedelta(hours=30))
    (home["agents"] / "registry.json").write_text(json.dumps(r))
    oc = build(home)["panels"]["orchestration"]
    assert oc["parts"]["registry"]["status"] == "stale" and oc["status"] == "partial"


# ---------------------------------------------------------------------------
# Secrets guard
# ---------------------------------------------------------------------------


def test_secrets_file_never_opened_and_tokens_never_shown(home, monkeypatch):
    opened = []
    real_open = builtins.open
    real_io_open = io.open

    def spy(file, *a, **k):
        opened.append(str(file))
        return real_open(file, *a, **k)

    def spy_io(file, *a, **k):
        opened.append(str(file))
        return real_io_open(file, *a, **k)

    monkeypatch.setattr(builtins, "open", spy)
    monkeypatch.setattr(io, "open", spy_io)
    agg = build(home)
    html = mc.render_html(agg)
    monkeypatch.undo()

    assert opened, "the spy saw no reads; the guard test would prove nothing"
    assert not [f for f in opened if "secret" in Path(f).name.lower()]
    blob = json.dumps(agg) + html
    assert "xoxb" not in blob and "U123" not in blob and "x.slack.com" not in blob
    assert agg["panels"]["orchestration"]["data"]["slack"] == {"ack_mode": "quiet", "allowed_peer_bots": 2}


def test_secret_paths_refused_even_if_configured(home):
    secret = home["agents"] / "personal-slack-bot-secrets.json"
    with pytest.raises(mc.SecretPathRefused):
        mc.read_text(secret)
    link = home["agents"] / "innocent.json"
    link.symlink_to(secret)
    with pytest.raises(mc.SecretPathRefused):
        mc.read_text(link)

    home["paths"].slack_config = str(secret)
    part = build(home)["panels"]["orchestration"]["parts"]["slack"]
    assert part["status"] == "unknown" and "secrets file" in part["reason"] and part["data"] is None

    home["paths"].canary_state = str(secret)
    assert build(home)["panels"]["canary"]["status"] == "unknown"

    # a glob never picks a secrets-named file even when it is the newest match
    s = home["uat"] / "n75-qafix-live-secret.txt"
    s.write_text(FIXTURES_TXT)
    _touch(s, NOW)
    assert "secret" not in Path(build(home)["panels"]["fixtures"]["source"]["path"]).name


def test_slack_config_allow_list_validates_values(home):
    cfg = home["agents"] / "personal-slack-bot-config.json"
    cfg.write_text(json.dumps({"ack_mode": "xoxb-1234-abcd", "allowed_peer_bots": "xoxp-zzz"}))
    data = build(home)["panels"]["orchestration"]["data"]["slack"]
    assert data == {"ack_mode": "unrecognised value (not shown)", "allowed_peer_bots": "unrecognised"}
    cfg.write_text(json.dumps({"ack_mode": "quiet"}))
    assert build(home)["panels"]["orchestration"]["data"]["slack"] == {"ack_mode": "quiet",
                                                                       "allowed_peer_bots": None}


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------


def test_html_escapes_every_source_field(home):
    st = canary_state()
    st["check1_deploy_lag"]["alerts"] = {XSS: {"lag_hours": 30, "ahead_by": 2}}
    st["active_alerts"] = [XSS]
    (home["agents"] / "canary.json").write_text(json.dumps(st))
    fx = home["uat"] / "n75-qafix-live-20261231-d.txt"
    fx.write_text(f"✗ missing  evil — {XSS}\n\n0 present · 1 missing · 0 unknown (exit 4)\n")
    _touch(fx, NOW - timedelta(hours=1))
    run = radar_run()
    run["params"]["authors"] = [XSS]
    run["summary"]["routing"] = {XSS: 1}
    run["prs"][0]["overlap"]["with"][0]["shared"] = [XSS]
    run["prs"][1]["overlap"]["with"] = []
    (home["uat"] / "radar" / "radar-2026-12-31.json").write_text(json.dumps(run))
    r = registry()
    r["threads"][1]["title"] = XSS
    (home["agents"] / "registry.json").write_text(json.dumps(r))

    html = mc.render_html(build(home), out_path=str(home["tmp"] / "out" / "mc.html"))
    assert "<script" not in html.lower()
    assert "onerror=alert" not in html.replace("&quot;", '"').split("&lt;img")[0]  # no live attribute
    assert not re.search(r"<img\b", html)
    assert html.count("&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;") >= 5
    assert "Content-Security-Policy" in html and "default-src 'none'" in html
    assert not re.search(r"""(?:src|href)=["']?https?://""", html)  # no CDN, fonts or remote anything
    assert "@import" not in html and "url(" not in html


def test_html_unknown_and_stale_never_green(home):
    (home["agents"] / "canary.json").unlink()
    (home["uat"] / "radar" / "radar-2026-12-31.json").write_text(
        json.dumps(radar_run(generated=NOW - timedelta(days=10))))
    html = mc.render_html(build(home))
    canary = html.split("Morning integ canary</span>")[1].split("</h2>")[0]
    assert "s-unknown" in canary and "s-ok" not in canary
    assert "not checked (" in html
    radar = html.split("Swarm PR radar</span>")[1].split("</h2>")[0]
    assert "s-stale" in radar
    assert "last known values, not current" in html


def test_html_radar_link_is_relative(home):
    out = home["tmp"] / "n82" / "mc.html"
    html = mc.render_html(build(home), out_path=str(out))
    assert 'href="../uat/radar/radar-2026-12-31.html"' in html


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _patch_settings(monkeypatch, paths: mc.Paths):
    from src.app.config import settings

    for f, attr in (("scorecard_glob", "mission_control_scorecard_glob"),
                    ("canary_state", "mission_control_canary_state"),
                    ("fixtures_glob", "mission_control_fixtures_glob"), ("radar_glob", "mission_control_radar_glob"),
                    ("registry", "mission_control_registry"), ("plan", "mission_control_plan"),
                    ("slack_config", "mission_control_slack_config")):
        monkeypatch.setattr(settings, attr, getattr(paths, f))


def test_cli_json_and_html(home, monkeypatch):
    from src.cli.main import app

    # Fresh relative to the real clock, so the CLI's own now() sees them as current.
    real_now = datetime.now(timezone.utc)
    sc = scorecard_json(generated=(real_now - timedelta(hours=1)).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M")
                        + " UTC")
    (home["uat"] / "n69-quality-scorecard-2026-q4.json").write_text(json.dumps(sc))
    (home["agents"] / "canary.json").write_text(json.dumps(canary_state(last_run=real_now - timedelta(hours=1))))
    _touch(home["uat"] / "n75-qafix-live-20261231-d.txt", real_now - timedelta(hours=1))
    (home["uat"] / "radar" / "radar-2026-12-31.json").write_text(json.dumps(radar_run(generated=real_now)))
    r, p = registry(), plan()
    r["generated_at"] = p["updated_at"] = _iso(real_now)
    (home["agents"] / "registry.json").write_text(json.dumps(r))
    (home["agents"] / "plan.json").write_text(json.dumps(p))
    _patch_settings(monkeypatch, home["paths"])

    out = CliRunner().invoke(app, ["mission-control", "--json"])
    assert out.exit_code == 0, out.output
    agg = json.loads(out.output)
    assert agg["tool"] == "mission-control" and set(agg["panels"]) == {
        "scorecard", "canary", "fixtures", "radar", "orchestration"}
    assert "xoxb" not in out.output

    target = home["tmp"] / "render"
    out = CliRunner().invoke(app, ["mission-control", "--html", str(target) + "/", "--json-out",
                                   str(target / "mc.json")], env={"COLUMNS": "200"})
    assert out.exit_code == 0, out.output
    htmls = list(target.glob("mission-control-*.html"))
    assert len(htmls) == 1 and htmls[0].read_text().startswith("<!doctype html>")
    assert json.loads((target / "mc.json").read_text())["panels"]["radar"]["status"] == "ok"
    assert "Mission control: ALERT" in out.output and "wrote" in out.output

    (home["agents"] / "canary.json").unlink()
    out = CliRunner().invoke(app, ["mission-control"], env={"COLUMNS": "200"})
    assert out.exit_code == 1 and "UNKNOWN" in out.output
