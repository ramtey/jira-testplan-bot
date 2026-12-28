# CLI and the QA-queue watcher

The CLI provides a fast, terminal-native way to generate test plans without
running the web server — and hosts `testplan watch`, the background sweep that
pre-generates plans for the QA queue.

## Installation

**For teams** (one-liner install):
```bash
curl -sSL https://raw.githubusercontent.com/ramtey/jira-testplan-bot/main/install.sh | bash
```

**Or install directly** (if you have `uv`):
```bash
uv tool install git+https://github.com/ramtey/jira-testplan-bot.git
```

**For local development**:
```bash
git clone https://github.com/ramtey/jira-testplan-bot.git
cd jira-testplan-bot
uv sync
uv run testplan --help
```

**Update later**: `uv tool upgrade testplan`

## Configuration

**Interactive setup** (recommended):
```bash
testplan setup
```

**Import from .env file**:
```bash
testplan config import .env
```

**Or use environment variables** (for CI/CD):
```bash
export JIRA_URL="https://your-company.atlassian.net"
export JIRA_USERNAME="your-email@company.com"
export JIRA_API_TOKEN="your-token"
export ANTHROPIC_API_KEY="sk-ant-api03-..."
export GITHUB_TOKEN="ghp_..."  # optional
export FIGMA_TOKEN="figd_..."  # optional
```

Config is stored at `~/.config/jira-testplan/config.yaml` with environment variable fallback.

## Usage

```bash
# Check API token health
testplan health

# Generate test plan
testplan generate PROJ-123

# Post directly to Jira
testplan generate PROJ-123 --post-to-jira

# Save to file or copy to clipboard
testplan generate PROJ-123 -o plan.md
testplan generate PROJ-123 --copy

# Batch processing
testplan generate PROJ-123 PROJ-124 PROJ-125

# Output formats: markdown (default), jira, json
testplan generate PROJ-123 --format json

# Pre-generate plans for everything sitting in the QA queue
testplan watch --dry-run --once   # show what a sweep would pick up
testplan watch --once             # one sweep, then exit
testplan watch                    # loop on the configured interval
```

## QA-queue watcher

`testplan watch` sweeps the configured Jira projects for tickets in the
queue status (default `Ready to Test`) and pre-generates a test plan for
any that don't have one — plus Bug Lens for Bug tickets. The point is lead
time: the tester opens a ticket whose plan, critic verdicts and analysis
are already waiting, instead of starting a multi-minute Opus run at the
moment they wanted to start testing. Pull-to-Testing already auto-generates,
but only *after* the click, which puts the whole latency on the critical path.

It runs as its own process, never from the API — so it can be restarted
independently and never spends money just because the backend is up.

Every sweep makes real Opus calls with nobody watching, so each guard is
separately configurable (all via env):

| Setting | Default | What it does |
| --- | --- | --- |
| `WATCH_PROJECTS` | falls back to `WORKFLOW_PROJECT_PREFIXES` | Projects to sweep |
| `WATCH_STATUS` | `Ready to Test` | The status that means "in the QA queue" |
| `WATCH_INTERVAL_SECONDS` | `300` | Seconds between sweeps |
| `WATCH_MAX_PER_CYCLE` | `5` | Cap on plans per sweep — bounds a surprise when a sprint's worth of tickets moves at once |
| `WATCH_REQUIRE_MERGED_PR` | `true` | Require at least one **merged** PR. Merge state, not just existence — a plan written against an open PR describes code that is still changing, and the watcher never regenerates, so that plan would outlive the code it came from |
| `WATCH_RETRY_COOLDOWN_HOURS` | `6` | Don't re-attempt a ticket attempted this recently, so one that fails every cycle doesn't burn a call every interval |
| `WATCH_TRANSIENT_RETRY_MINUTES` | `15` | A database failure (plan generated but not saved, Mongo unreachable) retries after this many minutes instead of the full cooldown. 0 = full cooldown |
| `WATCH_TRANSIENT_MAX_RETRIES` | `2` | Short-backoff retries allowed inside one cooldown window; after that the full cooldown applies |
| `WATCH_GROUP_RELATED` | `true` | Plan related tickets together: one multi-ticket plan, one Jira post, one UAT run (see below) |
| `WATCH_GROUP_SIGNALS` | `shared_pr,shared_branch,issue_link,parent_child` | What makes two queued tickets related. Epic membership and overlapping files are deliberately not signals |
| `WATCH_GROUP_MAX_TICKETS` | `6` | A related component bigger than this is not merged; each ticket is planned alone |
| `WATCH_GROUP_WAIT_MINUTES` | `60` | How long a ticket waits after entering the queue for an unplanned sibling its merged PR names (title or branch) that hasn't reached the queue yet. `0` never waits |

**What the tester sees.** Opening a watcher-prepared ticket loads the stored
plan as the live plan, and a stored Bug Lens analysis with it. Pull-to-Testing
still auto-generates only when no run exists, so it correctly reuses the
watcher's plan rather than paying twice — and now *shows* it, instead of
leaving a collapsed history banner where the plan used to appear. The banner
keeps its real job: older versions.

**Related tickets get one plan, whatever epic they sit under.** Before
generating, the sweep groups the queue's unplanned tickets that share a PR,
a (non-default) source branch, a Jira issue link of any type, or a non-epic
parent, and writes one multi-ticket plan per group
(`src/app/services/related_tickets.py`). The epic is not a signal: related
work routinely spans epics, and one epic holds plenty of unrelated tickets.
The plan is recorded with the watcher trigger and a host ticket (the
existing batch host rules), which is what lets auto-post put it on the host
with a pointer on every other member, and lets `UAT_AUTO_QUEUE` queue a
single run on the host (members get `covered_by_group`, not a run of their
own). A batch a person puts together in the UI keeps the old behaviour: it
is not auto-posted and gets no unattended run. A group counts once against
`WATCH_MAX_PER_CYCLE`. Only tickets with no plan yet are grouped — a ticket
already planned is never regenerated into a group, so a related ticket that
reaches the queue after its sibling was planned is planned alone unless the
wait above caught it.

**Held tickets are always skipped**, whatever the hold reason. A hold is a
human saying the ticket isn't ready to be worked on, and `code-review`
literally means the PR is still in review — a plan written then describes
code that will change, and never-regenerate would make it permanent.
Skipping costs nothing: the ticket stays in the watch status, so the sweep
after the hold clears still writes the plan before the tester opens it.

A ticket that already has a stored plan is never regenerated — regeneration
stays a human decision. Checks run cheapest-first: the DB dedupe is free,
the Jira fetch costs a few hundred ms, and only what survives both reaches
the LLM. `--dry-run` runs every guard and stops short of generating, so the
skips it reports are the ones a real sweep would produce.

Two watchers can run at once. Before generating, a sweep takes an expiring
Mongo lease per ticket (`watcher_plan_claims`, 65 min; the work itself is
capped at 60) and repeats the DB dedupe under it, so the second watcher skips
the ticket as `plan_in_progress`, or `already_has_plan` once the first has
saved. A failed generation leaves the lease ownerless as a retry deadline
(`WATCH_RETRY_COOLDOWN_HOURS`, or `WATCH_TRANSIENT_RETRY_MINUTES` when the
failure was the database's, not the ticket's); a crashed worker's lease is reclaimed when
it expires. Auto-posting and UAT queueing take their own leases around their
writes, and Bug Lens dispatch is a one-time claim on `jira_tickets`.
Proved with two OS processes sweeping the same five tickets against one
mongod: each ticket planned exactly once (`tests/test_watcher_claims.py` runs
the same race in-process; set `WATCHER_TEST_MONGO_PORT` to use a real mongod).

#### Running it unattended (macOS)

A sweep is only useful if it happens without you. `ops/launchd/` installs the
watcher as a user LaunchAgent that runs one sweep every 5 minutes:

```bash
./ops/launchd/install.sh     # load it (idempotent — re-run after editing the template)
./ops/launchd/uninstall.sh   # stop and remove it
tail -f ~/Library/Logs/jira-testplan-watch.log
```

Each launch runs `testplan watch --once --quiet` rather than the CLI's own
loop, so nothing stays resident and launchd restarts a crashed sweep for free.
A shorter interval buys nothing: plans are never regenerated and a retry
cooldown applies, so cost tracks tickets entering the queue, not how often we
look.

Two limits worth knowing. `StartInterval` does not fire while the Mac is
asleep — launchd runs a single catch-up sweep on wake — so this is a
convenience, not infrastructure. And the sweep needs `MONGODB_URI`, which
settings read from `.env` relative to the working directory; that is why the
runner `cd`s into the repo before anything else.

## Escaped bugs per ticket

`testplan escaped-bugs` answers, for every ticket that left QA since a date:
which bugs filed afterwards trace back to it, whether its test plan had a case
that should have caught each one, and how long after sign-off (and where) each
was found. It reads Jira (and, within a call budget, GitHub) read-only, writes
a Markdown report, and stores the run in Mongo so the next run can be compared
with it.

```bash
testplan escaped-bugs --since 2026-10-01 --project SK --out ~/reports/
testplan escaped-bugs --since 2026-10-01 --no-model --no-github --no-save   # quick, nothing stored
```

- **Sign-off** is a move from `ESCAPED_BUG_QA_STATUSES` (default `In Testing`)
  to `ESCAPED_BUG_SIGNOFF_STATUSES` (Ready for UAT, Ready for Release, Done, …).
  A bug filed before the ticket's first sign-off is not an escape.
- **Links** carry a confidence and a reason. High: a "caused by" link, or the
  bug saying the ticket caused it, or a person's link agreeing with Bug Lens.
  Medium: a "relates to" link, the bug naming the ticket or saying it was found
  while testing it, or Bug Lens blaming a PR tagged with the ticket. Low
  ("possible", not counted): a bare mention in a comment, or the bug's fix PR
  changing the same files as the ticket's PR. A denial next to the key ("not
  caused by it", "already there before SK-…") rules the link out.
- **Plan coverage** matches the bug against the ticket's live plan by text;
  `ESCAPED_BUG_MATCH_MODEL` (Haiku) decides only when text can't. A failed
  model call is "undecided", never a gap.
- **Handoff tickets are excluded.** A QA or design-review handoff (e.g. "Agent
  Calculator web reskin: integration QA and design review handoff") is not an
  escape source: bugs found in it are QA catches. A ticket is a handoff when its
  key is in `ESCAPED_BUG_EXCLUDE_KEYS`, it carries a label in
  `ESCAPED_BUG_HANDOFF_LABELS` (default `qa-handoff`, `design-review`), or its
  summary contains a phrase in `ESCAPED_BUG_HANDOFF_KEYWORDS` (default "qa
  handoff", "design review handoff", "integration qa"; a bare "handoff" is not
  one). Set them as JSON lists in `.env`. Excluded tickets leave the signed-off
  count and every headline number; their bugs are not moved to other tickets
  unless a bug has its own confident link to one. The report lists them under
  "Excluded handoff tickets" with the reason and the bugs set aside.
- `ESCAPED_BUG_TEXT_FIELDS` adds team-specific bug fields (a bug-template
  rich-text field) to the bug text.

**Weekly run.** `ops/launchd/install-escaped-bugs.sh` loads the
`com.jira-testplan-bot.escaped-bugs` agent, which starts
`escaped-bugs-weekly.sh` every hour. The script runs `escaped-bugs --weekly`
only on a weekday between 08:00 and 17:59, and the CLI does nothing if a run of
the same project and window start was already saved this ISO week (read from
`escaped_bug_runs`, not a file). A fixed window keeps the weekly points
comparable. Settings live in `~/.config/jira-testplan-bot/escaped-bugs.env`
(`ESCAPED_BUGS_PROJECT`, `ESCAPED_BUGS_SINCE`, `ESCAPED_BUGS_OUT`); without it
the agent exits quietly. Each run saves a new run and a report named after its
run id. A run whose headline numbers missed inputs (Jira returned no signed-off
tickets, the changelog, Bug Lens analyses or created dates were unreadable, or
GitHub reads were skipped) is **not saved**: the script logs `ERROR`, notifies
at most once a day, and retries the next hour. Log:
`~/Library/Logs/jira-testplan-escaped-bugs.log`. Remove with
`ops/launchd/uninstall-escaped-bugs.sh`.

The same data is served at `GET /escaped-bugs/runs`, `/escaped-bugs/runs/latest`,
`/escaped-bugs/runs/{id}/report.md` and `/escaped-bugs/tickets/{key}`;
`POST /escaped-bugs/runs` starts a run in the background.

## Monthly quality scorecard

`testplan quality-scorecard` writes one report with four sections, each
bucketed by Pacific calendar month so trends show:

1. **Escaped defects**: from the newest saved `escaped-bugs` run (same handoff
   exclusions), plus bugs filed and resolved per month (read-only JQL).
2. **QA bounce / fail-back**: tickets entering testing vs bounced back (JQL),
   repeat bouncers (changelog), sign-offs recorded on UAT runs, run outcomes,
   top repos.
3. **UAT automation and shared-env friction**: plans, runs, case pass vs Not
   Run, the share of Not Run caused by shared env / test data (the SK-3503
   classifier), hands-off runs, and run cycle time.
4. **CI / smoke stability**: GitHub Actions runs of the configured smoke
   workflows (pass rate, failures, passed on re-run).

```bash
testplan quality-scorecard                                  # last 3 months, Markdown on stdout
testplan quality-scorecard --since 2026-10-01 --until 2026-12-28 --format json --out card.json
testplan quality-scorecard --no-jira --no-github            # local Mongo only
testplan quality-scorecard --workflow "acme/web:smoke.yml" --workflow "acme/app:daily.yml|dispatch only"
```

Every number comes from stored or queried records. A percentage shows its
numerator and denominator, a zero denominator prints `n/a (0/0)`, and a month
the source cannot speak for (before its first record, after the saved run,
source skipped or unreachable) prints `n/a` with a footnote. GitHub is read
only when the shared token has at least `--min-github-remaining` core calls
left (default 500); a run costs about one call per workflow per 100 runs.
Set default workflows with `QUALITY_SCORECARD_WORKFLOWS` (JSON list).

## Continuous integration

[`.github/workflows/ci.yml`](../.github/workflows/ci.yml) runs on every push to
`main` and every pull request. It runs `pytest` for the backend and `npm test`,
`npm run lint`, and `npm run build` for the frontend.

The suite uses fixture data and needs **no repository secrets**. Repository
tests exercise the query layer with in-memory Mongo (`mongomock-motor`).
Use the [pre-push hook](../README.md#check-pushes-to-main-locally) to run the
backend and frontend tests against the outgoing commit before GitHub runs CI.

`pyproject.toml` pins `testpaths = ["tests"]`. Without it a bare `pytest`
walks `src/` and tries to import `test_plan_progress` and
`test_plan_generator` — domain modules about test *plans*, not tests — as test
modules, which aborts collection before a single test runs.

## CLI in CI/CD

The CLI supports environment variables for automation. Example GitHub Actions workflow:

```yaml
- name: Generate test plan
  run: testplan generate $TICKET --post-to-jira
  env:
    JIRA_URL: ${{ secrets.JIRA_URL }}
    JIRA_USERNAME: ${{ secrets.JIRA_USERNAME }}
    JIRA_API_TOKEN: ${{ secrets.JIRA_API_TOKEN }}
    ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
```
