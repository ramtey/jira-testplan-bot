# Load checks (n37 phase 1)

`testplan load-check` runs one small, capped k6 check against a staging (or,
with `--allow-integ`, integ) API. Every guardrail is in code
(`src/app/load_check.py`, checked again in the k6 script) and tested
(`tests/test_load_check.py`).

| Guardrail | Rule |
|---|---|
| Hosts | on the targets file's list **and** shaped `*-staging*`/`staging-*` or `*-integ*`/`integ-*`; anything with `prod` in it is refused |
| Caps | at most 5 RPS, 10 VUs, 10 minutes; ramp 1 -> 2 -> 5, each step held at least 60s |
| Aborts | error rate >= 2%, p95 >= 5s, a 5xx streak over 10, any call that reached an outside integration, a pod restart (Grafana, every 15s) |
| Window | weekdays 17:30-20:00 PT, ending inside it; refused while a smoke workflow or `uat-dispatch --once` runs, or when that can't be checked |
| Kill switch | `~/.agents/LOAD_STOP` blocks starts and stops a run; `testplan load-check --stop` sends SIGINT (k6 writes a partial summary) |
| Approval | `--go <token>`; the dry run prints the token for that exact target, env, caps and date |
| Heads-up | integ, Forms or DigiSign: prints an `[agent]` heads-up for Ram to send, then needs `--heads-up-sent`. Nothing is ever sent from here |
| Secrets | the bearer token goes Keychain -> k6's environment only; never printed or saved; evidence is redacted |

## Files

- `calculator/calculator.js`: the k6 script. `GET /v1/calculators/:id` with no query (so no address or price ever reaches Spoke or fees),
  `POST /v1/calculations/preview`, and `POST /v1/calculations` only with `--include-create` (it writes draft rows).
- `load_targets.example.yaml`: copy to `~/.config/jira-testplan-bot/load_targets.yaml` and fill in hosts, Grafana labels and the smoke repo.
- `mock_calculator_server.py`: a loopback stand-in for the API, used by the tests and `--env local`.

## Use

```bash
testplan load-check --dry-run                       # plan, caps, k6 options, readiness, go token; sends nothing
testplan load-check --env staging --go <token>      # the real run, inside the window
testplan load-check --stop                          # stop a running check
testplan load-check --env local --base-url http://127.0.0.1:<port> --step-seconds 1 --peak-seconds 2   # against the mock
```

Evidence lands in `<evidence_dir>/<UTC stamp>-<target>-<env>/`: `plan.json`,
`k6.log`, `k6-summary.json`, `summary.json`, `report.md` (with a Grafana
Explore link for the run window), plus one line per run in
`<evidence_dir>/runs.jsonl`. `--save-baseline` keeps a passing run as
`baseline-<target>-<env>.json`; later reports compare against it.

## Before the first real run

- k6: `HOMEBREW_NO_INSTALL_CLEANUP=1 HOMEBREW_NO_AUTO_UPDATE=1 brew install k6`
- The QA account's bearer token in the Keychain (it is never typed on a command line):
  `security add-generic-password -U -s tpb-load:calculator-staging -a qa -w` (prompts for the value).
  Okta access tokens last about an hour; the wrapper refuses one that would expire mid-run.
- A Grafana viewer token for the restart abort, the same one `deployed-image.sh` uses
  (`QA_RUNNER_GRAFANA_TOKEN_KEYCHAIN` or `_FILE` in `qa-runner.env`); or run with `--no-restart-watch`.
