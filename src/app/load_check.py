"""Guardrails, plan and report for ``testplan load-check`` (n37 phase 1).

Every guardrail is code, not convention:

* **Hosts.** A run goes only to a host listed in the targets file *and*
  shaped like a staging or integ host (``*-staging*``, ``staging-*``,
  ``*-integ*``, ``integ-*``), and never to a host with ``prod`` anywhere in
  it. Integ also needs ``--allow-integ``. ``local`` runs go to loopback only
  (the mock server used to test this wrapper).
* **Caps.** The ceilings below are the most any run may use; a target's own
  caps can only be lower. Raising a ceiling is a reviewed commit to this file
  and to ``loadtests/calculator/calculator.js``, which checks them again.
* **Ramp.** Steps 1 -> 2 -> 5 RPS (the approved ladder), each held at least
  60s, the whole run at most 10 minutes.
* **Abort thresholds** (in the k6 script): error rate, p95, a 5xx streak, any
  call that reached an outside integration; and here, a pod restart read
  from Grafana every 15s.
* **Window.** Weekdays 17:30-20:00 PT by default, and the run must end inside
  it. Refused while a smoke workflow or a ``uat-dispatch --once`` run is live,
  or when that cannot be checked.
* **Kill switch.** A stop file blocks a start and stops a running check;
  ``--stop`` sends SIGINT to the running k6 (it stops and writes its summary).
* **Approval.** A real run needs ``--go`` with the token the dry run prints.
  The token names target, env, peak RPS, VUs, duration and the PT date, so an
  approval covers that one run only.
* **Heads-up.** Integ, and any Forms or DigiSign target, prints an
  ``[agent]`` heads-up for Ram to send. Nothing here sends it; the run waits
  for ``--heads-up-sent``.
* **Secrets.** The bearer token comes from the Keychain (or a file), reaches
  k6 only through its environment, and is never printed or written. Evidence
  goes through the UAT redactor before it is saved.

Team values (hosts, Grafana labels, repos, evidence folder) live in a local
targets file, not here: ``~/.config/jira-testplan-bot/load_targets.yaml`` or
``LOAD_TARGETS_FILE``. ``loadtests/load_targets.example.yaml`` shows the shape.
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

import yaml

try:
    from ..uat_mcp.redact import redact
except ImportError:  # loaded as top-level `app` (PYTHONPATH=src, e.g. pass_ticket.py)
    from uat_mcp.redact import redact  # type: ignore[no-redef]

# --- ceilings (a raise is a reviewed commit, see the module docstring) -------
CEILING_RPS = 5
CEILING_VUS = 10
CEILING_DURATION_S = 600
RAMP_LADDER = (1, 2, 5)
MIN_STEP_S = 60
TRANSITION_S = 10  # linear ramp between two steps

ENVS = ("staging", "integ", "local")
HEADS_UP_PRODUCTS = {"forms", "digisign"}
# Query keys that make getCalculator call the property (Spoke) or fees API.
INTEGRATION_TRIGGER_KEYS = {
    "street", "city", "state", "zip", "county", "unitNumber",
    "price", "downPayment", "downPaymentPercent", "transferTaxPayor",
}
# Never in a request body either: address fields, and the fees trigger names.
# The preview/create input may carry engine inputs such as salePrice: those
# handlers compute or store and call no integration (previewCalculation.ts).
FORBIDDEN_BODY_KEYS = {"street", "city", "state", "zip", "county", "unitNumber", "address", "price"}

THRESHOLDS = {"error_rate": 0.02, "p95_ms": 5000, "max_5xx_streak": 10, "delay_abort_eval": "10s"}
REQUEST_TIMEOUT = "30s"  # under the 40s gateway timeout
RESTART_POLL_S = 15
STOP_POLL_S = 5
RESTART_READ_FAILURES_TO_ABORT = 4  # one minute without a restart reading

DEFAULT_TARGETS_FILE = "~/.config/jira-testplan-bot/load_targets.yaml"
DEFAULT_STOP_FILE = "~/.agents/LOAD_STOP"
DEFAULT_PID_FILE = "~/.config/jira-testplan-bot/load-check.pid"
DEFAULT_WINDOW = {"tz": "America/Los_Angeles", "days": ["mon", "tue", "wed", "thu", "fri"],
                  "start": "17:30", "end": "20:00"}
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


class Refused(Exception):
    """A guardrail said no. The message says which one and why."""


# --- targets file ------------------------------------------------------------


def targets_path(explicit: Optional[str] = None) -> Path:
    return Path(os.path.expanduser(explicit or os.environ.get("LOAD_TARGETS_FILE") or DEFAULT_TARGETS_FILE))


def load_targets(path: Path) -> dict:
    if not path.exists():
        raise Refused(f"no targets file at {path} (copy loadtests/load_targets.example.yaml and fill it in)")
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data.get("targets"), dict) or not data["targets"]:
        raise Refused(f"{path} lists no targets")
    return data


def allowed_hosts(config: dict) -> set[str]:
    """The explicit allow list: every base_url host in the targets file,
    narrowed to LOAD_ALLOWED_HOSTS when that is set."""
    hosts = {host_of(env.get("base_url", ""))
             for t in config["targets"].values() for env in (t.get("envs") or {}).values()}
    hosts.discard("")
    pinned = {h.strip().lower() for h in os.environ.get("LOAD_ALLOWED_HOSTS", "").split(",") if h.strip()}
    return hosts & pinned if pinned else hosts


# --- hosts -------------------------------------------------------------------


def host_of(url: str) -> str:
    return (urllib.parse.urlparse(url).hostname or "").lower()


def is_loopback(host: str) -> bool:
    return host in ("127.0.0.1", "localhost", "::1")


def check_host(url: str, env: str, *, allow_list: set[str], allow_integ: bool) -> str:
    """Return the host, or raise Refused. Fails closed."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").lower()
    if not host:
        raise Refused(f"no host in base URL {url!r}")
    if env not in ENVS:
        raise Refused(f"unknown env {env!r}; one of {', '.join(ENVS)}")
    if env == "local":
        if not is_loopback(host):
            raise Refused(f"env local runs against localhost only, not {host}")
        return host
    if "prod" in host:
        raise Refused(f"{host} looks like production; load checks never touch prod")
    if is_loopback(host) or re.fullmatch(r"[\d.]+|\[?[0-9a-f:]+\]?", host):
        raise Refused(f"{host}: a {env} run needs a named {env} host")
    if parsed.scheme != "https":
        raise Refused(f"{url}: a {env} run must use https")
    first_label = host.split(".")[0].split("-")
    if env not in first_label:
        raise Refused(f"{host} is not a {env} host (want *-{env}* or {env}-*)")
    if host not in allow_list:
        raise Refused(f"{host} is not on the allow list (the targets file's hosts, or LOAD_ALLOWED_HOSTS)")
    if env == "integ" and not allow_integ:
        raise Refused("integ shares its database with dev: pass --allow-integ to run there")
    return host


# --- plan --------------------------------------------------------------------


@dataclass
class Plan:
    target: str
    env: str
    base_url: str
    script: str
    peak_rps: int
    max_vus: int
    steps: list[int]
    stages: list[dict]
    duration_s: int
    weights: dict[str, int]
    calculator_id: str
    preview_body: dict
    create_body: dict
    get_query: dict = field(default_factory=dict)

    def k6_plan(self) -> dict:
        return {
            "target": self.target, "env": self.env, "base_url": self.base_url.rstrip("/"),
            "calculator_id": self.calculator_id, "weights": self.weights,
            "get_query": self.get_query, "preview_body": self.preview_body, "create_body": self.create_body,
            "start_rate": self.steps[0], "stages": self.stages,
            "pre_allocated_vus": min(self.max_vus, max(2, self.peak_rps)), "max_vus": self.max_vus,
            "thresholds": THRESHOLDS, "request_timeout": REQUEST_TIMEOUT,
        }

    def go_token(self, today: str) -> str:
        return f"go-{self.target}-{self.env}-{self.peak_rps}rps-{self.max_vus}vu-{self.duration_s}s-{today}"


def ramp_steps(peak: int) -> list[int]:
    steps = [s for s in RAMP_LADDER if s < peak] + [peak]
    return steps


def build_stages(steps: list[int], step_s: int, peak_s: int) -> list[dict]:
    stages = []
    transition = min(TRANSITION_S, step_s)
    for i, rate in enumerate(steps):
        if i:
            stages.append({"target": rate, "duration": f"{transition}s"})
        hold = peak_s if i == len(steps) - 1 else step_s
        stages.append({"target": rate, "duration": f"{hold}s"})
    return stages


def _check_keys(where: str, data: Any, forbidden: set[str]) -> None:
    if isinstance(data, dict):
        for k, v in data.items():
            if k in forbidden:
                raise Refused(f"{where} carries {k!r}, which would call an outside integration")
            _check_keys(where, v, forbidden)
    elif isinstance(data, list):
        for v in data:
            _check_keys(where, v, forbidden)


def build_plan(config: dict, target_name: str, env: str, *, rps: int, vus: int, step_s: int, peak_s: int,
               include_create: bool, allow_integ: bool, base_url: Optional[str] = None) -> Plan:
    targets = config["targets"]
    if target_name not in targets:
        raise Refused(f"unknown target {target_name!r}; known: {', '.join(sorted(targets))}")
    t = targets[target_name]
    caps = t.get("caps") or {}
    cap_rps = min(int(caps.get("rps", CEILING_RPS)), CEILING_RPS)
    cap_vus = min(int(caps.get("vus", CEILING_VUS)), CEILING_VUS)
    cap_dur = min(int(caps.get("duration_s", CEILING_DURATION_S)), CEILING_DURATION_S)

    if env == "local":
        if not base_url:
            raise Refused("env local needs --base-url http://127.0.0.1:<port> (a mock server)")
        url = base_url
    else:
        if base_url:
            raise Refused("--base-url is for env local only; staging and integ hosts come from the targets file")
        env_cfg = (t.get("envs") or {}).get(env)
        if not env_cfg:
            raise Refused(f"target {target_name} has no {env} env in the targets file")
        url = env_cfg["base_url"]
    check_host(url, env, allow_list=allowed_hosts(config), allow_integ=allow_integ)

    if not 1 <= rps <= cap_rps:
        raise Refused(f"--rps {rps} is outside 1..{cap_rps} (ceiling {CEILING_RPS})")
    if not 1 <= vus <= cap_vus:
        raise Refused(f"--vus {vus} is outside 1..{cap_vus} (ceiling {CEILING_VUS})")
    min_step = 1 if env == "local" else MIN_STEP_S
    if step_s < min_step or peak_s < min_step:
        raise Refused(f"each ramp step must hold at least {min_step}s")
    steps = ramp_steps(rps)
    stages = build_stages(steps, step_s, peak_s)
    duration = sum(int(s["duration"][:-1]) for s in stages)
    if duration > cap_dur:
        raise Refused(f"the run would last {duration}s, over the {cap_dur}s cap; shorten --step-seconds/--peak-seconds")

    weights = {k: int(v) for k, v in (t.get("weights") or {"get_calculator": 2, "preview": 1}).items()}
    weights["create"] = int(weights.get("create") or 0) if include_create else 0
    if include_create and not weights["create"]:
        weights["create"] = 1
    if not any(weights.values()):
        raise Refused("every endpoint weight is 0")
    calc_id = t.get("calculator_id", "seller-net-sheet")
    preview_body = t.get("preview_body") or {"calculatorId": calc_id, "input": {"salePrice": 500000}}
    create_body = t.get("create_body") or {"status": "draft", "name": "load-check n37",
                                           "calculation": {"calculatorId": calc_id, "input": {"salePrice": 500000}}}
    get_query = t.get("get_query") or {}
    _check_keys("the GET query", get_query, INTEGRATION_TRIGGER_KEYS)
    _check_keys("the preview body", preview_body, FORBIDDEN_BODY_KEYS)
    _check_keys("the create body", create_body, FORBIDDEN_BODY_KEYS)

    return Plan(target=target_name, env=env, base_url=url, script=t.get("script", "loadtests/calculator/calculator.js"),
                peak_rps=rps, max_vus=vus, steps=steps, stages=stages, duration_s=duration, weights=weights,
                calculator_id=calc_id, preview_body=preview_body, create_body=create_body, get_query=get_query)


# --- window and quiet checks ---------------------------------------------------


def window_cfg(config: dict) -> dict:
    return {**DEFAULT_WINDOW, **(config.get("window") or {})}


def pt_today(config: dict, now: Optional[datetime] = None) -> str:
    tz = ZoneInfo(window_cfg(config)["tz"])
    return (now or datetime.now(timezone.utc)).astimezone(tz).strftime("%Y%m%d")


def check_window(config: dict, duration_s: int, now: Optional[datetime] = None) -> None:
    w = window_cfg(config)
    tz = ZoneInfo(w["tz"])
    local = (now or datetime.now(timezone.utc)).astimezone(tz)
    start = local.replace(hour=int(w["start"][:2]), minute=int(w["start"][3:]), second=0, microsecond=0)
    end = local.replace(hour=int(w["end"][:2]), minute=int(w["end"][3:]), second=0, microsecond=0)
    when = f"{w['start']}-{w['end']} {w['tz']} on {','.join(w['days'])}"
    if DAYS[local.weekday()] not in w["days"]:
        raise Refused(f"outside the load window ({when}); it is {local:%a %H:%M}")
    if not start <= local < end:
        raise Refused(f"outside the load window ({when}); it is {local:%a %H:%M}")
    if local + timedelta(seconds=duration_s + 60) > end:
        raise Refused(f"the run would end after {w['end']} ({duration_s}s from {local:%H:%M}); start earlier or shorten it")


Runner = Callable[..., subprocess.CompletedProcess]


def check_quiet(config: dict, target: dict, run: Runner = subprocess.run) -> list[str]:
    """Refuse while a smoke workflow or a uat-dispatch run is live, or when that
    cannot be read. Returns the lines it checked, for the report."""
    checked = []
    smoke = target.get("smoke") or {}
    repo = smoke.get("repo")
    for wf in smoke.get("workflows") or []:
        try:
            r = run(["gh", "run", "list", "--repo", repo, "--workflow", wf, "--status", "in_progress",
                     "--limit", "5", "--json", "databaseId"], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise Refused(f"could not check {wf} in {repo} ({e.__class__.__name__}); not starting")
        if r.returncode != 0:
            raise Refused(f"could not check {wf} in {repo} (gh exit {r.returncode}); not starting")
        try:
            live = json.loads(r.stdout or "[]")
        except ValueError:
            raise Refused(f"could not read gh output for {wf}; not starting")
        if live:
            raise Refused(f"smoke workflow {wf} is running in {repo}; wait for it to finish")
        checked.append(f"{repo} {wf}: idle")
    try:
        r = run(["pgrep", "-f", "uat-dispatch --once"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Refused(f"could not check for a live uat-dispatch run ({e.__class__.__name__})")
    if r.returncode == 0 and r.stdout.strip():
        raise Refused("a uat-dispatch --once run is live; wait for it to finish")
    if r.returncode not in (0, 1):
        raise Refused(f"could not check for a live uat-dispatch run (pgrep exit {r.returncode})")
    checked.append("uat-dispatch --once: not running")
    return checked


# --- kill switch -----------------------------------------------------------------


def stop_file(config: dict) -> Path:
    return Path(os.path.expanduser(os.environ.get("LOAD_STOP_FILE") or config.get("stop_file") or DEFAULT_STOP_FILE))


def pid_file() -> Path:
    return Path(os.path.expanduser(os.environ.get("LOAD_PID_FILE") or DEFAULT_PID_FILE))


def pid_alive(pid: Any) -> bool:
    # Never 0 or negative: os.kill(-1, ...) would address every process we own.
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def read_pid() -> Optional[dict]:
    p = pid_file()
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except ValueError:
        return None


def check_not_running() -> None:
    info = read_pid()
    if info and pid_alive(info.get("k6_pid")):
        raise Refused(f"a load check is already running (k6 pid {info['k6_pid']}); `testplan load-check --stop` stops it")


# --- approval and heads-up -----------------------------------------------------------


def needs_heads_up(target: dict, env: str) -> bool:
    return env == "integ" or str(target.get("product", "")).lower() in HEADS_UP_PRODUCTS \
        or not target.get("own_service", False)


def heads_up_text(plan: Plan, target: dict, start_pt: str) -> str:
    minutes = round(plan.duration_s / 60, 1)
    owner = target.get("owner_channel", "the owning team's channel")
    return (f"[agent] heads-up for {owner}: a small load check on {plan.target} {plan.env} "
            f"({host_of(plan.base_url)}) is planned for {start_pt}. It ramps "
            f"{' -> '.join(map(str, plan.steps))} requests/second (at most {plan.max_vus} at once) "
            f"for about {minutes} min, and stops by itself if errors pass "
            f"{THRESHOLDS['error_rate']:.0%}, the slowest 5% pass {THRESHOLDS['p95_ms'] / 1000:g}s, "
            f"or a pod restarts. Reply here if now is a bad time and we'll hold it.")


# --- bearer token (never printed) ------------------------------------------------------


def _jwt_claims(token: str) -> Optional[dict]:
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        pad = "=" * (-len(parts[1]) % 4)
        return json.loads(base64.urlsafe_b64decode(parts[1] + pad))
    except (ValueError, TypeError):
        return None


def read_token(env_cfg: dict, run: Runner = subprocess.run) -> str:
    """The QA account's bearer token, from LOAD_BEARER_TOKEN_FILE, the env's
    token_file, or its Keychain service. Raises Refused; never echoes it."""
    path = os.environ.get("LOAD_BEARER_TOKEN_FILE") or env_cfg.get("token_file")
    if path:
        p = Path(os.path.expanduser(path))
        if not p.is_file():
            raise Refused("the bearer token file is not readable")
        token = p.read_text().strip()
    elif env_cfg.get("token_keychain"):
        svc = env_cfg["token_keychain"]
        r = run(["security", "find-generic-password", "-s", svc, "-w"], capture_output=True, text=True)
        if r.returncode != 0:
            raise Refused(f"no bearer token in the Keychain under {svc}")
        token = r.stdout.strip()
    else:
        raise Refused("the targets file names no token_keychain or token_file for this env")
    if not token:
        raise Refused("the bearer token is empty")
    return token


def check_token(token: str, env_cfg: dict, duration_s: int, now: Optional[float] = None) -> str:
    """Refuse a token we cannot confirm is a live non-prod one. Returns a line
    that is safe to print (issuer host and minutes left, never the token)."""
    claims = _jwt_claims(token)
    if claims is None:
        raise Refused("the bearer token is not a JWT, so its issuer and expiry cannot be checked")
    iss = str(claims.get("iss", ""))
    want = env_cfg.get("token_issuer")
    if want and not iss.startswith(want):
        raise Refused(f"the token's issuer is {host_of(iss) or 'missing'}, not {host_of(want)}")
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)):
        raise Refused("the bearer token has no expiry")
    left = exp - (now if now is not None else time.time())
    if left < duration_s + 120:
        raise Refused(f"the bearer token expires in {max(0, int(left // 60))} min, before the run would end; refresh it")
    return f"token: issuer {host_of(iss)}, expires in {int(left // 60)} min"


# --- Grafana (read-only) ----------------------------------------------------------------


def qa_runner_env() -> dict:
    """QA_RUNNER_* values from qa-runner.env, with the process environment winning."""
    path = Path(os.path.expanduser(os.environ.get("QA_RUNNER_ENV_FILE") or "~/.config/jira-testplan-bot/qa-runner.env"))
    values: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            line = line.strip()
            if line.startswith("QA_RUNNER_") and "=" in line:
                k, v = line.split("=", 1)
                values[k] = os.path.expanduser(v.strip()) if v.strip().startswith("~/") else v.strip()
    for k, v in os.environ.items():
        if k.startswith("QA_RUNNER_"):
            values[k] = v
    return values


def grafana_settings(config: dict) -> dict:
    env = qa_runner_env()
    g = config.get("grafana") or {}
    return {"url": (g.get("url") or env.get("QA_RUNNER_GRAFANA_URL") or "").rstrip("/"),
            "prom_uid": g.get("prom_uid") or env.get("QA_RUNNER_GRAFANA_PROM_UID") or "",
            "token_file": env.get("QA_RUNNER_GRAFANA_TOKEN_FILE") or "",
            "token_keychain": env.get("QA_RUNNER_GRAFANA_TOKEN_KEYCHAIN") or ""}


def pod_selector(labels: dict) -> str:
    return ",".join(f'{k}="{labels[k]}"' for k in ("cluster", "namespace", "container") if labels.get(k))


def explore_url(grafana: dict, labels: dict, start: datetime, end: datetime) -> str:
    if not grafana.get("url") or not labels:
        return ""
    sel = pod_selector(labels)
    uid = grafana["prom_uid"]
    queries = [
        {"refId": "A", "datasource": {"uid": uid}, "expr": f"sum(kube_pod_container_status_restarts_total{{{sel}}})"},
        {"refId": "B", "datasource": {"uid": uid},
         "expr": f"sum by (pod) (rate(container_cpu_usage_seconds_total{{{sel}}}[1m]))"},
        {"refId": "C", "datasource": {"uid": uid}, "expr": f"sum by (pod) (container_memory_working_set_bytes{{{sel}}})"},
    ]
    panes = {"a": {"datasource": uid, "queries": queries,
                   "range": {"from": str(int((start - timedelta(minutes=2)).timestamp() * 1000)),
                             "to": str(int((end + timedelta(minutes=2)).timestamp() * 1000))}}}
    return f"{grafana['url']}/explore?schemaVersion=1&panes={urllib.parse.quote(json.dumps(panes, separators=(',', ':')))}"


def grafana_token(grafana: dict, run: Runner = subprocess.run) -> str:
    if grafana.get("token_file"):
        p = Path(grafana["token_file"])
        return p.read_text().strip() if p.is_file() else ""
    if grafana.get("token_keychain"):
        r = run(["security", "find-generic-password", "-s", grafana["token_keychain"], "-w"],
                capture_output=True, text=True)
        return r.stdout.strip() if r.returncode == 0 else ""
    return ""


class RestartWatch:
    """Reads the target's container restart total from Grafana's Prometheus
    proxy (read-only). ``check()`` returns "restart", "ok" or "unread"."""

    def __init__(self, grafana: dict, labels: dict, token: str, client: Any = None):
        import httpx

        self.url = f"{grafana['url']}/api/datasources/proxy/uid/{grafana['prom_uid']}/api/v1/query"
        self.query = f"sum(kube_pod_container_status_restarts_total{{{pod_selector(labels)}}})"
        self._client = client or httpx.Client(timeout=10)
        self._headers = {"Authorization": f"Bearer {token}"}
        self.baseline: Optional[float] = None
        self.last: Optional[float] = None
        self.unread_streak = 0

    def read(self) -> Optional[float]:
        try:
            r = self._client.get(self.url, params={"query": self.query}, headers=self._headers)
            if r.status_code != 200:
                return None
            result = r.json().get("data", {}).get("result", [])
            if not result:
                return None
            return float(result[0]["value"][1])
        except Exception:
            return None

    def start(self) -> bool:
        self.baseline = self.read()
        self.last = self.baseline
        return self.baseline is not None

    def check(self) -> str:
        value = self.read()
        if value is None:
            self.unread_streak += 1
            return "unread"
        self.unread_streak = 0
        self.last = value
        if self.baseline is not None and value > self.baseline:
            return "restart"
        return "ok"


# --- summary and report ------------------------------------------------------------------


def _metric(k6: dict, name: str) -> dict:
    return (k6.get("metrics", {}).get(name) or {}).get("values", {}) or {}


def summarize(plan: Plan, k6: Optional[dict], *, started: datetime, ended: datetime, exit_code: int,
              abort_reasons: list[str], approval: Optional[str], checks: list[str], restart: dict,
              explore: str) -> dict:
    k6 = k6 or {}
    dur = _metric(k6, "http_req_duration")
    reqs = _metric(k6, "http_reqs")
    failed = _metric(k6, "http_req_failed")
    crossed = []
    for name, m in (k6.get("metrics") or {}).items():
        for th, res in (m.get("thresholds") or {}).items():
            if isinstance(res, dict) and res.get("ok") is False:
                crossed.append(f"{name}: {th}")
    endpoints = {}
    for e, w in plan.weights.items():
        if not w:
            continue
        d = _metric(k6, f"http_req_duration{{endpoint:{e}}}")
        endpoints[e] = {"requests": int(_metric(k6, f"http_reqs{{endpoint:{e}}}").get("count", 0)),
                        "p50_ms": d.get("med"), "p95_ms": d.get("p(95)"), "p99_ms": d.get("p(99)")}
    if abort_reasons:
        outcome = "stopped"
    elif not k6:
        outcome = "no summary"
    elif crossed:
        outcome = "aborted by threshold"
    elif exit_code == 0:
        outcome = "passed"
    else:
        outcome = f"k6 exit {exit_code}"
    summary = {
        "target": plan.target, "env": plan.env, "host": host_of(plan.base_url),
        "started_at": started.isoformat(), "ended_at": ended.isoformat(),
        "outcome": outcome, "k6_exit": exit_code, "abort_reasons": abort_reasons, "thresholds_crossed": crossed,
        "plan": {"steps_rps": plan.steps, "max_vus": plan.max_vus, "duration_s": plan.duration_s,
                 "weights": plan.weights, "stages": plan.stages, "thresholds": THRESHOLDS},
        "approval": approval, "preflight": checks,
        "results": {
            "requests": int(reqs.get("count", 0)), "rps_reached": reqs.get("rate"),
            "error_rate": failed.get("rate"), "p50_ms": dur.get("med"), "p95_ms": dur.get("p(95)"),
            "p99_ms": dur.get("p(99)"), "max_ms": dur.get("max"),
            "http_5xx": int(_metric(k6, "http_5xx").get("count", 0)),
            "dropped_iterations": int(_metric(k6, "dropped_iterations").get("count", 0)),
            "integration_used_rate": _metric(k6, "integration_used").get("rate"),
            "endpoints": endpoints,
        },
        "pod_restarts": restart, "grafana_explore": explore,
    }
    return redact(summary)


def _ms(v: Any) -> str:
    return "n/a" if v is None else f"{v:,.0f} ms"


def _pct(v: Any) -> str:
    return "n/a" if v is None else f"{v * 100:.2f}%"


def baseline_diff(summary: dict, baseline: Optional[dict]) -> list[str]:
    if not baseline:
        return []
    lines = []
    for key, label in (("p50_ms", "p50"), ("p95_ms", "p95"), ("p99_ms", "p99"), ("error_rate", "errors")):
        now, then = summary["results"].get(key), (baseline.get("results") or {}).get(key)
        if now is None or then is None:
            continue
        fmt = _pct if key == "error_rate" else _ms
        delta = "" if not then else f" ({(now - then) / then * 100:+.0f}%)"
        lines.append(f"- {label}: {fmt(now)} vs baseline {fmt(then)}{delta}")
    return lines


def report_md(summary: dict, baseline: Optional[dict] = None) -> str:
    r = summary["results"]
    p = summary["plan"]
    rows = "\n".join(f"| {e} | {v['requests']} | {_ms(v['p50_ms'])} | {_ms(v['p95_ms'])} | {_ms(v['p99_ms'])} |"
                     for e, v in r["endpoints"].items())
    restart = summary["pod_restarts"]
    rps = "n/a" if r["rps_reached"] is None else f"{r['rps_reached']:.2f}"
    lines = [
        f"# Load check: {summary['target']} on {summary['env']}",
        "",
        f"**Outcome:** {summary['outcome']}  ",
        f"**Host:** {summary['host']}  ",
        f"**When:** {summary['started_at']} to {summary['ended_at']}  ",
        f"**Plan:** {' -> '.join(map(str, p['steps_rps']))} RPS, at most {p['max_vus']} VUs, {p['duration_s']}s  ",
        f"**Approval:** {summary['approval'] or 'none (local run)'}",
        "",
        "## Results",
        "",
        f"- Requests: {r['requests']} ({rps} RPS on average)",
        f"- Errors: {_pct(r['error_rate'])}; 5xx answers: {r['http_5xx']}; dropped iterations: {r['dropped_iterations']}",
        f"- Latency: p50 {_ms(r['p50_ms'])}, p95 {_ms(r['p95_ms'])}, p99 {_ms(r['p99_ms'])}, max {_ms(r['max_ms'])}",
        f"- Outside integrations used: {_pct(r['integration_used_rate'])} of calculator reads (must be 0)",
        f"- Pod restarts: {restart.get('summary', 'not watched')}",
        "",
        "| Endpoint | Requests | p50 | p95 | p99 |",
        "|---|---|---|---|---|",
        rows or "| (none) | 0 | n/a | n/a | n/a |",
    ]
    if summary["abort_reasons"] or summary["thresholds_crossed"]:
        lines += ["", "## Why it stopped", ""]
        lines += [f"- {x}" for x in summary["abort_reasons"] + summary["thresholds_crossed"]]
    diff = baseline_diff(summary, baseline)
    if diff:
        lines += ["", "## Against the baseline", ""] + diff
    lines += ["", "## Server side", "",
              f"[Grafana NPE Explore for the run window]({summary['grafana_explore']})" if summary["grafana_explore"]
              else "No Grafana link (no Grafana settings or labels for this env)."]
    lines += ["", "## Pre-flight", ""] + [f"- {c}" for c in summary["preflight"]]
    return "\n".join(lines) + "\n"


def one_line(summary: dict, run_dir: Path) -> dict:
    r = summary["results"]
    return {"at": summary["started_at"], "target": summary["target"], "env": summary["env"],
            "outcome": summary["outcome"], "requests": r["requests"], "error_rate": r["error_rate"],
            "p95_ms": r["p95_ms"], "dir": str(run_dir)}


def evidence_dir(config: dict) -> Path:
    return Path(os.path.expanduser(os.environ.get("LOAD_EVIDENCE_DIR") or config.get("evidence_dir")
                                   or "~/.local/share/jira-testplan-bot/load-runs"))


def k6_env(plan_path: Path, run_dir: Path, token: str) -> dict:
    """The whole environment k6 runs with: no other variable (and so no other
    secret) of this process reaches it."""
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin:/opt/homebrew/bin"), "HOME": os.environ.get("HOME", ""),
            "LOAD_PLAN": str(plan_path), "LOAD_SUMMARY_DIR": str(run_dir), "LOAD_BEARER_TOKEN": token,
            "K6_NO_USAGE_REPORT": "true"}


def k6_command(k6: str, script: Path) -> list[str]:
    # No --http-debug, ever: it would print the Authorization header.
    return [k6, "run", "--no-color", "--no-usage-report", "--quiet", "--include-system-env-vars", str(script)]
