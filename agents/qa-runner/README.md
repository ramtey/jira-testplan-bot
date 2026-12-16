# qa-runner agent

The Claude Code agent that runs a ticket's Test Plan Bot plan (iOS simulator,
Playwright, HTTP) and the fixed scripts it is allowed to call. The UAT
dispatcher (`testplan uat-dispatch`) runs it headless; people run it
interactively ("run the tests for KEY-123").

| Path | What |
|---|---|
| `qa-runner.md` | The agent prompt, a template: `{{KEY}}` placeholders hold the team's values |
| `qa-runner.env.example` | Every key, with placeholder values |
| `install.sh` | Renders the prompt into `~/.claude/agents/qa-runner.md` and symlinks `scripts/` into `~/.claude/agents/qa-runner/scripts/` |
| `scripts/` | Plan fetch, gap list and gap marking onto the automatic UAT run (`gap-list.sh`, `mark-gap.sh`), progress marking, sign-in, recording and narration helpers |

## Set up

```bash
mkdir -p ~/.config/jira-testplan-bot
cp agents/qa-runner/qa-runner.env.example ~/.config/jira-testplan-bot/qa-runner.env
chmod 600 ~/.config/jira-testplan-bot/qa-runner.env   # then fill in your values
agents/qa-runner/install.sh
```

The filled-in file never goes in git. Scripts read it at start
(`scripts/qa-runner-env.sh`; a variable already set in the environment wins),
and `install.sh` writes its values into the prompt. After editing the template
or the env file, re-run `install.sh`; `install.sh --check` reports drift.
Never edit the rendered `~/.claude/agents/qa-runner.md`.

## Evidence

Anything the scripts or the `testplan-uat` MCP write as evidence passes
through a redactor (`scripts/redact.cjs`, `src/uat_mcp/redact.py`): signed
URLs (X-Amz-*, signature), Authorization/Bearer tokens, session tokens and
API keys are masked. Screenshots and videos cannot be redacted; keep secrets
off the screen.

`scripts/web-record.sh` never overwrites a file: a rerun into a taken name
writes `<name>-<UTC stamp>.mp4` and prints the path it used. It also reads the
deployed image of the app under test from Grafana before and after each take
(`scripts/deployed-image.sh`, settings in `qa-runner.env`) into
`<out>.mp4.image.json`; a build switch mid-take prints `IMAGE CHANGED MID-RUN`
and exits 6, and an unreadable image says `could not read`, never `unchanged`.
The published UAT video (`uat_video.sources()`) skips a take a rerun
superseded and a take whose build changed.

## Checks

`shellcheck` runs over `agents/**/*.sh` in the pre-push hook and CI, and
`tests/test_qa_runner_scripts.py` pins `fetch-plan.sh`'s exit codes against a
stub bot and `web-record.sh`'s image check against a stub Grafana.
