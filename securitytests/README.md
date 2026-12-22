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

## Setup (local only; nothing here touches the network)

```sh
testplan authz-check --preflight                 # every gap, with the command that closes it
testplan authz-setup identity <alias> <login>    # identities for each protected shared login (first)
testplan authz-setup object <route>[,<route>] <id>   # an object account B owns, per route
testplan authz-setup token --account a --from-clipboard   # then b; add --product P where the file
                                                          # gives P its own Keychain names
testplan authz-setup token --account a --product pilot --from-file ~/tok.txt --delete   # or from a 600 file
testplan authz-check --preflight --check-tokens  # decodes stored tokens locally: issuer, expiry, A != B
testplan authz-check --dry-run --sample-report   # every request, the go token, and what a run records
```

- `--preflight` checks Keychain items by name only (no value is read) unless
  `--check-tokens` is given; it exits 0 only with no gaps. Identity warnings
  (`[WRN]`) do not fail it: they are listed, and the last line says `--go`
  refuses until they are fixed.
- `authz-setup token` reads the token from `--from-file <path>`, the clipboard
  (then empties it), stdin or a hidden prompt, never argv, and never prints it.
  `--from-file` takes only a regular file you own with mode 600 (or 400), no
  link, at most 16 KiB, and strips whitespace; `--delete` then overwrites the
  file with zeros and removes it, but only after the token is stored (a refused
  token leaves the file). Writes go through `security -i` on stdin. `security -i`
  splits lines at 4 KiB and echoes the rest, so tokens over 3500 chars are
  refused before anything is sent to it; the stored value is confirmed by hash.
- What `authz-setup token` knows is wrong is refused: not a JWT, a prod or
  unlisted issuer, expiring within 5 minutes, a protected shared login, or no
  protected-accounts file at all. What it cannot confirm is stored with a
  `WARNING`: a protected account lists no identities yet (so the token cannot
  be matched against it), the token has no identity claim, or it is the same
  account as the other letter's slot.
- `authz-check --go` checks every slot strictly before any request: an unknown
  or mismatched identity refuses the run with a message naming the slot
  (`slot tpb-authz:account-a (one account A): ...`). `--dry-run` reads no
  Keychain item, so it does not decode identities; it points at
  `--preflight --check-tokens`, which reports them as warnings.
- `authz-setup object` changes only that route's `b_object_id` line (comments
  and layout kept), checks the result parses to exactly that change, and keeps
  a timestamped 0600 backup. A route may set `object_id_pattern` (a regex the
  id must match).
- `--dry-run` works before object ids are filled in (they show as NOT SET),
  but prints no go token until every route has one, and a live run still
  refuses a placeholder.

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

# `testplan api-check` (n39 phase 1)

Status checks against a partner-style HTTP API that signs in with OAuth on its
own docs page. It runs from inside a signed-in browser page so no token ever
leaves the page or touches disk. There are two kinds of check:

| Kind | What it does |
|---|---|
| `status` | one request by a role (`a`, `b`, `a_narrow`, `b_narrow`, `anon`, `garbage`); pass when the status (and the API's error `code`, if given) matches |
| `spec` | one anonymous GET of the OpenAPI document; fails if an operation the run cares about is missing or declares no scope |

A **finding** is a status check whose `finding_if_ok` is set and that got a 2xx
(for example account A read B's object, or an anonymous caller listed
objects). Drafts are private (mode 0600) and nothing posts them.

## Guardrails (`src/app/api_check.py`, `agents/qa-runner/scripts/api-check.cjs`, tested in `tests/test_api_check_n39.py`)

- Integ hosts only, from an explicit allow list (shared with `authz-check`).
- Signed-in roles may only read (GET/HEAD). Only `anon` may send a write, to
  prove it is refused, and never with a body.
- **Send guard** (`src/app/send_guard.py`, mirrored in
  `agents/qa-runner/scripts/send-guard.cjs`, same fixture
  `tests/fixtures/send_guard_cases.json`): a request that could email or SMS
  a person (send, resend, remind, in-person signing, signer links, sharing,
  notify switches) is refused for any role before it leaves, in the planner,
  in the browser executor and at the browser's network layer. The UAT
  runner's `http_request` tool applies the same guard when a profile sets
  `"http_send_guard": true`.
- Max 30 requests, at least 1s apart, no retries. A live run needs
  `--go <token>` (a digest of the exact request list plus the PT date) and a
  stop file halts it between requests.
- Credentials come from the Keychain only (login, password, optional TOTP
  seed per account), go to the executor on stdin and are scrubbed from its
  output. Protected shared accounts are refused.
- **Sign-in widget** (SK-3506): the executor walks the identity provider's
  Okta Identity Engine widget one screen at a time from element metadata
  (never a value): email → choose **Password** → password → choose the
  **authenticator app** → TOTP code (one retry, with the next 30 s code, only
  after the page says the first was wrong). Email, SMS, phone and push are
  never chosen, and the network layer blocks any "choose this authenticator"
  call the executor did not make itself. A stop names the step and the page,
  e.g. `sign-in for a: step 'password' - no submit button matched
  (id-integ.example.com/oauth2/v1/authorize)`. Screen model:
  `tests/fixtures/okta_oie_widget_screens.json`.

The real target file is local:
`~/.config/jira-testplan-bot/api_checks/<product>.yaml` (or
`API_CHECK_TARGETS_FILE`). `api_checks.example.yaml` shows the shape.

```sh
testplan api-check --product partner-api --refresh-routes --from-source /path/to/service/src
testplan api-check --product partner-api --preflight      # local checks only
testplan api-check --product partner-api --dry-run        # prints the exact requests + go token
testplan api-check --product partner-api --go <token> --run-id N
```

Exit codes: 0 pass, 1 finding, 2 refused, 3 stopped, 4 inconclusive.
