"""Backend checks (t2): a server-side effect is confirmed from logs, not the screen.

A success toast does not show that the calculation was saved or the webhook
fired. A case whose Expected is a server-side effect now carries a hint
derived from the plan (the request it sends, a quoted log text, the build's
cluster); the runner queries non-production Loki through grafana-npe and
records "confirmed", "not found" or "could not check (reason)". A could-not-
check is Not Run, never a pass or a failure (the transient-failure-stated-as-
fact rule), and production is refused at every step.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from src.app import backend_check as bc
from src.app.config import settings
from src.app.services import uat_runs
from src.app.services.uat_runs import RunRefused
from src.cli.commands import uat_run_cmd as cmd
from src.uat_mcp import server as uat_mcp

NOW = datetime(2026, 12, 16, 20, 30, tzinfo=timezone.utc)
CALC = "skyslope/agent-calculator"
INTEG = [{"repo": CALC, "platform": "backend", "env": "integ.integ-west"}]


def _iso(dt: datetime) -> str:
    return dt.isoformat().replace("+00:00", "Z")


# ------------------------------------------------------------ deriving the hint


def _case(**kw):
    base = {"title": "t", "surface": "backend_http", "verification_channel": "outside_http",
            "environment": "integ — https://agent-calculator-integ.skyslope.com"}
    return base | kw


def test_a_saved_record_becomes_a_request_query_on_the_service():
    """SK-2321 happy_path:1 shape: the edit is saved, the plan names the PATCH."""
    case = _case(expected="200. The owner's edit is saved and attribution is unchanged.",
                 route_sources=[{"method": "PATCH", "path": "/v1/calculations/:id", "source": "a.ts:1"}])
    h = bc.derive_backend_check(case, repos=[CALC], builds=INTEG)
    assert h["effect"] == "The owner's edit is saved and attribution is unchanged."
    assert h["selector"] == '{cluster="integ-west", container="agent-calculator"}'
    assert h["logql"] == ('{cluster="integ-west", container="agent-calculator"} '
                          '|~ "PATCH [^ ]*/v1/calculations/[^/ ?]+"')
    assert h["liveness_logql"].startswith("sum(count_over_time({cluster=\"integ-west\"")
    assert bc.check_query(h["logql"], _iso(NOW - timedelta(minutes=10)), _iso(NOW), now=NOW) is None


def test_a_quoted_log_line_is_searched_for_as_text():
    """SK-3298 edge_cases:2: the Expected quotes the circuit-breaker log lines."""
    case = _case(expected="The log shows 'Circuit half-open' followed by 'Circuit opened'.",
                 route_sources=[{"method": "POST", "path": "/api/spoke/property"}])
    h = bc.derive_backend_check(case, repos=[CALC], builds=INTEG)
    assert h["logql"].endswith('|= "Circuit half-open"'), "the log claim wins over the request"


@pytest.mark.parametrize("expected", [
    "403 with message 'Only the owner can add calculations.'. No calculation is stored for S.",
    "401 {\"message\":\"Unauthorized\"}. Nothing is stored.",
    "The picker closes and the wheel change to OR was not saved.",
    "Office names are left as they were stored.",
    "If the calculation is created, ownerId equals A, the Forms owner, and never U.",
    "The case is written as runnable and names no environment.",
    "The dialog is about 880px wide.",
])
def test_no_hint_without_a_positive_server_side_effect(expected):
    case = _case(expected=expected, route_sources=[{"method": "POST", "path": "/v1/calculations"}])
    assert bc.derive_backend_check(case, repos=[CALC], builds=INTEG) is None


@pytest.mark.parametrize("expected", [
    "Every returned file has DocumentCount greater than 0 and was created after 2023-01-01.",  # SK-3031
])
def test_a_date_filter_is_not_an_effect(expected):
    case = _case(expected=expected, route_sources=[{"method": "GET", "path": "/files"}])
    assert bc.derive_backend_check(case, repos=[CALC], builds=INTEG) is None


def test_apostrophes_and_elided_quotes_are_not_log_texts():
    """SK-2926 ("can't be imported") and SK-2925 ('… timeout|upstream_error …')."""
    case = _case(expected="The file is created. The log shows the parcel can't be imported, "
                          "and logs 'lookup timeout|upstream_error …'.")
    h = bc.derive_backend_check(case, repos=[CALC], builds=INTEG)
    assert "logql" not in h


def test_a_saved_effect_looks_for_the_write_not_the_read():
    """SK-2321 happy_path:1 named both the PATCH and a getCalculation read."""
    case = _case(expected="The owner's edit is saved.",
                 route_sources=[{"method": "PATCH", "path": "/v1/calculations/:id"},
                                {"method": "POST", "path": "/trpc/calculation.getCalculation"}])
    assert bc.derive_backend_check(case, repos=[CALC], builds=INTEG)["logql"].endswith(
        '|~ "PATCH [^ ]*/v1/calculations/[^/ ?]+"')


def test_a_device_log_is_not_a_service_log():
    """SK-3340 edge_cases:0: 'ephemeral browsing unsupported' is logged by the Android module."""
    case = _case(surface="mobile", expected="'ephemeral browsing unsupported' is logged.",
                 signal_sources=[{"claim": "logged", "line": "patches/x (Android module log call)"}])
    assert bc.derive_backend_check(case, repos=[CALC], builds=INTEG) is None


def test_unit_test_and_manual_cases_get_no_hint():
    case = _case(expected="The order is saved.", route_sources=[{"method": "POST", "path": "/orders"}])
    assert bc.derive_backend_check(case | {"verification_channel": "unit_test_only"}, repos=[CALC], builds=INTEG) is None
    assert bc.derive_backend_check(case | {"surface": "manual_only"}, repos=[CALC], builds=INTEG) is None


def test_a_client_only_case_gets_no_hint():
    case = _case(surface="mobile", expected="The order is saved.")
    assert bc.derive_backend_check(case, repos=["skyslope/forms-android"],
                                   builds=[{"repo": "skyslope/forms-android", "platform": "mobile"}]) is None


def test_production_is_never_queried():
    case = _case(expected="The order is saved.", environment="prod — after release",
                 route_sources=[{"method": "POST", "path": "/orders"}])
    h = bc.derive_backend_check(case, repos=[CALC], builds=INTEG)
    assert "logql" not in h and "non-production" in h["unavailable"]
    prod_build = [{"repo": CALC, "platform": "backend", "env": "prod.prod-west"}]
    h = bc.derive_backend_check(_case(expected="The order is saved.",
                                      route_sources=[{"method": "POST", "path": "/orders"}]),
                                repos=[CALC], builds=prod_build)
    assert "logql" not in h and "prod.prod-west" in h["unavailable"]


def test_no_text_to_look_for_says_so():
    case = _case(expected="A warning is in the pod logs.", verification_channel="logs_or_traces",
                 signal_sources=[{"claim": "warning logged", "line": "src/externals/primeDb.ts:60-64"}])
    h = bc.derive_backend_check(case, repos=[CALC], builds=INTEG)
    assert "logql" not in h and "primeDb.ts:60-64" in h["unavailable"]


def test_no_deploy_env_falls_back_to_integ_namespaces():
    case = _case(expected="The order is saved.", route_sources=[{"method": "POST", "path": "/orders"}])
    h = bc.derive_backend_check(case, repos=[CALC], builds=[{"repo": CALC, "status": "unverified"}])
    assert h["selector"] == '{namespace=~"integ-.+", container="agent-calculator"}'


# ------------------------------------------------------------ the query a runner may record


GOOD = '{cluster="integ-west", container="agent-calculator"} |= "POST /v1/calculations"'


@pytest.mark.parametrize("logql, why", [
    ('{cluster="prod-west", container="agent-calculator"} |= "x"', "non-production"),
    ('{namespace="forms", container="forms-api"} |= "x"', "non-production"),
    ('{namespace=~"integ-.+|prod-.+", container="forms-api"} |= "x"', "production"),
    ('{namespace=~".+", container="forms-api"} |= "x"', "production"),
    ('{namespace!="integ-fnf", container="forms-api"} |= "x"', "positive"),
    ('{container="agent-calculator"} |= "x"', "must name a non-production"),
    ('{cluster="integ-west"} |= "x"', "name the service"),
    ('{cluster="integ-west", container="agent-calculator"}', "filter lines"),
    ('rate({cluster="integ-west"}[5m])', "stream selector"),
])
def test_queries_outside_npe_or_unbounded_are_refused(logql, why):
    assert why in bc.check_query(logql, _iso(NOW - timedelta(minutes=5)), _iso(NOW), now=NOW)


def test_the_window_is_bounded():
    assert bc.check_query(GOOD, _iso(NOW - timedelta(minutes=5)), _iso(NOW), now=NOW) is None
    assert "at most 60" in bc.check_query(GOOD, _iso(NOW - timedelta(minutes=61)), _iso(NOW), now=NOW)
    assert "last 24 hours" in bc.check_query(GOOD, _iso(NOW - timedelta(hours=30)),
                                             _iso(NOW - timedelta(hours=29, minutes=50)), now=NOW)
    assert "RFC 3339" in bc.check_query(GOOD, "now-15m", "now", now=NOW)


# ------------------------------------------------------------ outcome and gate


def test_outcomes():
    assert bc.outcome(error=None, stream_lines=40, matched=1) == ("confirmed", None)
    assert bc.outcome(error=None, stream_lines=40, matched=0) == ("not_found", None)
    o, why = bc.outcome(error=None, stream_lines=0, matched=0)
    assert o == "could_not_check" and "logged nothing" in why, "no stream is not 'not found'"
    o, why = bc.outcome(error=None, stream_lines=None, matched=0)
    assert o == "could_not_check" and "wrong selector" in why
    assert bc.outcome(error="Grafana 502", stream_lines=None, matched=0) == ("could_not_check", "Grafana 502")


HINT = {"effect": "saved", "logql": GOOD}
SHOT = {"kind": "screenshot", "ref": "/e/s.png"}


def _item(outcome):
    return {"kind": "backend_check", "ref": "/e/backend/001.json", "outcome": outcome}


def test_could_not_check_is_never_a_pass_or_a_failure():
    for status in ("passed", "failed"):
        assert "not_run backend_unchecked" in bc.gate(status, [SHOT, _item("could_not_check")], HINT)
    assert bc.gate("not_run", [_item("could_not_check")], HINT) is None


def test_the_screen_alone_never_passes_a_backend_effect():
    assert "confirm it with backend_check" in bc.gate("passed", [SHOT], HINT)
    assert "cannot be checked here" in bc.gate("passed", [SHOT], {"effect": "x", "unavailable": "prod"})
    assert bc.gate("passed", [SHOT, _item("confirmed")], HINT) is None
    assert bc.gate("passed", [SHOT], None) is None, "no hint, no change"
    assert bc.gate("failed", [SHOT], HINT) is None, "a failure seen on screen stands"


def test_not_found_never_passes():
    assert "no matching log line" in bc.gate("passed", [SHOT, _item("not_found")], HINT)
    assert bc.gate("failed", [SHOT, _item("not_found")], HINT) is None


def test_log_lines_lose_emails_and_secrets():
    line = ('user jane.doe+qa@skyslope.com saved calc password=hunter22 "token":"abc123def" '
            'key sk-live_ABCDEFGHIJKLMNOPQRSTUV')
    out = bc.scrub_line(line)
    assert "jane.doe" not in out and "<email>" in out
    assert "hunter22" not in out and "abc123def" not in out and "ABCDEFGHIJ" not in out


# ------------------------------------------------------------ the runner's results server


@pytest.fixture
def mcp_env(tmp_path, monkeypatch):
    case = {"id": "happy_path:1", "backend_check": HINT | {"selector": '{cluster="integ-west"}'}}

    async def fake_case(env, case_id):
        return case if case_id == case["id"] else {"error": "unknown_case_id"}

    monkeypatch.setattr(uat_mcp, "_get_case", fake_case)
    return {"api": "http://x", "run_id": "1", "leg": "calc", "evidence": str(tmp_path), "hosts": set(),
            "methods": set(), "logs": "grafana-npe", "logs_why": ""}


def _window():
    now = datetime.now(timezone.utc)
    return _iso(now - timedelta(minutes=10)), _iso(now)


@pytest.mark.asyncio
async def test_a_confirmed_check_is_saved_scrubbed(mcp_env):
    start, end = _window()
    res = await uat_mcp._backend_check(mcp_env, {
        "case_id": "happy_path:1", "logql": GOOD, "start": start, "end": end, "stream_lines": 812,
        "matched_lines": [{"timestamp": "1797452791788724252",
                           "line": "   POST /v1/calculations 201 48ms user=a.b@skyslope.com "
                                   "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJlMTIz"}]})
    assert res["outcome"] == "confirmed"
    assert res["evidence_item"]["kind"] == "backend_check" and res["evidence_item"]["outcome"] == "confirmed"
    saved = open(res["ref"]).read()
    record = json.loads(saved)
    assert record["logql"] == GOOD and record["matched"] == 1 and record["effect"] == "saved"
    assert "a.b@skyslope.com" not in saved and "eyJhbGci" not in saved
    assert "POST /v1/calculations 201" in saved


@pytest.mark.asyncio
async def test_a_production_query_is_refused_and_nothing_saved(mcp_env, tmp_path):
    start, end = _window()
    res = await uat_mcp._backend_check(mcp_env, {
        "case_id": "happy_path:1", "logql": GOOD.replace("integ-west", "prod-west"),
        "start": start, "end": end, "stream_lines": 3, "matched_lines": []})
    assert res["error"] == "query_refused"
    assert not (tmp_path / "backend").exists()


@pytest.mark.asyncio
async def test_no_log_access_is_could_not_check(mcp_env):
    env = mcp_env | {"logs": "", "logs_why": "UAT_BACKEND_LOGS_MCP is not set"}
    res = await uat_mcp._backend_check(env, {"case_id": "happy_path:1"})
    assert res["outcome"] == "could_not_check"
    assert "UAT_BACKEND_LOGS_MCP is not set" in res["reason"]
    assert "not_run backend_unchecked" in res["next"]


def test_the_index_says_which_cases_need_a_backend_check():
    run = {"leg": "calc", "legs": {"calc": {}}, "cases": [
        {"id": "a", "backend_check": HINT}, {"id": "b", "backend_check": None}]}
    out = uat_mcp.compact(run, logs="grafana-npe")
    assert [c["backend_check"] for c in out["cases"]] == [True, False]
    assert out["backend_logs"]["tool"] == "mcp__grafana-npe__query_loki_logs"
    assert uat_mcp.compact(run, logs_why="off")["backend_logs"] == {"server": None, "why": "off"}


# ------------------------------------------------------------ the dispatcher hands over NPE only


def _claude_json(tmp_path, monkeypatch, servers):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    (tmp_path / "cfg").mkdir(exist_ok=True)
    (tmp_path / "cfg" / ".claude.json").write_text(json.dumps({"mcpServers": servers}))


NPE = {"type": "http", "url": "https://mcp.grafana.com/mcp", "headers": {"X-Grafana-URL": "https://npe.grafana.net"}}
PROD = {"type": "http", "url": "https://mcp.grafana.com/mcp", "headers": {"X-Grafana-URL": "https://prod.grafana.net"}}


def _logs_settings(monkeypatch, name, url="https://npe.grafana.net"):
    monkeypatch.setattr(settings, "uat_backend_logs_mcp", name)
    monkeypatch.setattr(settings, "uat_backend_logs_grafana_url", url)


def test_the_npe_server_is_handed_over_with_two_read_tools(tmp_path, monkeypatch):
    _claude_json(tmp_path, monkeypatch, {"grafana-npe": NPE, "grafana-prod": PROD})
    _logs_settings(monkeypatch, "grafana-npe")
    monkeypatch.setattr(cmd, "_mcp_command", lambda: "/bin/true")
    prof = {"cwd": str(tmp_path), "surfaces": ["backend_http"], "context": {}}
    servers = cmd._mcp_servers(prof, {})["mcpServers"]
    assert list(servers) == [cmd.MCP_NAME, "grafana-npe"], "never grafana-prod"
    flags = cmd.tool_flags(prof)
    allowed = flags[1:flags.index("--disallowedTools")]
    assert allowed == [f"mcp__{cmd.MCP_NAME}", "mcp__grafana-npe__query_loki_logs",
                       "mcp__grafana-npe__list_loki_label_values"]
    assert "backend_logs: grafana-npe" in cmd.build_prompt({"ticket_key": "SK-1", "run_id": 1, "evidence_dir": "/e"},
                                                           "calc", prof)


def test_a_server_pointing_at_another_grafana_is_not_handed_over(tmp_path, monkeypatch):
    _claude_json(tmp_path, monkeypatch, {"grafana-npe": PROD})
    _logs_settings(monkeypatch, "grafana-npe")
    name, spec, why = cmd.backend_logs({"cwd": str(tmp_path)})
    assert name is None and "prod.grafana.net" in why
    _claude_json(tmp_path, monkeypatch, {"grafana-prod": PROD})
    _logs_settings(monkeypatch, "grafana-prod", "https://prod.grafana.net")
    assert cmd.backend_logs({"cwd": str(tmp_path)})[0] is None, "a prod-named server is refused even if configured"


def test_unset_or_opted_out_means_no_log_access(tmp_path, monkeypatch):
    _claude_json(tmp_path, monkeypatch, {"grafana-npe": NPE})
    _logs_settings(monkeypatch, "")
    assert "UAT_BACKEND_LOGS_MCP is not set" in cmd.backend_logs({"cwd": str(tmp_path)})[2]
    _logs_settings(monkeypatch, "grafana-npe")
    assert "turns backend log checks off" in cmd.backend_logs({"cwd": str(tmp_path), "backend_logs": False})[2]
    prompt = cmd.build_prompt({"ticket_key": "SK-1", "run_id": 1, "evidence_dir": "/e"}, "calc",
                              {"cwd": str(tmp_path), "backend_logs": False})
    assert "backend_logs: none" in prompt and "backend_unchecked" in prompt


# ------------------------------------------------------------ the run service enforces it


from tests.test_uat_runs import API, MOBILE, TARGETS, _live_plan, db  # noqa: E402,F401

SAVES = {
    "happy_path": [
        {"title": "Creating an order saves it", "surface": "backend_http", "verification_channel": "outside_http",
         "environment": "integ", "expected": "201. The order is saved.",
         "route_sources": [{"method": "POST", "path": "/orders", "source": "src/orders/handler.ts:4"}]},
        {"title": "Order list renders", "surface": "backend_http", "expected": "200 with the list."},
    ],
    "edge_cases": [], "integration_tests": [], "regression_checklist": [],
}
API_ONLY = {"api": {"repos": [API], "surfaces": ["backend_http"], "agent": "qa-runner",
                    "cwd": "/tmp", "settings": "/tmp/s.json"}}


async def _saves_run(db, monkeypatch):
    await _live_plan(db, body=SAVES)

    async def fake_read(key, jira=None):
        return {"issue_type": "Story", "status": "In Testing", "dev_status_unavailable": False,
                "targets": TARGETS, "pr_count": 1,
                "builds": [{"repo": API, "status": "included", "platform": "backend",
                            "env": "integ.integ-west", "merge_commit": "x"}]}

    monkeypatch.setattr(uat_runs, "read_ticket_builds", fake_read)
    return await uat_runs.start_run(db, ticket_key="SK-1", profiles=API_ONLY)


@pytest.mark.asyncio
async def test_the_run_view_carries_the_hint_and_the_service_enforces_it(db, monkeypatch):
    run = await _saves_run(db, monkeypatch)
    view = await uat_runs.run_view(db, run, leg="api")
    hints = {c["id"]: c["backend_check"] for c in view["cases"]}
    assert hints["happy_path:0"]["logql"] == '{cluster="integ-west", container="orders-api"} |~ "POST [^ ]*/orders"'
    assert hints["happy_path:1"] is None

    with pytest.raises(RunRefused) as e:
        await uat_runs.record_result(db, run, leg="api", payload={"attempt_id": run.legs["api"]["attempt_id"],
            "case_id": "happy_path:0", "status": "passed", "evidence": [SHOT]})
    assert e.value.code == "backend_check" and e.value.status == 422
    with pytest.raises(RunRefused):
        await uat_runs.record_result(db, run, leg="api", payload={"attempt_id": run.legs["api"]["attempt_id"],
            "case_id": "happy_path:0", "status": "failed", "evidence": [SHOT, _item("could_not_check")]})
    ok = await uat_runs.record_result(db, run, leg="api", payload={"attempt_id": run.legs["api"]["attempt_id"],
        "case_id": "happy_path:0", "status": "not_run", "evidence": [_item("could_not_check")],
        "not_run": {"code": "backend_unchecked", "detail": "Grafana answered 502"}})
    assert ok["recorded"]
    ok = await uat_runs.record_result(db, run, leg="api", payload={"attempt_id": run.legs["api"]["attempt_id"],
        "case_id": "happy_path:0", "status": "passed", "evidence": [SHOT, _item("confirmed")]})
    assert ok["recorded"]
    # A case without a backend effect is unchanged.
    ok = await uat_runs.record_result(db, run, leg="api", payload={"attempt_id": run.legs["api"]["attempt_id"],
        "case_id": "happy_path:1", "status": "passed", "evidence": [SHOT]})
    assert ok["recorded"]


# ------------------------------------------------------------ a gap worker's own backend check (n63)
#
# SK-3343: a hand qa-runner verified the backend effects itself (a Loki line,
# an HTTP answer) but mark-gap.sh had no way to say so, and the gap route
# refused every pass on those cases (backend_check, 422). Now the worker sends
# {source, query, observed, observed_at}; the server holds it to strict rules
# and records the same item a runner check gives, marked recorded_by: worker.

RUN_MADE = NOW - timedelta(hours=2)
WGOOD = {"source": "loki_log", "query": '{cluster="integ-west", container="orders-api"} |~ "POST [^ ]*/orders"',
        "observed": "2026-12-16T20:10:03Z POST /orders 201 id=8812", "observed_at": _iso(NOW - timedelta(minutes=20))}


def _worker(raw, **kw):
    return bc.worker_evidence(raw, not_before=RUN_MADE, now=NOW, **kw)


def test_a_worker_check_becomes_a_confirmed_item_marked_as_the_worker_s():
    item, why = _worker(WGOOD)
    assert why is None
    assert item["kind"] == "backend_check" and item["outcome"] == "confirmed"
    assert item["recorded_by"] == "worker" and item["source"] == "loki_log"
    assert item["query"] == WGOOD["query"] and item["observed"] == WGOOD["observed"]
    assert item["observed_at"] == "2026-12-16T20:10:00Z"
    assert "Backend confirmed by worker (loki_log" in item["text"] and "201 id=8812" in item["text"]
    assert bc.gate("passed", [item], HINT) is None, "the gate reads it like a runner check"


@pytest.mark.parametrize("source,query", [
    ("http_response", "POST https://orders-integ.example.com/orders"),
    ("api_read", "GET /orders/8812"),
    ("db_row", "SELECT status FROM orders WHERE id = 8812"),
])
def test_each_known_source_is_taken(source, query):
    item, why = _worker(WGOOD | {"source": source, "query": query})
    assert why is None and item["source"] == source


@pytest.mark.parametrize("field", ["source", "query", "observed", "observed_at"])
def test_a_missing_field_is_named(field):
    raw = {k: v for k, v in WGOOD.items() if k != field}
    item, why = _worker(raw)
    assert item is None and f"backend_check.{field} is missing" in why


@pytest.mark.parametrize("field,value,said", [
    ("query", "", "backend_check.query is empty"),
    ("query", "   \t ", "backend_check.query is empty"),
    ("observed", "", "backend_check.observed is empty"),
    ("observed", "  ", "backend_check.observed is empty"),
    ("observed", 201, "backend_check.observed must be text"),
    ("observed", "ok", "backend_check.observed 'ok' says nothing"),
    ("observed", "Verified", "says nothing"),
    ("observed", "CHECKED.", "says nothing"),
    ("observed", "n/a", "says nothing"),
    ("observed", "See above", "says nothing"),
    ("observed", "passed", "says nothing"),
    ("observed", "Looks good!", "says nothing"),
    ("observed", "verified, looks good, all ok", "says nothing"),
    ("observed", "✅", "says nothing"),
    ("query", "LGTM", "backend_check.query 'LGTM' says nothing"),
    ("observed", "201 id", "is too short"),
    ("query", "{a=1}", "is too short"),
    ("source", "grafana", "is not a known kind"),
    ("source", "", "is not a known kind"),
    ("query", "orders saved fine", "must be the LogQL you ran"),
    ("observed_at", "yesterday", "must be an RFC 3339 time"),
    ("observed_at", "", "must be an RFC 3339 time"),
    ("observed_at", 1766000000, "must be an RFC 3339 time"),
    ("observed_at", _iso(NOW + timedelta(hours=1)), "is in the future"),
    ("observed_at", _iso(RUN_MADE - timedelta(days=2)), "is before this run was made"),
])
def test_empty_placeholder_or_malformed_fields_are_refused(field, value, said):
    item, why = _worker(WGOOD | {field: value})
    assert item is None and said in why and f"backend_check.{field}" in why


@pytest.mark.parametrize("source,query,said", [
    ("http_response", "the orders endpoint", "must name the endpoint"),
    ("db_row", "the orders thing for 8812", "must be the read you ran"),
    ("loki_log", '{cluster="prod-west", container="orders-api"} |= "saved" prod', "non-production only"),
])
def test_the_query_must_be_what_was_run_and_not_production(source, query, said):
    item, why = _worker(WGOOD | {"source": source, "query": query})
    assert item is None and said in why


def test_not_an_object_is_refused():
    assert "must be an object" in _worker("loki_log: saved")[1]


def test_a_little_before_the_run_and_a_little_clock_skew_are_allowed():
    assert _worker(WGOOD | {"observed_at": _iso(RUN_MADE - timedelta(minutes=30))})[1] is None
    assert _worker(WGOOD | {"observed_at": _iso(NOW + timedelta(minutes=2))})[1] is None
    # A run read back from Mongo has a naive created_at.
    item, why = bc.worker_evidence(WGOOD, not_before=RUN_MADE.replace(tzinfo=None), now=NOW)
    assert why is None


def test_emails_and_tokens_never_reach_the_record():
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4eHh4eHh4eCJ9.c2lnbmF0dXJlc2lnbmF0dXJl"
    item, why = _worker(WGOOD | {
        "source": "http_response",
        "query": "GET https://orders-integ.example.com/orders/1?X-Amz-Signature=abcdef1234567890&a=1",
        "observed": f"201 owner=jane.doe@skyslope.com Authorization: Bearer {jwt} password=hunter22"})
    assert why is None
    blob = json.dumps(item)
    for secret in ("jane.doe", jwt, "hunter22", "abcdef1234567890"):
        assert secret not in blob


# ------------------------------------------------------------ the gap route takes it


from tests.test_uat_runs import api  # noqa: E402,F401


async def _saves_gap_run(db, monkeypatch):
    """A run awaiting review whose backend case happy_path:0 was left uncovered."""
    from src.app.repositories import uat_run_repository
    run = await _saves_run(db, monkeypatch)
    await uat_runs.record_result(db, run, leg="api", payload={"attempt_id": run.legs["api"]["attempt_id"],
        "case_id": "happy_path:0", "status": "not_run", "evidence": [_item("could_not_check")],
        "not_run": {"code": "backend_unchecked", "detail": "no log server on this leg"}})
    await uat_runs.record_result(db, run, leg="api", payload={"attempt_id": run.legs["api"]["attempt_id"],
        "case_id": "happy_path:1", "status": "not_run",
        "not_run": {"code": "not_automatable", "detail": "needs a person"}})
    await db["uat_runs"].update_one({"_id": run.id}, {"$set": {"status": "awaiting_review"}})
    return await uat_run_repository.get(db, run.id)


def _now_check(**kw):
    return WGOOD | {"observed_at": _iso(datetime.now(timezone.utc) - timedelta(minutes=1))} | kw


@pytest.mark.asyncio
async def test_a_gap_worker_passes_a_backend_case_with_its_own_check(db, monkeypatch, api):
    from src.app.repositories import uat_run_repository
    from src.app.services import uat_gap
    run = await _saves_gap_run(db, monkeypatch)
    gap = {g["id"]: g for g in (await uat_gap.gap(db, run))["gap"]}
    assert gap["happy_path:0"]["backend_check"]["effect"] and gap["happy_path:1"]["backend_check"] is None

    async with api as c:
        url = f"/uat-runs/{run.id}/gap/results"
        # The screen alone: refused, and the message says how a worker sends a check.
        r = await c.post(url, json={"case_id": "happy_path:0", "status": "passed", "evidence": [SHOT]})
        assert r.status_code == 422 and r.json()["detail"]["error"] == "backend_check"
        assert "mark-gap.sh --backend-check" in r.json()["detail"]["message"]
        # A placeholder excerpt: refused, naming the field.
        r = await c.post(url, json={"case_id": "happy_path:0", "status": "passed", "evidence": [SHOT],
                                    "backend_check": _now_check(observed="looks good")})
        assert r.status_code == 422 and r.json()["detail"]["error"] == "backend_check_evidence"
        assert "backend_check.observed" in r.json()["detail"]["message"]
        # A missing time: refused, naming the field.
        r = await c.post(url, json={"case_id": "happy_path:0", "status": "passed", "evidence": [SHOT],
                                    "backend_check": {k: v for k, v in WGOOD.items() if k != "observed_at"}})
        assert r.status_code == 422 and "backend_check.observed_at is missing" in r.json()["detail"]["message"]
        # A forged runner item: refused.
        r = await c.post(url, json={"case_id": "happy_path:0", "status": "passed",
                                    "evidence": [SHOT, _item("confirmed")]})
        assert r.status_code == 422 and r.json()["detail"]["error"] == "backend_check_evidence"
        # With a not_run: refused.
        r = await c.post(url, json={"case_id": "happy_path:0", "status": "not_run", "backend_check": _now_check(),
                                    "not_run": {"code": "backend_unchecked", "detail": "x"}})
        assert r.status_code == 422 and r.json()["detail"]["error"] == "backend_check_evidence"
        rows = await uat_run_repository.results_for_run(db, run.id)
        assert not any(r.leg == "gap" for r in rows), "nothing refused was recorded"

        # Valid: recorded, the check kept as evidence beside the screenshot.
        r = await c.post(url, json={"case_id": "happy_path:0", "status": "passed", "evidence": [SHOT],
                                    "backend_check": _now_check(), "worker": "W → QA · SK-1"})
        assert r.status_code == 200 and r.json()["recorded"] is True, r.text
    row = [r for r in await uat_run_repository.results_for_run(db, run.id) if r.leg == "gap"][-1]
    assert row.status == "passed" and row.case_id == "happy_path:0"
    items = bc.backend_items(row.evidence)
    assert len(items) == 1 and items[0]["recorded_by"] == "worker" and items[0]["outcome"] == "confirmed"
    assert items[0]["query"] == WGOOD["query"]


@pytest.mark.asyncio
async def test_the_check_alone_is_enough_evidence(db, monkeypatch):
    from src.app.services import uat_gap
    run = await _saves_gap_run(db, monkeypatch)
    got = await uat_gap.record_gap_result(db, run, payload={
        "case_id": "happy_path:0", "status": "passed", "evidence": [], "backend_check": _now_check()})
    assert got["recorded"]


@pytest.mark.asyncio
async def test_a_case_with_no_backend_effect_is_unchanged_and_refuses_a_check(db, monkeypatch):
    from src.app.services import uat_gap
    run = await _saves_gap_run(db, monkeypatch)
    with pytest.raises(RunRefused) as e:
        await uat_gap.record_gap_result(db, run, payload={
            "case_id": "happy_path:1", "status": "passed", "evidence": [SHOT], "backend_check": _now_check()})
    assert e.value.code == "backend_check_not_needed" and e.value.status == 422
    got = await uat_gap.record_gap_result(db, run, payload={
        "case_id": "happy_path:1", "status": "passed", "evidence": [SHOT]})
    assert got["recorded"]


@pytest.mark.asyncio
async def test_a_backend_case_still_takes_not_run_backend_unchecked(db, monkeypatch):
    from src.app.services import uat_gap
    run = await _saves_gap_run(db, monkeypatch)
    got = await uat_gap.record_gap_result(db, run, payload={
        "case_id": "happy_path:0", "status": "not_run", "evidence": [],
        "not_run": {"code": "backend_unchecked", "detail": "no Grafana access from this machine"}})
    assert got["recorded"]
