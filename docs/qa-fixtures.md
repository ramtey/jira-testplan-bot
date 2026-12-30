# Shared QA fixtures (n75)

UAT cases end **Not Run** when a shared test fixture or credential is missing.
These three tools keep that visible. None of them creates, seeds or changes
anything on a test account.

| Tool | What it does | Writes |
|---|---|---|
| `testplan qa-fixtures-check` | Reports each fixture as present, missing or unknown, with the reason | Nothing |
| `agents/qa-runner/scripts/mint-mcp-token.sh` | Mints a short-lived MCP bearer from a QA identity's password and TOTP in Vault | The token file (mode 600) and a one-line outcome record |
| `testplan qa-cleanup` | Lists throwaway records runners left behind (dry-run) | A local listing (mode 600). `--apply --go` deletes only an approved set |

## States and exit codes

- **present**: a positive answer, such as a listed Vault leaf, `caps` with read, or a GET that shows the right shape.
- **missing**: a positive answer of absence, such as an empty listing, `caps` deny, a 404 after the list call worked, or an id that was never registered.
- **unknown**: anything else, such as an expired Vault token, an unreachable host, a 401 or 403, or an answer the tool could not parse. Unknown never counts as missing.

`qa-fixtures-check` exits with:

- `0` when every fixture is present
- `4` when at least one fixture is missing
- `3` when nothing is missing but at least one fixture is unknown
- `2` on a usage error

`--json` gives the same report as JSON with the same exit code. `--fixture <id>` checks only that fixture.

## Fixtures

| id | Checked by | Settings (`.env`) |
|---|---|---|
| `digisign-fixtures` | GET `/templates`, `/templates/{id}/recipients`, `/envelopes/{id}`, `/envelopes/{id}/recipients` with the owner's bearer. Needs a template with 2 signer roles in 2 signing orders, and a sent, unfinished envelope with 2 signing orders. No live bearer, or it answers 401/403, and `QA_FIXTURE_DIGISIGN_MINT_IDENTITY` set: mints a 5-minute MCP token for that identity (`mint-mcp-token.sh`, temp file removed at once) and reads that identity's own `_MINT_TEMPLATE_ID` / `_MINT_ENVELOPE_ID` through the MCP read tools `digisign_find_templates` / `digisign_get_envelope` (the DigiSign API refuses a minted token's MCP audience). A failed mint is unknown, never missing; no minted envelope id is unknown. | `QA_FIXTURE_DIGISIGN_*` |
| `mcp-auth-creds` | `mint-mcp-token.sh <identity> --check` for each identity (Vault `check` and `ls`). It also shows Keychain presence (attributes only) and the last mint outcome. | `QA_FIXTURE_MCP_*`, and `QA_RUNNER_MCP_MINT_IDENTITIES` in `qa-runner.env` |
| `sso-vault-binding` | Vault `caps` on the path the group binding should open | `QA_FIXTURE_SSO_BINDING_*` |
| `coach-qa-account` | Vault `ls` of the account's folder, plus an optional unauthenticated health GET | `QA_FIXTURE_COACH_*` |
| `throwaway-cleanup` | The last `qa-cleanup` dry-run: every source was read, and nothing old enough is waiting | `QA_CLEANUP_*` |

Vault calls go through `UAT_PREFLIGHT_VAULT_SCRIPT`, the same wrapper `uat-gap --preflight` uses. Stdin is `/dev/null`, so the wrapper can never open a login. The tools only use `check`, `caps` and `ls`, and never read a value.

## Minting an MCP token

```bash
agents/qa-runner/scripts/mint-mcp-token.sh cred-a --check          # creds in Vault? (0 yes, 4 no, 3 unknown)
agents/qa-runner/scripts/mint-mcp-token.sh cred-a --out /tmp/a.tok # mint; the token is never printed
```

The script never prints a secret:

1. It checks the Vault token and lists the identity's leaf.
2. `vault-safe.sh exec` copies the three fields into a child shell's environment. The child writes them to mode-600 files in a mode-700 temp dir, which is removed on exit.
3. `mint-mcp-token.cjs` reads and deletes those files.
4. It signs in with authorization code + PKCE in headless Chromium, through `api-check.cjs`'s widget driver. The driver only ever picks password and authenticator app. Email, SMS and push are never chosen, and any authenticator call the driver did not choose is blocked.
5. It exchanges the code and writes the token to a new mode-600 file.

The script refuses production-looking hosts and an existing output file.

Exit codes:

- `0` ok
- `2` not configured
- `3` unknown (Vault)
- `4` missing creds
- `5` sign-in stopped (for example, an enrollment policy offers only a factor it will not pick)
- `6` token exchange failed
- `7` setup

## Cleaning up throwaway records

Runners name what they create after the ticket. `QA SK-123 throwaway`, `123 QA SK-123 outbox` and `QA3318 Maple Ave` match the default pattern (`QA_CLEANUP_NAME_PATTERNS` replaces it). A record is eligible only when all of these hold:

- its name matches
- its creation time is older than `QA_CLEANUP_MIN_AGE_HOURS` (default 24). A record with no time is never eligible.
- it is not protected. The registered fixture ids are always protected.

Sources:

- `--from <dump.json>`: records, or a read tool's saved answer
- `QA_CLEANUP_MCP_URL` with a mode-600 token file and `QA_CLEANUP_MCP_READS`. These are JSON-RPC `tools/call` requests to read tools only. A tool name without search, list, find or get is refused before any call.

A source that could not be read is reported as not read, never as empty. So is an answer whose shape is not recognised, such as `{"error": "permission denied"}` or an object without a known list key (`files`, `envelopes`, `records`, ...): only a known list key holding `[]` is an empty listing. Any source not read makes `throwaway-cleanup` unknown and `--apply` refuse.

`--apply` needs `--go <token>`. The dry-run prints that token for exactly the eligible set with a configured DELETE route, on that day. It also needs a complete listing. Kinds with no route stay manual. Deletes are never retried: an unreachable host is reported as "outcome unknown".
