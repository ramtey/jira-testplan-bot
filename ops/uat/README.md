# Unattended UAT runner: permissions

Design: [docs/design/uat-loop.md](../../docs/design/uat-loop.md).

Start a run with:

```sh
testplan uat-run PROJ-123            # every leg
testplan uat-run PROJ-123 --route-only   # pin the plan, check builds, route cases; launch nothing
testplan uat-run PROJ-123 --run 42   # resume: replay spooled results, close or launch legs
testplan uat-run PROJ-123 --repost 42   # approved run: re-make the video, edit its comment in place
```

Unattended (P4): with `UAT_AUTO_QUEUE=true` the watcher sweep queues a run for
each ticket that enters `AUTO_POST_STATUS` with its own plan live (one run per
plan version), and the dispatcher runs it:

```sh
testplan uat-dispatch --once            # one tick: claim a due run, run its legs, alert
ops/launchd/install-uat-dispatch.sh     # a tick every 5 minutes inside WATCH_ACTIVE_DAYS/HOURS
```

A tick recovers runs whose dispatcher died (lease expired), cancels runs whose
ticket moved or whose plan changed, starts nothing that cannot finish before
the window closes, boots the profile's simulator, and runs one round. Cases
waiting for a deploy are rechecked every `UAT_BUILD_RECHECK_MIN` and run when
it lands; cases a dead runner left are retried once. Desktop alerts: run ready
for review, waiting on a deploy longer than `UAT_BUILD_ALERT_HOURS`, run
interrupted, budgets (per run and per day; alerts only). The header pill reads
`/health/uat`.

The backend pins the run to the ticket's live plan, answers the build question
for each repo the ticket changed, and routes every case to a **runner profile**
(`UAT_RUNNER_PROFILES_FILE`, see `runner-profiles.example.json`) or records why
none can run it. For each leg the command then starts that profile's agent
headless with its allowlist and nothing else:

```sh
claude -p "<run prompt>" --agent <profile.agent> \
  --permission-mode dontAsk --permission-prompts none \
  --settings <profile.settings> \
  --mcp-config <evidence>/mcp-<leg>.json --allowedTools mcp__testplan-uat \
  --output-format stream-json --verbose < /dev/null
```

in the profile's `cwd`: MCP servers configured per project only load when the
run starts inside that project.

`dontAsk` + `--permission-prompts none` means any tool call not allowed is
**denied, never prompted**, and listed in the JSON result's
`permission_denials`. Nothing is bypassed. The runner has no tracker write
access at all: results go to the bot through the `testplan-uat` MCP server
(`testplan-uat-mcp`, bound by its environment to one run and leg), and the bot
posts after a human approves.

The `testplan-uat` tools: `get_uat_run` (the leg's cases, builds, results so
far), `record_case_result`, `should_continue`, `finish_run` (lists cases still
owed), and `http_request` (only to the profile's `http_allowed_hosts`; request
and response saved under the evidence directory with secrets redacted), and on
a leg whose profile names `context.simulator_udid`, `sim_settings` (Dynamic
Type, Increase Contrast, light/dark on that simulator only, read back; the
command restores large / disabled / light before and after the leg).

### Runs on another environment (`--env`, profile `envs`)

A run tests `UAT_TEST_ENV` (integ) unless it names its own environment:
`testplan uat-run PROJ-123 --env staging` (or `"test_env"` on `POST /uat-runs`).
Its build answers are then read from that environment's deployment
(`staging-west` before `integ-west`), the integ branch-line check is skipped,
and integ waits are not recorded. Each leg runs its profile with the matching
`envs` override applied: its keys replace the profile's, except `context`, which
is merged. A key matches the run's environment by name, else by family
(`staging` matches `staging-west`). A run on another family whose profile has no
override is closed `blocked_environment` before any runner starts: the profile's
own hosts belong to the default environment. See `read-only-api` in
`runner-profiles.example.json`.

### Android legs

A profile whose context names `android_avd` is an Android leg (example in
`runner-profiles.example.json`). Before the leg the command boots that AVD on
`android_port` (default 5584, serial `emulator-<port>`) with no window, pulls
the build from `apk_source` and installs it; after the leg it shuts that
emulator down (`android_keep_running: true` keeps it). It only ever talks to
the emulator on its own port, and only after `adb emu avd name` says it is the
profile's AVD: another AVD on the port closes the leg `blocked_environment`
and is left alone. Make the AVD once, e.g.
`avdmanager create avd -n tpb_runner_android -k "system-images;android-36;google_apis;arm64-v8a" -d pixel_8`.

`apk_source` is `{"kind": "bitrise", "app_slug", "workflow", "branch"}` (the
newest successful build; it must contain the ticket's merge commit, else the
cases wait for a build) or `{"kind": "file", "path"}` (a fixed APK, its build
unverified). Bitrise needs a personal access token once:
`security add-generic-password -s tpb-ci:bitrise -a bitrise -w` (it prompts),
or `BITRISE_API_TOKEN`. Without it the leg closes `blocked_environment`
"needs login". APKs are cached in `~/Library/Caches/jira-testplan-bot/apk`.

The runner drives the app with the `testplan-uat` server's `android_*` tools
(`android_describe`, `android_tap`, `android_type`, `android_swipe`,
`android_key`, `android_app`, `android_screenshot`, `android_settings`,
`android_record`), bound to that emulator through `UAT_ANDROID_SERIAL`; it has
no adb and no iOS simulator server. `testplan uat-android-check <profile>
[--apk PATH] [--sign-in]` runs the same boot, install, launch and screenshot with no run.

**Sign-in (n45).** A login `{"label": ..., "surface": "android", "vault": {"env",
"mount", "path", "user_key", "password_key"}}` makes the preflight sign in fresh
after the install: `android-signin.sh` reads the credentials with
`vault-safe.sh exec` (an expired token is exit 6, never a browser login) and
pipes them to `src/uat_mcp/android_signin.py`, which clears the app's and every
browser's data, taps Login and Continue on the app's own screen, then types the
username and the password blind into Okta's Custom Tab (`adb shell` stdin, Enter
after each), and clears the browsers again. While a browser or sign-in page is in
front nothing reads the UI tree, screenshots or records (Android Chrome exposes
typed passwords in its accessibility tree): the state comes from `dumpsys
activity`, and the runner's `android_describe`/`screenshot`/`record` refuse too.
One password submission per run, and none for an hour after a failure (exit 6,
credentials unavailable, reached no Okta, so it is not held). Before the emulator
boots or the build is pulled, the leg checks the Vault token (`vault-safe.sh <env>
check` at `QA_RUNNER_VAULT_SAFE`, else `vault token lookup`): an expired or missing
login closes the leg `vault_expired` ("Vault npe login expired: run the Vault
login, then re-run"); Vault unreachable stays `blocked_environment`, worded as
Vault, not as a sign-in failure. A sign-in that still ends unreachable (exit 4)
asks `vault-safe.sh <env> check` again (`UAT_VAULT_RECHECK_TIMEOUT_S`, default
15 s): exit 3 or 5 reports "Vault npe expired, <owner> must log in"
(`UAT_VAULT_OWNER`), still `blocked_environment`; exit 0 keeps the sign-in
message; no script, a timeout or any other exit keeps it and adds "Vault npe
state unknown". Optional
context: `android_home_markers` (texts the signed-in home shows),
`android_signed_out_markers`, `android_main_activity`, `android_login_text`,
`android_continue_text`. The runner settings must also deny `Bash(vault:*)` and
`Read(~/.vault-token)`. `testplan uat-preflight <profile> [--sign-in]` probes or
signs in on the profile's own emulator, booting it and shutting it down.

### Mobile apps in a monorepo (`mobile_build`)

A repo that ships a web app *and* a mobile app (agent-calculator: web images on
integ, an Expo app on the simulator) gets its repo build answer from the web
deploy. That answer says nothing about the app on the device (SK-3274 run 247:
web 03e2983 had the fix, the simulator app was built at 3327c45, 7 false
failures). So a mobile case on such a repo takes its build answer from the
profile's `mobile_build` (`src/app/mobile_build.py`):

```json
"mobile_build": {"kind": "simulator_app", "app_dir": "apps/expo",
                 "bundle_id": "com.example.app",
                 "rebuild_hint": "~/scripts/refresh-sim-app.sh <udid>"}
```

`rebuild_hint` is printed as-is in the `wrong_build` fix line (plus the fix
commits it needs), so make it one command a person or agent can run. Ours is a
refresh script that clones main into a temp dir, prebuilds with only the
`EXPO_PUBLIC_*` keys from a pinned env file and `EXUpdatesEnabled=false`, builds
Release (embedded Hermes bundle, no Metro), saves `PilotDev-<sha7>-release.app`,
refuses to install while a UAT run is active, then re-reads the simulator with
`read_simulator_app` to confirm the commit. A hand-run recipe in the hint took
~20 minutes a refresh and once shipped `EXUpdatesEnabled=true` (3327c45).

`simulator_app` reads the app installed on the leg's simulator
(`context.simulator_udid`): its commit from the `.app` name
(`PilotDev-<sha>-release.app`) or an Info.plist `commit_key`, and refuses to
vouch for it when its expo-updates database holds an OTA or dev-server bundle.
GitHub compare decides whether that commit contains every merged fix commit.
`local_checkout` (`"path": "/abs/checkout"`, default the profile `cwd`) is for a
dev client fed by Metro: `git merge-base --is-ancestor` on the checkout's HEAD.
Read-only: the check never fetches, builds or installs.

Anything but "contains the fix" is Not Run `wrong_build` before the runner
starts, with what was read and what a person does about it. A monorepo whose
change touches a mobile directory (`expo`, `mobile`, `ios`, `android`,
`react-native`) and has no `mobile_build` is held the same way. Web cases keep
the web deploy's answer; native app repos (platform ios/android) are unchanged.

Every result is written to `<evidence>/results.jsonl` before it is sent; if the
backend is down the tool answers `spooled`, and `finish_run` and the command
replay it. The backend dedupes on the result's `client_id`.

There is deliberately no `--max-budget-usd`: that flag stops the run, and dollar
budgets here only alert (`UAT_RUN_BUDGET_USD`). The wall-clock cap
(`UAT_LEG_WALL_CLOCK_MIN`) is the only thing that stops a leg: SIGINT first so
a recording can finalize, then unreached cases are `dropped_time_cap`.

## Moving the runner to another machine (Mac mini, server)

Everything machine-specific is local configuration. On the new machine:

1. **Runner profiles and allowlist**: copy `~/.config/jira-testplan-bot/` and
   fix the absolute paths inside (cwd, scripts dir, simulator UDIDs).
2. **Simulators / browsers**: boot the devices the profiles name; re-save the
   web Okta session (it expires in about 8 hours).
3. **Walkthrough video**: `brew install ffmpeg`. Then either sign Google Drive
   for desktop in (ideally a bot account) and set `UAT_VIDEO_HOST=drive_folder`
   and `UAT_VIDEO_DRIVE_DIR` to a folder shared with the team, or set
   `UAT_VIDEO_HOST=jira`. A server with no desktop needs a new host (Drive API
   with a service account, or the hosted hub); see "Walkthrough video hosting"
   in the design doc.
4. **Launchd jobs**: re-run `ops/launchd/install-*.sh`; the dispatcher needs
   the backend on port 8000.
5. **Identity**: `QA_ACTOR_EMAIL` and the Jira/GitHub tokens in `.env` are a
   person's; a shared machine should use the bot's own.

## Making the local settings file

Copy `runner-settings.template.json` to
`~/.config/jira-testplan-bot/uat-runner-settings.json` and replace:

| Placeholder | Value |
|---|---|
| `__EVIDENCE_ROOT__` | Absolute path of the evidence directory, e.g. `/Users/you/uat-walkthroughs`. The rule becomes `Edit(//Users/you/uat-walkthroughs/**)`; the double slash is what makes it absolute. |
| `__RUNNER_SCRIPTS__` | Absolute path of the runner agent's `scripts/` directory, e.g. `~/.claude/agents/qa-runner/scripts` (`agents/qa-runner/install.sh` links it to this repo's `agents/qa-runner/scripts/`). |

Add the MCP server names your team uses if they differ from `ios-simulator`
and `playwright`, and any app-specific commands you are willing to run
unattended (a unit-test task, a session-refresh task). Keep each as a fixed
prefix, never a bare interpreter (`node`, `python3`, `ffmpeg`), because a bare
interpreter can write anywhere and would undo the `Edit` scoping.

## Runner logins

A profile can name the logins its runner needs, so a lost session is
recovered before a leg instead of failing every case:

```json
"logins": [{"label": "forms-integ", "surface": "ios"}]
```

`surface` is `ios` (needs `context.simulator_udid`, optional
`context.app_bundle_id`) or `web` (needs `context.web_base_url`). Each label is
a login Keychain item `tpb-uat:<label>`, holding the email as the account and
the password as the secret; Vault stays the source of record.

* **Loading.** `keychain-load.sh <label> <mount> <path> <EMAIL_KEY>
  <PASSWORD_KEY>` (in the runner's `scripts/`) copies one login from Vault with
  the password on stdin only; `--check` compares the Vault and Keychain hashes.
  It needs a live Vault token and never logs in. The Keychain does not move
  with `~/.config`: redo this on a new machine.
* **Preflight.** Before a leg, the dispatcher runs `sim-signin.sh <udid> <label>
  --probe` / `web-signin.sh <label> --base-url <url> --probe`. When the session
  is gone it runs the same script without `--probe`, once; after a failed
  attempt it waits an hour per login and surface (Okta locks accounts after
  repeated failures; attempts are in `sessions/signin-attempts.json`). A
  failure closes the leg `blocked_environment` with `needs sign-in as <label>
  (<surface>): <reason>`. Exit codes: 2 challenge (MFA), 3 rejected, 4
  unreachable, 5 needs sign-in, 6 Keychain item missing or locked.
* **Web sessions** live in `~/.config/jira-testplan-bot/sessions/<label>.json`
  (mode 600). A leg with a web login gets its own Playwright MCP server,
  `uat-browser` (`--isolated --storage-state` on that file), the shared
  `playwright` server is disallowed for the leg, and `UAT_WEB_STORAGE_STATE`
  points `web-record.sh` at the same file. Sign-in itself records no video,
  trace or screenshot.
* **The runner never sees a password.** A profile with logins is refused
  unless its settings deny `Bash(security:*)`, `Bash(/usr/bin/security:*)` and
  `Read(~/Library/Keychains/**)`, and allow no broad `Bash`, no `security`
  rule and none of the sign-in scripts (the dispatcher runs them, not the
  runner). The template also denies reading the session files.
* **iOS sign-in** types into the Okta sheet with idb: screen reads and taps
  through the CLI, the password through idb's Python client in-process, so it
  never appears in a process's arguments. It never boots, erases or installs.

## Rule behaviour (measured)

* `Edit(//abs/path/**)` scopes the Write tool too; `Write(...)` path rules did
  not match.
* `mcp__<server>` allows a whole server; a `deny` entry for one of its tools
  removes that tool from the session.
* Bash is checked part by part: `a && b` runs only if every part is allowed or
  read-only. Read-only commands (`cat`, `date`, `ls`) need no entry.
* Subagents the runner spawns inherit the same allowlist.
* Redirect stdin (`< /dev/null`) or the process waits 3 s for it.

## Walkthroughs outside an approved run

* **Pass-to-UAT publishes a local walkthrough.** With no video link given and
  no Loom on the walkthrough card, pass-to-UAT looks for the ticket's newest
  `*walkthrough*narrated*.mp4` (not a bug video, changed in the last 14 days)
  in `~/uat-walkthroughs/sk<number>` and its `run-*` folders. Finding one
  clears the walkthrough gate; the video is published like an approved run's
  (`UAT_VIDEO_HOST`) and the pass comment carries the Drive link or names the
  attachment.
* **Moves made straight in Jira.** Every 30 minutes the dispatcher calls
  `POST /uat-dispatch/walkthrough-audit`: tickets in Ready for UAT whose plan
  needs a walkthrough (the gate's rule) and that have no video link, video
  attachment or `No walkthrough video:` line since they moved. One desktop
  alert per ticket per move, and the header pill names them. Jira is only read.

## Known gaps (to be closed before unattended runs)

* ~~**Web walkthrough recording.**~~ Closed 2026-11-30: `web-record.sh
  <steps.json> <out.mp4>` runs the fixed driver `web-record.cjs` (Playwright
  `recordVideo`, stored session from `UAT_WEB_STORAGE_STATE`, hosts limited
  by `UAT_WEB_ALLOWED_HOSTS`, visible pointer) and writes the normalized mp4
  plus a `.timing.json`. The runner writes only the steps; `node` stays off
  the allowlist.
* **Recording control.** Stopping a simulator recording needs `kill -INT
  <pid>`, which is not safe to allowlist; `sim-record.sh start|stop` owns the
  pid instead. Video normalizing, contact sheets and loudness checks go through
  `video-tools.sh` for the same reason (a bare `ffmpeg` can overwrite any file).
* ~~**Build check.**~~ Closed: the bot answers it per repo at run start
  (`deploy_state` with `UAT_TEST_ENV`), and cases whose build is not in are
  never handed to the runner. Repos with no deploy source are `unverified`:
  the runner's UI gate is the only check.
* ~~**Bot reads.**~~ Closed: `get_uat_run` carries the cases, builds and video
  chapters.
* **Request-level cases**: `http_request` closes the host allowlist and the
  transcript. Named token profiles are still open: a case that needs a bearer
  token the runner cannot obtain is `needs_client_token`.
* **Server-side observations** (headers a service sends upstream, traces) are
  `not_automatable` for a runner; they stay with a person.
* **Device and session preflight.** A booted simulator and a fresh web session
  are preconditions the dispatcher checks before claiming a run; the agent
  does not boot devices or log in.
