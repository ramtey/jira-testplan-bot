# Configuration

All configuration is environment variables, read from `.env` at process start.
Copy [`.env.example`](../.env.example) to `.env` and fill it in.

> `.env` is read once at startup and uvicorn's `--reload` does not watch it.
> **Restart the backend after any change here** — a stale process serves the
> old values.

## Required

| Variable | What it is |
| --- | --- |
| `JIRA_URL` | e.g. `https://your-company.atlassian.net` |
| `JIRA_USERNAME` | The Atlassian account email the bot acts as |
| `JIRA_API_TOKEN` | Token from [id.atlassian.com](https://id.atlassian.com/manage-profile/security/api-tokens) |
| `ANTHROPIC_API_KEY` | Required when `LLM_PROVIDER=claude` (the default) |
| `MONGODB_URI` | Persistence for plan runs, Bug Lens analyses and test progress |

## LLM

**Using Claude API** (recommended):
1. Get API key from [console.anthropic.com](https://console.anthropic.com/)
2. Add to `.env`:
   ```
   LLM_PROVIDER=claude
   # LLM_MODEL=claude-opus-5   # optional — this is the default
   ANTHROPIC_API_KEY=sk-ant-api03-...
   # Optional: raise from the 600s default when generating plans for
   # parents with many subtasks (Opus can spend several minutes at the
   # 16k-token output cap before the read times out).
   # CLAUDE_API_TIMEOUT_SECONDS=900
   ```

**Alternative**: Ollama (local, free) - set `LLM_PROVIDER=ollama` and `LLM_MODEL=llama3.1` in `.env`

## GitHub (optional)

Enables PR code diffs, review comments, and repository documentation for better test plans.

1. Go to [GitHub Settings → Tokens](https://github.com/settings/tokens)
2. Generate new token with `repo` scope
3. Add to `.env`: `GITHUB_TOKEN=ghp_...`
4. **If using enterprise**: Authorize SSO for your organization

Without GitHub token, test plans use only Jira data (basic PR titles and commits).

## Tell it about your team (optional)

These settings describe whoever is running the bot. They are config rather than
code on purpose: a clone that inherited another team's Jira projects,
coworkers and repos could only ever be wrong for everyone else, and none of it
belongs in a public repo. All are optional, and `.env.example` carries a
worked example of each.

| Setting | What it does | Without it |
|---|---|---|
| `WORKFLOW_PROJECT_PREFIXES` | Which Jira projects get the QA workflow actions (Pull to Testing, Pass to UAT, Fail back, and the UAT review's transition); the backend refuses the actions elsewhere | No workflow buttons anywhere — the hand-off UI stays hidden |
| `TEAM_GITHUB_LOGIN_TO_JIRA` | GitHub login → `[Jira accountId, display name]`, for choosing who a fail-back returns to | Falls back to searching Jira by commit email → profile name → login; misses anyone whose GitHub name differs from their Jira name, or who commits via a GitHub noreply address. Logged once at startup of the first lookup |
| `BOT_DISPLAY_NAMES` | Jira display names of service accounts that must never be left holding a ticket | Only the accountId-based check guards the hand-off |
| `BUG_LENS_REPO_HINTS` | Product keyword regex → repos to code-search when a bug ticket has no linked PR | Bug Lens searches only repos the ticket actually links |
| `QA_ACTOR_EMAIL` | Who a tick in the browser is recorded as. Every case result names its actor, so a person's pass and a runner's pass stay distinct; the app has no login, so this is how it knows the person | Ticks are recorded as a person with no name — still never confused with a runner, but not attributable |
| `UAT_RUNNER_PROFILES_FILE` | JSON file of runner profiles for `testplan uat-run`: per profile, the repos and surfaces it tests and the agent, working directory and allowlist it runs with. See [ops/uat/runner-profiles.example.json](../ops/uat/runner-profiles.example.json). Default `~/.config/jira-testplan-bot/uat-runner-profiles.json` | Every case is `no_runner_profile`; nothing runs |
| `API_CHECK_TARGETS_FILE` | YAML file of `testplan api-check` targets (page, hosts, accounts, checks). See [securitytests/api_checks.example.yaml](../securitytests/api_checks.example.yaml). Default `~/.config/jira-testplan-bot/api_checks/<product>.yaml` | `api-check` refuses; nothing is sent |
| `BITRISE_API_TOKEN` | Bitrise personal access token for Android legs whose profile pulls its APK from Bitrise (`apk_source.kind: bitrise`). Read from the environment, else the Keychain item `tpb-ci:bitrise` (`security add-generic-password -s tpb-ci:bitrise -a bitrise -w`). Never written to disk or logs. See [ops/uat/README.md](../ops/uat/README.md#android-legs) | Android legs close `blocked_environment` "needs login" |
| `UAT_TEST_ENV` | The deploy-state environment runners test against, as repos name it, in order (`integ,integ-west`: each repo's first match) | Only repos with a single environment get a build answer; others are `unverifiable` |
| `INTEG_EXPECTED_BUILD_LINES` | Branch lines a build on integ may come from: an image tag without its commit suffix (`dev-1a9251f` is `dev`). Comma separated, globs allowed. Default `dev,develop,main,master,release*,hotfix*` (release builds carry dev's work). A build from another line (a `feature/*` build such as `featureforms-reskin-climb-c78477f`) holds UAT runs (waiting for a build) and Swarm handoffs, and the deploy check warns "not a dev build". A branch of the ticket's own PRs always counts as expected. A tag with no commit suffix is "couldn't confirm", never a wrong build | The default lines |
| `UAT_EVIDENCE_ROOT` | Where each run's evidence and results spool go (`<root>/<TICKET>/run-<id>/`). Default `~/uat-walkthroughs` | — |
| `UAT_RUN_BUDGET_USD` | Alert (never stop) when one leg costs more than this. Default 10 | — |
| `UAT_LEG_WALL_CLOCK_MIN` | Hard stop for one leg: SIGINT, then unreached cases are `dropped_time_cap`. Default 60. The dispatcher starts no run with less than this left in the working window | — |
| `UAT_AUTO_QUEUE` | Queue a UAT run when the watcher sees a ticket enter `AUTO_POST_STATUS` with its own plan live (or, for related tickets the watcher planned together, the group plan it hosts — one run per group, on the host); the dispatcher (`ops/launchd/install-uat-dispatch.sh`) runs it | Off: runs start only by `testplan uat-run` |
| `UAT_DAILY_BUDGET_USD` | Alert (never stop) when runs started today cost more than this in total. Default 30 | — |
| `UAT_BUILD_RECHECK_MIN` / `UAT_BUILD_ALERT_HOURS` / `UAT_BUILD_WAIT_HOURS` | Cases waiting for a deploy: recheck interval (30), alert after (4), open the review with them still waiting after (24) | — |
| `UAT_AUTO_REBUILD_ENABLED` / `UAT_AUTO_REBUILD_MAX_PER_TICKET` / `UAT_AUTO_REBUILD_RECHECK_MIN` / `UAT_AUTO_REBUILD_MAX_AGE_HOURS` | Automatic re-run on build: the watcher re-queues a sweep run that closed with cases Not Run `wrong_build` or still `waiting_for_build` (trigger `auto_rebuild`) once the build check reads `included` for every such case (never on unverified or unverifiable), the ticket is still in testing, no newer run exists and no gap worker recorded on it. At most 2 per ticket, each run's build re-checked at most every 5 min, runs up to 72 h old. Needs `UAT_AUTO_QUEUE` | On with `UAT_AUTO_QUEUE` |
| `UAT_RETEST_REENTRY_ENABLED` / `UAT_RETEST_MAX_PER_TICKET` / `UAT_RETEST_MAX_AGE_DAYS` | Retest on re-entry: the watcher re-queues a watcher run (trigger `sweep`, `auto_rebuild` or `retest_reentry`) that closed as a fail (pass-ticket `fail`, or approved with a `fail-to-*` next step) once, trigger `retest_reentry`, when its ticket left testing and came back to Ready to Test or In Testing after the run closed, the same plan is still live and no newer run exists. The build check reads the ticket's PRs again at the run's first round, so a new fix PR is checked; passes recorded before the re-entry do not count on the new run. One retest per re-entry (`uat_retests`, keyed by the failed run), at most 3 per ticket, runs closed up to 14 days ago. A `uat_retests` row `{state: "held", entry_at}` skips that one re-entry (a person is retesting by hand). Needs `UAT_AUTO_QUEUE` | On with `UAT_AUTO_QUEUE` |
| `RISK_PROFILES_DIR` | Directory of product risk profiles — QA-written user types, fragile features and environment limits, one markdown file per product. See [risk_profile.example.md](risk_profile.example.md) | Plans know only what the ticket, PRs and comments say |

Finding a Jira accountId: it appears in any user object the Jira API returns,
or query `/rest/api/3/user/search?query=<email>` on your instance.

Note that `.env` is read at process start and uvicorn's `--reload` does not
watch it, so restart the backend after changing any of these — a stale process
will serve the old values (including an empty `WORKFLOW_PROJECT_PREFIXES`,
which reads as "the buttons disappeared").

## Feature gates and tuning

Defaults come from [`src/app/config.py`](../src/app/config.py).

| Variable | Default | What it does |
| --- | --- | --- |
| `LLM_MODEL` | `claude-opus-5` | Per-model request quirks are handled in `model_capabilities.py` |
| `CLAUDE_API_TIMEOUT_SECONDS` | `600` | Raise it for parents with many sub-tasks |
| `REQUIRE_SOURCE_GROUNDING` | `true` | Refuse to generate against context the bot could not actually read |
| `CODE_GROUNDING_RECHECK_ENABLED` | `true` | Third-pass critic that searches the repo to confirm or clear warnings |
| `REGRESSION_GROUNDING_CRITIC_ENABLED` | `true` | Grounding pass over the regression checklist |
| `SURFACE_CLASSIFIER_ENABLED` | `false` | Verification-surface anchoring (deliverable classifier + surface critic) |
| `COPY_ONLY_RULE_ENABLED` | `true` | Caps plan size when a diff only changes user-visible strings |
| `JIRA_STORY_POINTS_FIELD` | `customfield_10004` | Which Jira custom field holds story points |
| `FIGMA_TOKEN` | — | Enables design-spec context. On a View/Collab seat Figma allows only ~6-20 file reads a **month** — see below |
| `FIGMA_HEALTHCHECK_FILE_KEY` | — | **Leave unset.** A real key makes every health probe spend one of those monthly file reads. Unset, the probe costs no file-read quota and design-fetch 429s still surface on the health pill |
| `FIGMA_PROBE_MIN_HOURS` | `6` | Minimum hours between Figma health probes (all callers share one answer) |
| `FIGMA_CACHE_TTL_HOURS` | `168` | Hours a cached design is reused with no Figma request; then a Tier 3 `/meta` version check decides whether to re-read |
| `SLACK_USER_TOKEN` | — | Resolves Slack links found in ticket context |
| `MONGODB_DB` | — | Database name; the URI's default database is used when unset |

### Figma quota

Figma's REST rate limits ([docs](https://developers.figma.com/docs/rest-api/rate-limits/),
read 2026-12-11) put `GET /v1/files/:key`, `/v1/files/:key/nodes` and
`/v1/images/:key` in **Tier 1**: "up to 20/month" for View and Collab seats
(Figma's own examples say 6). `/v1/files/:key/meta`, `/components` and `/v1/me`
are Tier 3 (10/min). The docs do not say whether a 404 counts.

So the bot:

- reads only the linked frame (`/nodes?ids=<id>&depth=3`) when the URL has a
  `node-id`, else the file at `depth=2`;
- caches each design in Mongo (`figma_design_cache`, keyed by file key + node
  ids) and reuses it for regenerations and sibling tickets — never caching an
  error;
- after `FIGMA_CACHE_TTL_HOURS`, checks `/meta` (Tier 3) for a new file
  version before spending a Tier 1 read;
- stops calling Figma after a 429 until `Retry-After` passes, and shows that
  on the health pill;
- records on every run whether a design was linked (`figma_linked`), whether
  it reached the prompt (`had_figma`), and if not, why
  (`figma_missing_reason`: `rate_limited`, `no_access`, `no_token`, …).

Queue-watcher settings (`WATCH_*`) are documented with the watcher in
[CLI.md](CLI.md#qa-queue-watcher).

## Secrets management

- Never commit `.env` - it's in `.gitignore`
- Use `.env.example` as a template
- Rotate tokens before making the repository public
- For production, use a secrets manager (AWS Secrets Manager, Vault, etc.)
