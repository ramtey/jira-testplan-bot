# securitytests: `testplan authz-check` (n38 phase 1)

The "authz pair" check. For each configured read route it makes exactly three
calls, once each:

| Role | Who | Must |
|---|---|---|
| `b_own` | account B, reading an object B owns | succeed (the control) |
| `a_cross` | account A, a different account, reading B's object | be denied (401/403/404) |
| `anon` | no credentials | be denied (401/403) |

A **finding** means A or an anonymous caller read B's object. It becomes a
private draft note (`[Product][Security] …`, mode 0600) in the run's evidence
folder. Nothing posts it. A control that fails makes the route
**inconclusive**, never a pass.

## Guardrails (all in `src/app/authz_check.py`, all tested in `tests/test_authz_check.py`)

- Integ hosts only, from an explicit allow list; any host with `prod`, any
  non-integ host, IP literals, plain http and odd ports are refused, failing
  closed. Redirects are never followed.
- GET and HEAD only. No request body, no auth/cookie/token/method-override
  headers in the route file.
- One request per route per role, no retries, at most 10 routes (30 requests),
  at least 1s between requests.
- A live run needs `--go <token>` (a digest of the exact route set plus the PT
  date: one day only) and `--heads-up-sent`.
- Tokens come from the Keychain only (`tpb-authz:account-a`,
  `tpb-authz:account-b`, or per product). Each must be a JWT from a listed
  non-prod issuer, unexpired, and not a protected shared account (the n35
  protected-accounts file; each account there needs `identities`).
- Kill switch: `touch ~/.agents/AUTHZ_STOP` blocks a start and stops a run
  before its next request.
- Tokens, cookies, emails and auth headers are masked in every report, log
  line and draft. No response body is kept: status, field names and a short
  hash only.

## Files

- `authz_targets.example.yaml`: the shape of the real file,
  `~/.config/jira-testplan-bot/authz_targets.yaml` (local, never committed).
- `authz_targets.mock.yaml` + `mock_authz_server.py`: a loopback mock with
  allowed, denied, leaky, open, broken and redirecting routes.

```sh
python securitytests/mock_authz_server.py --port 8766 &
testplan authz-check --targets-file securitytests/authz_targets.mock.yaml \
  --local-base-url http://127.0.0.1:8766 \
  --protected-accounts-file agents/qa-runner/protected-accounts.example.json
testplan authz-check --dry-run            # the real route set; sends nothing
```

`--run-id N` also records per-route results (statuses, field names, hashes;
never the draft) on UAT run N under `security_exploratory`, outside the case
results. Without it the report stands alone.

The plan's **Security exploratory** list (`src/app/security_exploratory.py`)
names these routes and the file's `open_items` for any ticket whose PRs touch
a mapped repo. It sits outside the progress key, like the other out-of-UAT
lists.
