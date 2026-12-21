"""load-check guardrails (n37 phase 1).

The wrapper must never put load on production, never exceed the caps Ram
approved (5 RPS, 10 VUs, 10 min, ramp 1 -> 2 -> 5), never start outside the
off-hours window or while a smoke run is live, always stop on the kill switch,
need Ram's go token for the exact run, print (never send) the heads-up for
integ/Forms/DigiSign, and never print or store the bearer token.

No test sends a request to a real host. The k6 test at the bottom runs the
real script against the loopback mock server and is skipped without k6.
"""

from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from src.app import load_check as lc
from src.cli.main import app

REPO = Path(__file__).resolve().parents[1]
STAGING = "https://calc-staging.example.com"
INTEG = "https://calc-integ.example.com"


def config(**over) -> dict:
    target = {
        "product": "calculator", "own_service": True, "calculator_id": "seller-net-sheet",
        "weights": {"get_calculator": 2, "preview": 1, "create": 0},
        "caps": {"rps": 5, "vus": 10, "duration_s": 600},
        "smoke": {"repo": "org/app", "workflows": ["web-smoke.yml"]},
        "envs": {
            "staging": {"base_url": STAGING, "token_keychain": "tpb-load:test-staging",
                        "token_issuer": "https://example.oktapreview.com",
                        "grafana": {"cluster": "staging-west", "namespace": "staging-app", "container": "app"}},
            "integ": {"base_url": INTEG, "token_keychain": "tpb-load:test-integ"},
        },
    }
    target.update(over)
    return {"targets": {"calculator": target}}


def plan(cfg=None, env="staging", **kw):
    args = dict(rps=5, vus=10, step_s=60, peak_s=120, include_create=False, allow_integ=False)
    args.update(kw)
    return lc.build_plan(cfg or config(), "calculator", env, **args)


def jwt(claims: dict) -> str:
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return f"{enc({'alg': 'none'})}.{enc(claims)}.c2lnbmF0dXJlc2lnbmF0dXJl"


# --- hosts ---------------------------------------------------------------------


@pytest.mark.parametrize("url", [
    "https://agent-calculator.skyslope.com",          # bare product domain (prod)
    "https://agent-calculator-prod.example.com",
    "https://fnf-prod-west.example.com",
    "https://staging-prod.example.com",               # prod wins over staging
    "https://api.production-staging.example.com",
])
def test_prod_hosts_are_refused_hard(url):
    allow = {lc.host_of(url)}  # even when someone puts it on the allow list
    with pytest.raises(lc.Refused):
        lc.check_host(url, "staging", allow_list=allow, allow_integ=True)


def test_prod_host_in_the_targets_file_is_refused_by_the_cli(tmp_path):
    cfg = config()
    cfg["targets"]["calculator"]["envs"]["staging"]["base_url"] = "https://agent-calculator-prod.example.com"
    f = tmp_path / "t.yaml"
    f.write_text(yaml.safe_dump(cfg))
    r = CliRunner().invoke(app, ["load-check", "--targets-file", str(f), "--dry-run"])
    assert r.exit_code == 2 and "production" in r.output


def test_staging_host_on_the_allow_list_passes():
    assert lc.check_host(STAGING, "staging", allow_list={"calc-staging.example.com"}, allow_integ=False) \
        == "calc-staging.example.com"
    assert lc.check_host("https://staging-calc.example.com", "staging",
                         allow_list={"staging-calc.example.com"}, allow_integ=False)


@pytest.mark.parametrize("url,env,why", [
    ("https://calc-staging.example.com", "staging", "allow list"),       # not listed
    ("http://calc-staging.example.com", "staging", "https"),
    ("https://calc.example.com", "staging", "not a staging host"),
    ("https://calc-integ.example.com", "staging", "not a staging host"),  # env/host mismatch
    ("https://10.0.0.5", "staging", "named"),
    ("https://localhost", "staging", "named"),
    ("https://calc-staging.example.com", "uat", "unknown env"),
    ("http://calc-staging.example.com", "local", "localhost only"),
])
def test_host_refusals(url, env, why):
    allow = set() if why == "allow list" else {lc.host_of(url)}
    with pytest.raises(lc.Refused, match=why):
        lc.check_host(url, env, allow_list=allow, allow_integ=True)


def test_integ_needs_the_explicit_flag():
    allow = {"calc-integ.example.com"}
    with pytest.raises(lc.Refused, match="--allow-integ"):
        lc.check_host(INTEG, "integ", allow_list=allow, allow_integ=False)
    assert lc.check_host(INTEG, "integ", allow_list=allow, allow_integ=True)


def test_load_allowed_hosts_narrows_the_list(monkeypatch):
    monkeypatch.setenv("LOAD_ALLOWED_HOSTS", "calc-integ.example.com")
    assert lc.allowed_hosts(config()) == {"calc-integ.example.com"}
    with pytest.raises(lc.Refused, match="allow list"):
        plan()


def test_local_runs_only_against_loopback():
    p = plan(env="local", base_url="http://127.0.0.1:9", step_s=1, peak_s=1)
    assert p.base_url == "http://127.0.0.1:9"
    with pytest.raises(lc.Refused, match="localhost only"):
        plan(env="local", base_url="http://calc-staging.example.com", step_s=1, peak_s=1)
    with pytest.raises(lc.Refused, match="env local only"):
        plan(base_url="http://127.0.0.1:9")


# --- caps and ramp -----------------------------------------------------------------


def test_default_plan_is_the_approved_ramp():
    p = plan()
    assert p.steps == [1, 2, 5]
    assert [s["target"] for s in p.stages] == [1, 2, 2, 5, 5]
    assert p.duration_s == 260 and p.duration_s <= lc.CEILING_DURATION_S
    k = p.k6_plan()
    assert k["max_vus"] == 10 and k["pre_allocated_vus"] <= k["max_vus"]
    assert all(s["target"] <= lc.CEILING_RPS for s in k["stages"])
    assert p.weights["create"] == 0


@pytest.mark.parametrize("kw,why", [
    ({"rps": 6}, "--rps 6"), ({"rps": 0}, "--rps 0"), ({"vus": 11}, "--vus 11"), ({"vus": 0}, "--vus 0"),
    ({"step_s": 30}, "at least 60s"), ({"peak_s": 59}, "at least 60s"),
    ({"step_s": 200, "peak_s": 300}, "over the 600s cap"),
])
def test_values_outside_the_caps_are_refused(kw, why):
    with pytest.raises(lc.Refused, match=re.escape(why)):
        plan(**kw)


def test_targets_file_cannot_raise_a_ceiling():
    with pytest.raises(lc.Refused, match="outside 1..5"):
        plan(config(caps={"rps": 50, "vus": 100, "duration_s": 3600}), rps=6)
    with pytest.raises(lc.Refused, match="outside 1..10"):
        plan(config(caps={"rps": 50, "vus": 100, "duration_s": 3600}), vus=20)


def test_lower_target_caps_win():
    with pytest.raises(lc.Refused, match="outside 1..2"):
        plan(config(caps={"rps": 2}), rps=3)


def test_ramp_for_lower_peaks():
    assert lc.ramp_steps(1) == [1]
    assert lc.ramp_steps(2) == [1, 2]
    assert lc.ramp_steps(3) == [1, 2, 3]


def test_create_only_with_the_flag():
    assert plan(include_create=True).weights["create"] == 1
    assert plan(config(weights={"get_calculator": 1, "create": 3})).weights["create"] == 0


@pytest.mark.parametrize("field,value", [
    ("get_query", {"street": "1 Main"}), ("get_query", {"price": 500000}), ("get_query", {"county": "X"}),
    ("preview_body", {"calculatorId": "seller-net-sheet", "input": {"salePrice": 1, "city": "Sac"}}),
    ("create_body", {"status": "draft", "calculation": {"input": {"address": "1 Main"}}}),
])
def test_integration_trigger_fields_are_refused(field, value):
    with pytest.raises(lc.Refused, match="outside integration"):
        plan(config(**{field: value}))


def test_k6_script_ceilings_match_the_wrapper():
    js = (REPO / "loadtests/calculator/calculator.js").read_text()
    assert f"const CEILING_RPS = {lc.CEILING_RPS};" in js
    assert f"const CEILING_VUS = {lc.CEILING_VUS};" in js
    assert f"const CEILING_DURATION_S = {lc.CEILING_DURATION_S};" in js
    for key in lc.INTEGRATION_TRIGGER_KEYS:
        assert f'"{key}"' in js


# --- window and quiet checks -----------------------------------------------------------


def pt(y, mo, d, h, mi):
    from zoneinfo import ZoneInfo
    return datetime(y, mo, d, h, mi, tzinfo=ZoneInfo("America/Los_Angeles"))


def test_window_allows_a_weekday_evening():
    lc.check_window({}, 260, pt(2026, 12, 17, 18, 0))  # Thursday


@pytest.mark.parametrize("when,why", [
    (pt(2026, 12, 17, 7, 42), "outside"),       # morning
    (pt(2026, 12, 17, 3, 0), "outside"),        # the web smoke cron
    (pt(2026, 12, 19, 18, 0), "outside"),       # Saturday
    (pt(2026, 12, 17, 19, 57), "end after"),    # would run past 20:00
    (pt(2026, 12, 17, 20, 0), "outside"),
])
def test_window_refusals(when, why):
    with pytest.raises(lc.Refused, match=why):
        lc.check_window({}, 260, when)


class FakeRun:
    def __init__(self, gh_out="[]", gh_rc=0, pgrep_rc=1, pgrep_out=""):
        self.gh_out, self.gh_rc, self.pgrep_rc, self.pgrep_out = gh_out, gh_rc, pgrep_rc, pgrep_out
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        if cmd[0] == "gh":
            return subprocess.CompletedProcess(cmd, self.gh_rc, self.gh_out, "")
        return subprocess.CompletedProcess(cmd, self.pgrep_rc, self.pgrep_out, "")


def test_quiet_when_nothing_runs():
    run = FakeRun()
    lines = lc.check_quiet({}, config()["targets"]["calculator"], run)
    assert lines == ["org/app web-smoke.yml: idle", "uat-dispatch --once: not running"]
    assert ["--status", "in_progress"] == run.calls[0][7:9]


@pytest.mark.parametrize("run,why", [
    (FakeRun(gh_out='[{"databaseId": 1}]'), "is running"),
    (FakeRun(gh_rc=1), "could not check"),          # unknown is not idle
    (FakeRun(gh_out="not json"), "could not read"),
    (FakeRun(pgrep_rc=0, pgrep_out="123\n"), "uat-dispatch"),
    (FakeRun(pgrep_rc=2), "could not check"),
])
def test_quiet_refusals(run, why):
    with pytest.raises(lc.Refused, match=why):
        lc.check_quiet({}, config()["targets"]["calculator"], run)


# --- approval, heads-up -------------------------------------------------------------------


def test_go_token_names_the_exact_run():
    assert plan().go_token("20261217") == "go-calculator-staging-5rps-10vu-260s-20261217"
    assert plan(rps=3).go_token("20261217") != plan().go_token("20261217")


def test_heads_up_rule():
    own = config()["targets"]["calculator"]
    assert not lc.needs_heads_up(own, "staging")
    assert lc.needs_heads_up(own, "integ")
    assert lc.needs_heads_up({**own, "product": "forms"}, "staging")
    assert lc.needs_heads_up({**own, "product": "DigiSign"}, "staging")
    assert lc.needs_heads_up({**own, "own_service": False}, "staging")
    text = lc.heads_up_text(plan(), own, "18:00 PT")
    assert text.startswith("[agent] heads-up")
    assert "1 -> 2 -> 5" in text and "calc-staging.example.com" in text


# --- CLI end to end (guardrails stubbed, no requests) -----------------------------------------


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    f = tmp_path / "targets.yaml"
    f.write_text(yaml.safe_dump(config()))
    monkeypatch.setenv("LOAD_TARGETS_FILE", str(f))
    monkeypatch.setenv("LOAD_STOP_FILE", str(tmp_path / "STOP"))
    monkeypatch.setenv("LOAD_PID_FILE", str(tmp_path / "pid"))
    monkeypatch.setenv("LOAD_EVIDENCE_DIR", str(tmp_path / "ev"))
    monkeypatch.setenv("QA_RUNNER_ENV_FILE", str(tmp_path / "none.env"))
    monkeypatch.setattr(lc, "check_window", lambda *a, **k: None)
    monkeypatch.setattr(lc, "check_quiet", lambda *a, **k: ["quiet (stubbed)"])
    # The guardrails under test come after the k6 lookup; CI has no k6 installed.
    import src.cli.commands.load_check_cmd as cmd
    monkeypatch.setattr(cmd, "_k6", lambda: "/usr/local/bin/k6-stub")
    popen = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: popen.append(a) or pytest.fail("k6 must not start"))
    return {"dir": tmp_path, "popen": popen}


def test_real_run_without_the_go_token_is_refused(cli_env):
    r = CliRunner().invoke(app, ["load-check"])
    assert r.exit_code == 2
    assert "--go must be Ram's approval token" in r.output
    assert re.search(r"go-calculator-staging-5rps-10vu-260s-\d{8}", r.output)
    r = CliRunner().invoke(app, ["load-check", "--go", "yes"])
    assert r.exit_code == 2 and not cli_env["popen"]


def test_kill_switch_blocks_a_start(cli_env):
    (cli_env["dir"] / "STOP").write_text("")
    r = CliRunner().invoke(app, ["load-check", "--go", "anything"])
    assert r.exit_code == 2 and "kill switch is on" in r.output


def test_integ_prints_the_heads_up_and_waits(cli_env, monkeypatch):
    token = plan(env="integ", allow_integ=True).go_token(lc.pt_today({}))
    r = CliRunner().invoke(app, ["load-check", "--env", "integ", "--allow-integ", "--go", token])
    assert r.exit_code == 2
    assert "[agent] heads-up" in r.output and "--heads-up-sent" in r.output


def test_integ_without_the_flag_is_refused(cli_env):
    r = CliRunner().invoke(app, ["load-check", "--env", "integ", "--dry-run"])
    assert r.exit_code == 2 and "--allow-integ" in r.output


def test_restart_watch_is_required_unless_waived(cli_env, monkeypatch):
    secret = jwt({"iss": "https://example.oktapreview.com/oauth2/x", "exp": time.time() + 3600})
    monkeypatch.setattr(lc, "read_token", lambda env_cfg: secret)
    token = plan().go_token(lc.pt_today({}))
    r = CliRunner().invoke(app, ["load-check", "--go", token])
    assert r.exit_code == 2 and "pod-restart abort needs Grafana" in r.output
    assert secret not in r.output


def test_dry_run_sends_nothing_and_never_prints_the_token(cli_env, monkeypatch):
    secret = jwt({"iss": "https://example.oktapreview.com/oauth2/x", "exp": time.time() + 3600})
    monkeypatch.setattr(lc, "read_token", lambda env_cfg: secret)
    monkeypatch.setattr("src.cli.commands.load_check_cmd._k6", lambda: None)
    r = CliRunner().invoke(app, ["load-check", "--dry-run"])
    assert r.exit_code == 0, r.output
    assert "DRY RUN" in r.output and "approval token" in r.output
    assert "token: issuer example.oktapreview.com" in r.output
    assert secret not in r.output and secret.split(".")[1] not in r.output
    assert not cli_env["popen"]


# --- bearer token -------------------------------------------------------------------------------


ENV_CFG = {"token_issuer": "https://example.oktapreview.com"}


def test_token_checks():
    now = 1_000_000.0
    ok = jwt({"iss": "https://example.oktapreview.com/oauth2/default", "exp": now + 3600})
    line = lc.check_token(ok, ENV_CFG, 260, now)
    assert line == "token: issuer example.oktapreview.com, expires in 60 min" and ok not in line
    with pytest.raises(lc.Refused, match="not a JWT"):
        lc.check_token("opaque-token", ENV_CFG, 260, now)
    with pytest.raises(lc.Refused, match="issuer is example.okta.com"):  # a prod Okta token
        lc.check_token(jwt({"iss": "https://example.okta.com", "exp": now + 3600}), ENV_CFG, 260, now)
    with pytest.raises(lc.Refused, match="expires in 4 min"):
        lc.check_token(jwt({"iss": "https://example.oktapreview.com", "exp": now + 290}), ENV_CFG, 260, now)
    with pytest.raises(lc.Refused, match="no expiry"):
        lc.check_token(jwt({"iss": "https://example.oktapreview.com"}), ENV_CFG, 260, now)


def test_read_token_from_keychain_and_file(tmp_path, monkeypatch):
    monkeypatch.delenv("LOAD_BEARER_TOKEN_FILE", raising=False)
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 44, "", "not found")

    with pytest.raises(lc.Refused, match="no bearer token in the Keychain under tpb-load:x"):
        lc.read_token({"token_keychain": "tpb-load:x"}, run)
    assert calls == [["security", "find-generic-password", "-s", "tpb-load:x", "-w"]]
    f = tmp_path / "tok"
    f.write_text("abc.def.ghi\n")
    assert lc.read_token({"token_file": str(f)}) == "abc.def.ghi"
    with pytest.raises(lc.Refused, match="names no token"):
        lc.read_token({})


def test_k6_gets_a_minimal_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")
    env = lc.k6_env(tmp_path / "plan.json", tmp_path, "tok")
    assert set(env) == {"PATH", "HOME", "LOAD_PLAN", "LOAD_SUMMARY_DIR", "LOAD_BEARER_TOKEN", "K6_NO_USAGE_REPORT"}
    cmd = lc.k6_command("k6", Path("s.js"))
    assert "--http-debug" not in " ".join(cmd) and "tok" not in cmd


def test_pid_alive_never_addresses_every_process():
    assert lc.pid_alive(-1) is False and lc.pid_alive(0) is False and lc.pid_alive(None) is False


# --- restart watch ---------------------------------------------------------------------------------


class StubResp:
    def __init__(self, status, value=None):
        self.status_code = status
        self._value = value

    def json(self):
        return {"data": {"result": [] if self._value is None else [{"value": [0, str(self._value)]}]}}


class StubClient:
    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []

    def get(self, url, params=None, headers=None):
        self.calls.append((url, params, headers))
        return self.answers.pop(0)


def test_restart_watch_detects_a_restart_and_lost_reads():
    g = {"url": "https://grafana.example.com", "prom_uid": "prom"}
    labels = {"cluster": "staging-west", "namespace": "staging-app", "container": "app"}
    client = StubClient([StubResp(200, 0), StubResp(200, 0), StubResp(500), StubResp(200, 1)])
    w = lc.RestartWatch(g, labels, "viewer-token", client=client)
    assert w.start() and w.baseline == 0
    assert w.check() == "ok"
    assert w.check() == "unread" and w.unread_streak == 1
    assert w.check() == "restart"
    url, params, _ = client.calls[0]
    assert url == "https://grafana.example.com/api/datasources/proxy/uid/prom/api/v1/query"
    assert params["query"] == ('sum(kube_pod_container_status_restarts_total{cluster="staging-west",'
                               'namespace="staging-app",container="app"})')


def test_explore_url_covers_the_run_window():
    g = {"url": "https://grafana.example.com", "prom_uid": "prom"}
    s = datetime(2026, 12, 18, 1, 30, tzinfo=timezone.utc)
    e = datetime(2026, 12, 18, 1, 35, tzinfo=timezone.utc)
    url = lc.explore_url(g, {"namespace": "staging-app", "container": "app"}, s, e)
    assert url.startswith("https://grafana.example.com/explore?")
    assert "kube_pod_container_status_restarts_total" in url.replace("%7B", "{")
    assert lc.explore_url({"url": ""}, {}, s, e) == ""


# --- summary and report -----------------------------------------------------------------------------


def k6_fixture(failed_rate=0.0, crossed=False):
    return {"metrics": {
        "http_reqs": {"values": {"count": 300, "rate": 2.5}},
        "http_req_failed": {"values": {"rate": failed_rate},
                            "thresholds": {"rate<0.02": {"ok": not crossed}}},
        "http_req_duration": {"values": {"med": 120.0, "p(95)": 480.0, "p(99)": 900.0, "max": 1200.0}},
        "http_req_duration{endpoint:get_calculator}": {"values": {"med": 150.0, "p(95)": 500.0, "p(99)": 950.0}},
        "http_reqs{endpoint:get_calculator}": {"values": {"count": 200}},
        "integration_used": {"values": {"rate": 0}},
        "note": {"values": {"leak": "Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123"}},
    }}


def summary_for(k6, **kw):
    s = datetime(2026, 12, 18, 1, 30, tzinfo=timezone.utc)
    args = dict(started=s, ended=s, exit_code=0, abort_reasons=[], approval="go-x", checks=["c"],
                restart={"summary": "0 before, 0 after"}, explore="https://grafana.example.com/explore?x")
    args.update(kw)
    return lc.summarize(plan(), k6, **args)


def test_summary_and_report():
    s = summary_for(k6_fixture())
    assert s["outcome"] == "passed" and s["results"]["requests"] == 300
    assert s["results"]["endpoints"]["get_calculator"]["requests"] == 200
    assert "abcdefghijklmnopqrstuvwxyz0123" not in json.dumps(s)
    md = lc.report_md(s)
    assert "p95 480 ms" in md and "[Grafana NPE Explore for the run window](https://grafana.example.com/explore?x)" in md
    assert "| get_calculator | 200 | 150 ms | 500 ms | 950 ms |" in md


def test_outcomes():
    assert summary_for(k6_fixture(0.5, crossed=True), exit_code=99)["outcome"] == "aborted by threshold"
    assert summary_for(k6_fixture(), abort_reasons=["kill switch"])["outcome"] == "stopped"
    assert summary_for(None, exit_code=107)["outcome"] == "no summary"


def test_baseline_diff():
    base = summary_for(k6_fixture())
    now = summary_for(k6_fixture())
    now["results"]["p95_ms"] = 960.0
    assert "- p95: 960 ms vs baseline 480 ms (+100%)" in lc.baseline_diff(now, base)
    assert lc.baseline_diff(now, None) == []


# --- the real k6 script against the loopback mock --------------------------------------------------------


@pytest.mark.skipif(not (shutil.which("k6") or Path("/opt/homebrew/bin/k6").exists()), reason="k6 not installed")
def test_k6_script_against_the_local_mock(tmp_path, monkeypatch):
    log = tmp_path / "requests.jsonl"
    mock = subprocess.Popen([sys.executable, str(REPO / "loadtests/mock_calculator_server.py"), "--log", str(log)],
                            stdout=subprocess.PIPE, text=True)
    try:
        port = int(mock.stdout.readline().split()[1])
        monkeypatch.setenv("LOAD_EVIDENCE_DIR", str(tmp_path / "ev"))
        monkeypatch.setenv("LOAD_STOP_FILE", str(tmp_path / "STOP"))
        monkeypatch.setenv("LOAD_PID_FILE", str(tmp_path / "pid"))
        targets = tmp_path / "t.yaml"
        targets.write_text(yaml.safe_dump(config()))
        r = CliRunner().invoke(app, ["load-check", "--targets-file", str(targets), "--env", "local",
                                     "--base-url", f"http://127.0.0.1:{port}", "--rps", "2",
                                     "--step-seconds", "1", "--peak-seconds", "2", "--include-create"])
    finally:
        mock.terminate()
        mock.wait(5)
    assert r.exit_code == 0, r.output
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert rows and all(row["bearer"] for row in rows)
    assert not any(row["query_keys"] for row in rows)  # no address/price query, ever
    assert {row["path"] for row in rows} <= {"/v1/calculators/seller-net-sheet", "/v1/calculations/preview",
                                            "/v1/calculations"}
    run_dir = next((tmp_path / "ev").glob("*-calculator-local"))
    summary = json.loads((run_dir / "summary.json").read_text())
    assert summary["outcome"] == "passed" and summary["results"]["requests"] == len(rows)
    assert (run_dir / "report.md").exists()
    assert "local-mock-token" not in "".join(p.read_text() for p in run_dir.iterdir())
