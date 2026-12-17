"""load-check: a small, capped load check against a staging (or integ) API (n37).

All the guardrails live in ``src/app/load_check.py``; this file wires them up
and runs k6. ``--dry-run`` prints the plan, the caps, the k6 options and the
approval token, and sends nothing to the target.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import typer
from typing_extensions import Annotated

from ...app import load_check as lc

REPO_ROOT = Path(__file__).resolve().parents[3]

EXIT_PASSED, EXIT_REFUSED, EXIT_STOPPED, EXIT_NO_K6 = 0, 2, 3, 4


def _say(line: str = "") -> None:
    typer.echo(line)


def _k6() -> Optional[str]:
    return shutil.which("k6") or (str(Path("/opt/homebrew/bin/k6")) if Path("/opt/homebrew/bin/k6").exists() else None)


def _stop() -> None:
    info = lc.read_pid()
    if not info or not lc.pid_alive(info.get("k6_pid")):
        _say("No load check is running.")
        raise typer.Exit(0)
    os.kill(int(info["k6_pid"]), signal.SIGINT)
    _say(f"Sent SIGINT to k6 (pid {info['k6_pid']}); it stops and writes its partial summary to {info.get('run_dir')}.")


def load_check(
    target: Annotated[str, typer.Option("--target", help="A target in the targets file.")] = "calculator",
    env: Annotated[str, typer.Option("--env", help="staging, integ (needs --allow-integ) or local (mock server).")] = "staging",
    rps: Annotated[int, typer.Option("--rps", help=f"Peak requests/second (1-{lc.CEILING_RPS}); ramps 1 -> 2 -> 5.")] = 5,
    vus: Annotated[int, typer.Option("--vus", help=f"Most requests in flight at once (1-{lc.CEILING_VUS}).")] = 10,
    step_seconds: Annotated[int, typer.Option("--step-seconds", help="How long each lower step holds (>= 60s).")] = 60,
    peak_seconds: Annotated[int, typer.Option("--peak-seconds", help="How long the peak step holds (>= 60s).")] = 120,
    include_create: Annotated[bool, typer.Option("--include-create", help="Also POST /v1/calculations (writes draft rows).")] = False,
    allow_integ: Annotated[bool, typer.Option("--allow-integ", help="Permit an integ host (its DB is shared with dev).")] = False,
    go: Annotated[Optional[str], typer.Option("--go", help="Ram's approval token for this exact run (the dry run prints it).")] = None,
    heads_up_sent: Annotated[bool, typer.Option("--heads-up-sent", help="Ram confirmed the printed heads-up went out.")] = False,
    no_restart_watch: Annotated[bool, typer.Option("--no-restart-watch", help="Run without the Grafana pod-restart abort.")] = False,
    save_baseline: Annotated[bool, typer.Option("--save-baseline", help="Save this run as the target/env baseline.")] = False,
    base_url: Annotated[Optional[str], typer.Option("--base-url", help="env local only: the mock server URL.")] = None,
    targets_file: Annotated[Optional[str], typer.Option("--targets-file", help="Default: LOAD_TARGETS_FILE or ~/.config/jira-testplan-bot/load_targets.yaml.")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Print the plan, caps, k6 options and go token; send nothing.")] = False,
    stop: Annotated[bool, typer.Option("--stop", help="Stop the running load check (SIGINT to k6).")] = False,
):
    """
    Run a capped k6 load check against one target, with every guardrail in code.

    Exit codes: 0 passed; 2 refused by a guardrail; 3 stopped or aborted by a
    threshold, the kill switch or a pod restart; 4 k6 is not installed.

    Examples:
        testplan load-check --dry-run
        testplan load-check --env staging --go go-calculator-staging-5rps-10vu-260s-20261217
        testplan load-check --stop
    """
    if stop:
        _stop()
        return
    started_cli = datetime.now(timezone.utc)
    try:
        config = lc.load_targets(lc.targets_path(targets_file))
        plan = lc.build_plan(config, target, env, rps=rps, vus=vus, step_s=step_seconds, peak_s=peak_seconds,
                             include_create=include_create, allow_integ=allow_integ, base_url=base_url)
    except lc.Refused as e:
        _say(f"REFUSED: {e}")
        raise typer.Exit(EXIT_REFUSED)
    t = config["targets"][target]
    env_cfg = (t.get("envs") or {}).get(env, {}) if env != "local" else {}
    today = lc.pt_today(config, started_cli)
    token_expected = plan.go_token(today)
    heads_up = env != "local" and lc.needs_heads_up(t, env)
    grafana = lc.grafana_settings(config)
    labels = env_cfg.get("grafana") or {}
    script = (REPO_ROOT / plan.script).resolve()

    if dry_run:
        _dry_run(config, plan, t, env_cfg, token_expected, heads_up, grafana, labels, script)
        return

    # --- pre-flight: every check must pass ---------------------------------
    checks: list[str] = []
    try:
        sf = lc.stop_file(config)
        if sf.exists():
            raise lc.Refused(f"kill switch is on ({sf} exists); remove it to allow runs")
        checks.append(f"kill switch off ({sf} absent)")
        lc.check_not_running()
        k6 = _k6()
        if not k6:
            _say("k6 is not installed: HOMEBREW_NO_INSTALL_CLEANUP=1 HOMEBREW_NO_AUTO_UPDATE=1 brew install k6")
            raise typer.Exit(EXIT_NO_K6)
        if env == "local":
            token = "local-mock-token"
            checks.append("env local: loopback mock, no window/smoke/approval/token checks")
        else:
            lc.check_window(config, plan.duration_s, started_cli)
            checks.append("inside the load window")
            checks += lc.check_quiet(config, t)
            if go != token_expected:
                raise lc.Refused(f"--go must be Ram's approval token for this run: {token_expected}")
            checks.append(f"approval token {go}")
            if heads_up and not heads_up_sent:
                _say(lc.heads_up_text(plan, t, "now"))
                raise lc.Refused("this target/env needs the heads-up above sent first (by Ram); then pass --heads-up-sent")
            if heads_up:
                checks.append("heads-up confirmed sent")
            token = lc.read_token(env_cfg)
            checks.append(lc.check_token(token, env_cfg, plan.duration_s))
    except lc.Refused as e:
        _say(f"REFUSED: {e}")
        raise typer.Exit(EXIT_REFUSED)

    watch: Optional[lc.RestartWatch] = None
    restart = {"watched": False, "summary": "not watched"}
    if env != "local" and not no_restart_watch:
        gtoken = lc.grafana_token(grafana)
        if not (grafana["url"] and grafana["prom_uid"] and labels and gtoken):
            _say("REFUSED: the pod-restart abort needs Grafana settings, this env's grafana labels and a viewer "
                 "token (QA_RUNNER_GRAFANA_TOKEN_KEYCHAIN/FILE); or pass --no-restart-watch")
            raise typer.Exit(EXIT_REFUSED)
        watch = lc.RestartWatch(grafana, labels, gtoken)
        gtoken = ""
        if not watch.start():
            _say("REFUSED: could not read the pod restart count from Grafana; not starting")
            raise typer.Exit(EXIT_REFUSED)
        restart = {"watched": True, "baseline": watch.baseline}
        checks.append(f"pod restarts read from Grafana: {watch.baseline:g} before the run")
    elif env != "local":
        checks.append("pod-restart watch OFF (--no-restart-watch)")

    # --- run ---------------------------------------------------------------
    run_dir = lc.evidence_dir(config) / f"{started_cli:%Y%m%dT%H%M%SZ}-{plan.target}-{plan.env}"
    run_dir.mkdir(parents=True, exist_ok=True)
    plan_path = run_dir / "plan.json"
    plan_path.write_text(json.dumps(plan.k6_plan(), indent=2))
    log_path = run_dir / "k6.log"
    _say(f"Running {plan.target} on {plan.env}: {' -> '.join(map(str, plan.steps))} RPS, "
         f"<= {plan.max_vus} VUs, {plan.duration_s}s. Evidence: {run_dir}")
    started = datetime.now(timezone.utc)
    abort_reasons: list[str] = []
    with log_path.open("w") as log:
        proc = subprocess.Popen(lc.k6_command(k6, script), env=lc.k6_env(plan_path, run_dir, token),
                                cwd=str(run_dir), stdout=log, stderr=subprocess.STDOUT)
        token = ""
        lc.pid_file().parent.mkdir(parents=True, exist_ok=True)
        lc.pid_file().write_text(json.dumps({"k6_pid": proc.pid, "wrapper_pid": os.getpid(), "run_dir": str(run_dir)}))
        try:
            abort_reasons = _supervise(proc, config, watch, restart)
        finally:
            lc.pid_file().unlink(missing_ok=True)
    ended = datetime.now(timezone.utc)

    k6_summary_path = run_dir / "k6-summary.json"
    k6_summary = json.loads(k6_summary_path.read_text()) if k6_summary_path.exists() else None
    if k6_summary is not None:  # redact in place: nothing credential-shaped stays on disk
        k6_summary_path.write_text(json.dumps(lc.redact(k6_summary), indent=2))
    if log_path.exists():
        log_path.write_text(lc.redact(log_path.read_text()))
    if watch:
        restart["after"] = watch.last
        restart["summary"] = (f"{watch.baseline:g} before, {watch.last:g} after"
                              if watch.last is not None else f"{watch.baseline:g} before, unread after")
    explore = lc.explore_url(grafana, labels, started, ended)
    summary = lc.summarize(plan, k6_summary, started=started, ended=ended, exit_code=proc.returncode,
                           abort_reasons=abort_reasons, approval=go if env != "local" else None,
                           checks=checks, restart=restart, explore=explore)
    baseline_path = lc.evidence_dir(config) / f"baseline-{plan.target}-{plan.env}.json"
    baseline = json.loads(baseline_path.read_text()) if baseline_path.exists() else None
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    (run_dir / "report.md").write_text(lc.report_md(summary, baseline))
    with (lc.evidence_dir(config) / "runs.jsonl").open("a") as f:
        f.write(json.dumps(lc.one_line(summary, run_dir)) + "\n")
    if save_baseline and summary["outcome"] == "passed":
        baseline_path.write_text(json.dumps(summary, indent=2))
        _say(f"Saved as the baseline: {baseline_path}")
    elif save_baseline:
        _say("Not saved as the baseline: only a run that passed can be one.")

    r = summary["results"]
    _say(f"{summary['outcome'].upper()}: {r['requests']} requests, errors {lc._pct(r['error_rate'])}, "
         f"p95 {lc._ms(r['p95_ms'])}")
    _say(f"  {run_dir / 'report.md'}")
    if explore:
        _say(f"  Grafana: {explore}")
    raise typer.Exit(EXIT_PASSED if summary["outcome"] == "passed" else EXIT_STOPPED)


def _supervise(proc: subprocess.Popen, config: dict, watch: Optional[lc.RestartWatch], restart: dict) -> list[str]:
    """Wait for k6, stopping it on the kill switch or a pod restart."""
    reasons: list[str] = []
    last_stop = last_restart = time.monotonic()
    stop_path = lc.stop_file(config)
    try:
        while proc.poll() is None:
            time.sleep(1)
            now = time.monotonic()
            if not reasons and now - last_stop >= lc.STOP_POLL_S:
                last_stop = now
                if stop_path.exists():
                    reasons.append(f"kill switch: {stop_path} appeared")
            if not reasons and watch and now - last_restart >= lc.RESTART_POLL_S:
                last_restart = now
                state = watch.check()
                if state == "restart":
                    reasons.append(f"pod restart: count went {watch.baseline:g} -> {watch.last:g}")
                elif watch.unread_streak >= lc.RESTART_READ_FAILURES_TO_ABORT:
                    reasons.append("pod-restart watch lost: Grafana unreadable for a minute")
            if reasons and proc.poll() is None:
                proc.send_signal(signal.SIGINT)
                _wait_or_kill(proc)
    except KeyboardInterrupt:
        reasons.append("stopped from the terminal (Ctrl-C)")
        if proc.poll() is None:
            proc.send_signal(signal.SIGINT)
            _wait_or_kill(proc)
    if proc.poll() is not None and proc.returncode in (105,) and not reasons:
        reasons.append("stopped by --stop (SIGINT)")
    return reasons


def _wait_or_kill(proc: subprocess.Popen) -> None:
    try:
        proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def _dry_run(config: dict, plan: lc.Plan, t: dict, env_cfg: dict, token_expected: str, heads_up: bool,
             grafana: dict, labels: dict, script: Path) -> None:
    _say(f"DRY RUN (nothing is sent to {lc.host_of(plan.base_url)})")
    _say(f"target {plan.target} · env {plan.env} · host {lc.host_of(plan.base_url)} (allow list + {plan.env} shape: ok)")
    _say(f"ceilings: {lc.CEILING_RPS} RPS, {lc.CEILING_VUS} VUs, {lc.CEILING_DURATION_S}s · "
         f"this run: peak {plan.peak_rps} RPS, <= {plan.max_vus} VUs, {plan.duration_s}s")
    _say(f"ramp: {' -> '.join(map(str, plan.steps))} RPS · stages {json.dumps(plan.stages)}")
    _say(f"endpoints (weight): {', '.join(f'{k}={v}' for k, v in plan.weights.items())}")
    _say(f"abort thresholds: errors >= {lc.THRESHOLDS['error_rate']:.0%}, p95 >= {lc.THRESHOLDS['p95_ms']}ms, "
         f"5xx streak > {lc.THRESHOLDS['max_5xx_streak']}, any outside integration used, pod restart "
         f"(Grafana every {lc.RESTART_POLL_S}s)")
    sf = lc.stop_file(config)
    _say(f"kill switch: {sf} {'EXISTS (runs blocked)' if sf.exists() else 'absent'} · stop a run: testplan load-check --stop")
    if plan.env != "local":
        try:
            lc.check_window(config, plan.duration_s)
            _say("window: inside now")
        except lc.Refused as e:
            _say(f"window: {e}")
        try:
            for line in lc.check_quiet(config, t):
                _say(f"quiet: {line}")
        except lc.Refused as e:
            _say(f"quiet: WOULD REFUSE: {e}")
        try:
            token = lc.read_token(env_cfg)
            _say(lc.check_token(token, env_cfg, plan.duration_s))
            token = ""
        except lc.Refused as e:
            _say(f"token: WOULD REFUSE: {e}")
        gtoken_ok = bool(lc.grafana_token(grafana))
        _say(f"pod-restart watch: {'ready' if grafana['url'] and labels and gtoken_ok else 'NOT READY'} "
             f"(grafana url {'set' if grafana['url'] else 'missing'}, labels {lc.pod_selector(labels) or 'missing'}, "
             f"viewer token {'present' if gtoken_ok else 'missing'})")
        _say(f"heads-up: {'needed; Ram sends it, then pass --heads-up-sent' if heads_up else 'not needed (own service on ' + plan.env + ')'}")
        if heads_up:
            _say("  " + lc.heads_up_text(plan, t, "<time> PT"))
        _say(f"approval token (valid today, PT): {token_expected}")
    _say("k6 plan (plan.json; the token is not in it):")
    _say(json.dumps(plan.k6_plan(), indent=2))
    k6 = _k6()
    if not k6:
        _say("k6: NOT INSTALLED (HOMEBREW_NO_INSTALL_CLEANUP=1 HOMEBREW_NO_AUTO_UPDATE=1 brew install k6)")
        return
    # `k6 inspect` evaluates the script's options offline; no request is made.
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "plan.json"
        p.write_text(json.dumps(plan.k6_plan()))
        r = subprocess.run([k6, "inspect", "--include-system-env-vars", str(script)], env=lc.k6_env(p, Path(tmp), "dry-run-no-token"),
                           capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        _say(f"k6 inspect failed (exit {r.returncode}): {lc.redact(r.stderr.strip())[:800]}")
        raise typer.Exit(EXIT_REFUSED)
    opts = json.loads(r.stdout)
    shown = {k: opts.get(k) for k in ("scenarios", "thresholds", "summaryTrendStats")}
    _say("k6 options (k6 inspect):")
    _say(json.dumps(shown, indent=2))
