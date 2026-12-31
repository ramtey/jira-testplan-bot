from typing import Literal
from unicodedata import category

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .model_capabilities import DEFAULT_CLAUDE_MODEL


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"

    @field_validator("log_level", mode="before")
    @classmethod
    def _normalize_log_level(cls, value: str) -> str:
        return value.strip().upper()

    # Jira
    jira_url: str = ""
    jira_username: str = ""
    jira_api_token: str = ""
    human_tested_label: str = "human-tested"
    # Optional prefill for the sign-off form's "Tested by" field. Never a default
    # author: the note names whoever checks the box.
    human_tested_by: str = ""
    frontend_origins: list[str] = ["http://localhost:5173", "http://127.0.0.1:5173"]
    # Story Points custom field id. Many Jira instances expose it as
    # customfield_10004; others (esp. newer Jira Cloud) use customfield_10016.
    # Check /rest/api/3/field on your instance and override via env.
    jira_story_points_field: str = "customfield_10004"

    # Every consumer builds URLs as f"{jira_url}/...", so a trailing slash in
    # .env would yield "//browse/KEY" in the copied ticket link.
    @field_validator("jira_url")
    @classmethod
    def _strip_trailing_slash(cls, v: str) -> str:
        return v.strip().rstrip("/")

    # LLM configuration
    llm_provider: str = "claude"  # "claude" (recommended) or "ollama"
    # Claude default lives in model_capabilities.py alongside the per-model
    # request quirks it has to move with. Override for Ollama (llama3.1,
    # qwen2.5, ...) or to pin an older Claude.
    llm_model: str = DEFAULT_CLAUDE_MODEL
    anthropic_api_key: str | None = None  # For Claude API (required when using Claude)
    ollama_base_url: str = "http://localhost:11434"  # Ollama server URL (only needed if using Ollama)
    # Read timeout (seconds) for Claude test-plan generation. Large parents
    # (e.g. an Epic + many subtasks) push the prompt big enough that Opus can
    # spend several minutes producing 16k output tokens; 120s would surface as
    # "Claude API request timed out" mid-generation.
    claude_api_timeout_seconds: float = 600.0
    # Fast mode: the same model writing output up to ~2.5x faster, at premium
    # pricing. On for every Claude call the model supports; a 429 on fast
    # mode's separate rate limit drops that call back to standard speed.
    claude_fast_mode: bool = True

    # GitHub (for PR diff fetching - Phase 3a)
    github_token: str | None = None  # GitHub personal access token (optional - enables PR diff fetching)

    # Third-pass critic that re-checks AC-grounding warnings against the linked
    # repo's actual source. When True and a github_token is available, an
    # AC-critic warning whose behaviour is present in code gets downgraded from
    # WARN to INFO so QA doesn't chase a false positive. Set to False to skip
    # the extra GitHub search + LLM round-trip (~2s + ~1s per flagged case).
    code_grounding_recheck_enabled: bool = True

    # Post-generation critic that checks the UI controls named in
    # regression-checklist lines against the linked repo's source, and
    # narrows any line naming a control that isn't there. The other four
    # critics all skip that section, so before this existed a checklist line
    # was the only content in a plan nothing verified: SK-2342 shipped a
    # "Text" share option the sheet never built and a seek control the
    # preview player never had, and both were marked PASS because the runner
    # silently reinterpreted them. Costs one GitHub search per
    # control-naming line plus one LLM round-trip per plan. The pass can only
    # narrow a line's wording, never drop a line, so turning it off can't
    # change a plan's shape — only leave the phantom controls in.
    regression_grounding_critic_enabled: bool = True

    # Refuse to write a plan for a ticket with no merged and no open pull
    # request. A ten-case plan of speculation is worse than no plan, because
    # it looks authoritative: SK-2609 shipped ten cases against a
    # three-option control the product never had, and four of them could not
    # pass as written. Turn this off only if your tickets routinely carry
    # implementation the bot cannot see (no Jira-GitHub integration, no PR
    # links in the text) — the result is the pre-2026-09 behaviour.
    require_source_grounding: bool = True

    # Pre-plan deliverable classifier + post-plan surface-mismatch critic.
    # Adds one LLM round-trip BEFORE plan generation to name what the ticket
    # actually changes and where a tester observes that change, then a second
    # round-trip AFTER generation to badge cases that don't touch that surface.
    # Off by default while the prototype is validated against SK-2546-shape
    # tickets (asset uploads, config flips, doc changes where the current
    # planner defaults to "compare against the running app").
    surface_classifier_enabled: bool = False

    # Copy-only plan-shape rule. When a single ticket's diff reads as
    # user-visible strings (plus the constants that select between them and
    # their tests), the generator prompt gains a block that makes the model
    # classify the diff and, if it agrees, cap the manual checklist at
    # (distinct copy variants) + 4. Costs no extra LLM call: it is prompt
    # text plus a deterministic diff scan. Turn it off to get the pre-rule
    # behaviour, where a six-sentence copy change could ship thirty cases —
    # one per route to the same dialog, one per retired string, and a tail of
    # persistence checks the PR's own component tests already covered.
    copy_only_rule_enabled: bool = True

    # One case per action: a case that walks through several actions of one
    # compound AC ("add, edit, or delete") is split by one model call before
    # the critics (src/app/compound_ac_split.py). Off = report only, in
    # ac_coverage's collapsed_actions.
    compound_ac_split_enabled: bool = True

    # Bug Lens repo hints: maps a regex pattern (matched against summary + description + comments)
    # to one or more "owner/repo" strings to search when the ticket has no explicit GitHub links.
    # Set via env as JSON, e.g. BUG_LENS_REPO_HINTS='{"title.?rep|folders": ["acme/mobile-app"]}'
    bug_lens_repo_hints: dict[str, list[str]] = {}

    # Directory of product risk profiles (markdown + YAML front matter), one
    # per product. A matched profile is handed to the generator as QA-written
    # product knowledge — user types, fragile features, environment limits.
    # Unset means no profiles. Keep the directory outside the repo; see
    # src/app/risk_profiles.py and docs/risk_profile.example.md.
    risk_profiles_dir: str | None = None

    # Show the generator each changed source file in full, as it stands at the
    # PR's head commit, beside its diff. A diff hunk alone hides the rest of the
    # handler — the status codes, the guards that run first, the menu items the
    # hunk did not touch — and the plan then hedges every expected result as
    # "unverified". On SK-2687 this raised a 32-fact rubric score from ~16 to
    # ~22 at roughly 6x the prompt size. Off until the replay eval confirms it.
    full_file_grounding: bool = False
    # Characters of full-file text per ticket, shared across its PRs.
    full_file_budget_chars: int = 240_000

    # Where each test environment's build is recorded, per code repo, so a plan
    # can say which environment runs which PR. JSON, e.g.
    # DEPLOY_STATE_SOURCES='{"acme/web": {"integ": "acme/deploys/web/integ/values.yaml"}}'
    # Empty means not checked. See src/app/deploy_state.py.
    deploy_state_sources: dict[str, dict[str, str]] = {}
    # Repos ("owner/name") whose code moved to another repo, so a merged PR's
    # commit in the old repo is compared against builds of the new one (n60).
    # A renamed or transferred repo needs no entry: GitHub redirects it and
    # commit ids are kept. An import that rewrote history (a monorepo move)
    # names the old-to-new commit map, a TSV of "old<TAB>new" lines at a path
    # in the new repo's default branch. JSON, e.g.
    # REPO_MOVES='{"acme/web-api": {"repo": "acme/mono", "commit_map": "docs/commit-maps/web-api.tsv"}}'
    # A bare "acme/mono" value means the commit ids were kept. Empty: none.
    # See src/app/repo_moves.py.
    repo_moves: dict[str, dict[str, str] | str] = {}
    # Repos ("owner/name") that record deployments and, on some teams, CI
    # pipelines: per-environment values files (<team>/<service>/<env>/values.yaml)
    # and Argo pipeline charts (<team>/pipelines/<service>/values.yaml). Read at
    # their default branch to find a service's deploy sources and CI when
    # DEPLOY_STATE_SOURCES does not name it. The repos DEPLOY_STATE_SOURCES
    # points at, and any deployments repo a ticket PR goes to, are read too.
    # JSON list, e.g. DEPLOYMENTS_REPOS='["acme/deployments"]'. See
    # src/app/build_targets.py.
    deployments_repos: list[str] = []

    # Tokens a UAT runner can obtain for backend cases, and the scopes each
    # carries. A backend case that reproduces a client app's call needs a token
    # with that client's scopes (read from its auth config); when none of these
    # carries them the case is marked "needs client-equivalent token" and the
    # runner reports it blocked. Empty means none is known, which marks every
    # such case. JSON list, e.g.
    # RUNNER_TOKEN_SOURCES='[{"name": "contract-test", "scopes": ["orders:read"]}]'
    # See src/app/grounding_verification.py.
    runner_token_sources: list[dict] = []

    # Read-only LaunchDarkly access, so a plan states what each flag the ticket
    # touches serves per environment instead of guessing (or telling testers to
    # flip it). LD_FLAG_SOURCES maps a code repo to its LD project and to the
    # environments to read, as {label: LD env key}; labels should match
    # DEPLOY_STATE_SOURCES. See src/app/flag_state.py.
    launchdarkly_api_token: str | None = None
    ld_flag_sources: dict[str, dict] = {}
    # Email domains whose addresses may appear in a plan when a flag rule
    # targets them (test accounts). Any other address is counted, not named.
    # Empty means every address is hidden.
    ld_internal_email_domains: list[str] = []

    # Before writing, let a small read-only agent search the PRs' organizations
    # for sibling entry points, guards and callers outside the diff (see
    # src/app/code_exploration.py). Off until measured: it adds minutes and
    # several model turns per plan.
    exploration_enabled: bool = False
    # After generation, write cases (one separate call, at most 4) for the
    # exploration findings no part of the plan mentions. Never changes the main
    # plan call: adding duties to it made generation fail (f02bd19, reverted).
    exploration_repair_enabled: bool = False
    # ISO timestamp: read files outside the PRs as they were at this moment
    # (each repo's last default-branch commit before it). Set per ticket by the
    # replay eval so exploration cannot read a fix merged after the bounce.
    exploration_as_of: str | None = None
    # Re-read every grounding PR from GitHub just before a plan is saved
    # (src/app/pr_state_recheck.py). Replay evals turn it off: it reads
    # today's PR state, which a plan rewound to an earlier date must not see.
    pr_state_recheck_before_save: bool = True

    # On a single-ticket regeneration, show the generator the previous plan and
    # its recorded QA marks so it rewords cases in place instead of moving them
    # (src/app/services/plan_revision.py). Evals that replay a ticket turn it
    # off, or the plan under test would be shown the answer it is scored on.
    regenerate_in_place: bool = True
    # Show the generator earlier tickets' failures and regression checks on the
    # files this ticket changes (src/app/services/regression_history.py).
    regression_history_enabled: bool = True
    # ISO timestamp: hide history recorded after it. The bounce replay sets it
    # per ticket, or a rewound plan would see the failure it is scored on.
    regression_history_as_of: str | None = None

    # `output_config.effort` for the plan-writing call ("low", "medium",
    # "high"), or unset for the model's default. The generate call is about
    # half of every run and its time tracks its output tokens, thinking
    # included (per-step timing, 2026-11-05: 2:28 at 13k, 6:53 at 36k).
    # Unset until the replay eval shows a lower level keeps plan quality.
    generate_effort: str | None = None

    # Rule AU (src/app/second_review.py): a second, different model reviews the
    # finished plan against the same sources the generator was given, before
    # the critic chain. Its fixes go through every later critic; what it cannot
    # fix is marked on the case. Off until the bounce replay numbers are read.
    second_review_enabled: bool = False
    # Must differ from llm_model, or the review is the generator grading itself.
    second_review_model: str = "claude-fable-5-2"
    # `output_config.effort` for the review call; unset = the model's default.
    second_review_effort: str | None = "medium"

    # Figma (for design context - Phase 5)
    figma_token: str | None = None  # Figma personal access token (optional - enables design context)
    # A real file key the health check reads, to prove design context actually
    # works. Without one the check can only prove the token authenticates:
    # Figma bills /v1/files by what it returns, so a nonexistent key answers
    # 404 even while the quota for real files is exhausted.
    figma_healthcheck_file_key: str | None = None
    # Hours between real Figma probes. Reading that file spends the same
    # file-read quota plans need, and the header pill used to re-read it every
    # five minutes per open tab — by October the probe was plausibly what kept
    # the quota spent. Every caller (UI, watcher, CLI) shares one cached
    # answer; a 429 is kept until its Retry-After passes, whichever is longer.
    figma_probe_min_hours: float = 6.0
    # Hours a cached Figma design is served with no request at all. Past it,
    # one Tier 3 /meta call decides: same file version → keep serving; new
    # version → one Tier 1 read. View/Collab seats get ~6-20 Tier 1 reads a
    # MONTH, so this is deliberately long.
    figma_cache_ttl_hours: float = 168.0
    # An "owner/repo" the GitHub health check reads, to prove the token can
    # still see the code plans are written from. /user answers 200 for a token
    # that has lost every org repo (2026-10-12) and from a machine the org's
    # IP allow list refuses (2026-10-07). Unset: repos from
    # DEPLOY_STATE_SOURCES, then LD_FLAG_SOURCES, with REPO_MOVES applied and
    # unmoved repos first; none of those -> not checked. A 404 on one repo
    # falls back to the next (token_service.github_probe_repos).
    github_healthcheck_repo: str | None = None
    # GitHub orgs whose PR links, pasted in a ticket's description or comments,
    # count as the ticket's PRs when Jira's development panel has none
    # (src/app/pr_links.py). JSON list, e.g. GITHUB_ORGS='["acme"]'. Unset: the
    # owners of DEPLOYMENTS_REPOS, DEPLOY_STATE_SOURCES and
    # GITHUB_HEALTHCHECK_REPO; none of those -> any org.
    github_orgs: list[str] = []

    # Slack (for resolving Slack message links in Jira descriptions/comments)
    slack_user_token: str | None = None  # Slack user token (xoxp-) - required scopes: channels:history, groups:history, im:history, mpim:history, users:read

    # Test results to the team channel (goal N3, services/results_slack.py).
    # After a sign-off's Jira post succeeds (UAT Approve & post, Pass to UAT,
    # Fail back, the pass-ticket script) one short message is built per
    # sign-off. off: nothing is built. draft (default): it is stored and shown
    # on the ticket page to copy and mark posted by hand; nothing goes to
    # Slack. post: it is also posted once to RESULTS_SLACK_CHANNEL (a channel
    # id; DMs are refused) with RESULTS_SLACK_BOT_TOKEN (chat.postMessage, so
    # links render and a later sign-off threads under the first). A failed
    # post stays a draft.
    results_slack_mode: str = "draft"
    results_slack_channel: str = ""
    # Shown on the ticket page card ("Results for #<name>"); display only.
    results_slack_channel_name: str = ""
    # A Slack app's bot token (xoxb-) with chat:write (plus chat:write.public
    # when the bot is not a member of the channel). Never SLACK_USER_TOKEN:
    # that would post as a person, and its scopes are for reading links.
    results_slack_bot_token: str | None = None
    # The older name of the same token; RESULTS_SLACK_BOT_TOKEN wins.
    results_slack_token: str | None = None
    # Slack webhook URL (a secret: hooks.slack.com/services/... or a Workflow
    # Builder /triggers/... URL), used only when no token is set; a token
    # wins. It posts to the channel the webhook was made for, as plain text
    # (no links), cannot thread, and is never logged or shown.
    results_slack_webhook_url: str | None = None

    @field_validator("results_slack_mode")
    @classmethod
    def _results_slack_mode(cls, value: str) -> str:
        mode = (value or "").strip().lower()
        # A typo must never turn posting on: anything unknown is a draft.
        return mode if mode in ("off", "draft", "post") else "draft"

    # App
    app_env: str = "local"

    # ---- Your team -----------------------------------------------------
    # Everything in this block is specific to whoever is running the bot, so
    # it lives in config rather than in code: a clone that inherited one
    # team's Jira projects and coworkers could only ever be wrong for
    # everyone else.

    # QA workflow buttons (Pull-to-Testing / Pass-to-UAT / Fail-back) only show
    # for tickets whose key starts with one of these prefixes. Empty list
    # disables the workflow UI entirely. Set via env as JSON, e.g.
    # WORKFLOW_PROJECT_PREFIXES='["SK","SL"]'.
    workflow_project_prefixes: list[str] = []

    # GitHub login -> [Jira accountId, display name], for picking who a
    # fail-back goes back to. The bot finds the PR author with the most
    # changed lines and has to turn that GitHub login into a Jira user; this
    # map is tried first because the fallback search has two holes — GitHub
    # display names diverge from Jira ones, and commits routed through GitHub
    # noreply addresses resolve to nobody. Optional: without it the fallback
    # chain (commit email -> profile email -> profile name -> login) still
    # runs, it just misses more often. Set via env as JSON, e.g.
    # TEAM_GITHUB_LOGIN_TO_JIRA='{"octocat": ["557058:1234", "Octo Cat"]}'.
    team_github_login_to_jira: dict[str, tuple[str, str]] = {}

    # Jira display names of service/bot accounts that must never be left as
    # the assignee on a pass-to-UAT or a fail-back. Compared
    # case-insensitively. Belt-and-braces for the accountId-based check, which
    # a stale credential or an unfamiliar bot account can slip past. Set via
    # env as JSON, e.g. BOT_DISPLAY_NAMES='["testing acme","ci bot"]'.
    bot_display_names: list[str] = []

    # Video hosts besides Loom whose share links count as a demo video in a
    # merged PR's description. Each entry is a URL prefix ending where the
    # video id starts; the scheme is optional. Matched links show up in the
    # Pass-to-UAT "From merged PR" panel and post into the hand-off comment
    # exactly like a Loom. Set via env as JSON, e.g.
    # PR_VIDEO_URL_PREFIXES='["https://videos.acme.com/r/"]'.
    pr_video_url_prefixes: list[str] = []

    # ---- Queue watcher -------------------------------------------------
    # Pre-generates a test plan the moment a ticket lands in the QA queue,
    # so the tester opens a ticket that already has a plan, critics run and
    # all. Runs as a separate process (`testplan watch`), never on its own
    # from the API.
    #
    # Projects to sweep. Empty falls back to workflow_project_prefixes so
    # there's one place to name the team's projects.
    watch_projects: list[str] = []
    # The status that means "landed in the QA queue" — the trigger moment.
    watch_status: str = "Ready to Test"
    # When the watcher may sweep, in this machine's local time: days like
    # "mon-fri" and hours like "07:00-18:00". Empty means always. Outside the
    # window a sweep does nothing (no plans, no posts, no token checks); the
    # first sweep after it looks back across the whole gap for board moves.
    watch_active_days: str = ""
    watch_active_hours: str = ""
    # Seconds between sweeps. Jira's own board moves on human timescales,
    # so polling faster than this buys nothing but API calls.
    watch_interval_seconds: int = 300
    # Hours between token-health checks in the watcher. Tokens expire quietly
    # and every downstream failure degrades to "found nothing" rather than an
    # error, so something has to go and look. Far less often than a sweep —
    # the answer changes on the timescale of a token expiry, not a ticket.
    # 0 disables the check.
    watch_token_check_hours: float = 6.0
    # Hard cap on plans generated per sweep. The watcher spends real money
    # with no human in the loop; this bounds a surprise (a sprint's worth of
    # tickets moved to Ready to Test at once) to a known cost.
    watch_max_per_cycle: int = 5
    # Require at least one MERGED pull request. Merge state, not mere
    # existence: a plan written against an open PR describes code that is
    # still changing, and because the watcher never regenerates, that plan
    # would outlive the code it was written from. A ticket with no diff at
    # all is separately the thin plan QA would rather write by hand.
    watch_require_merged_pr: bool = True
    # Hold every generation in a sweep while GitHub refuses the bot (IP allow
    # list, revoked token), instead of posting plans that read no code.
    watch_hold_without_github: bool = True
    # Don't re-attempt a ticket whose last attempt (success OR failure) was
    # within this window. Stops a ticket that fails every cycle — a timeout,
    # a malformed description — from burning a call every interval.
    watch_retry_cooldown_hours: int = 6
    # A failure that says nothing about the ticket — the plan was generated but
    # the database refused the save (plan_not_persisted), or Mongo was
    # unreachable — retries after this many minutes instead of the full
    # cooldown above. SK-3462 (2026-12-16) sat 6 h behind an Atlas transaction
    # abort. 0 treats those failures like any other.
    watch_transient_retry_minutes: int = 15
    # Short-backoff retries allowed inside one cooldown window. Once that many
    # retries have also failed, the full cooldown applies anyway, so a save
    # that fails every time (a code bug, not the cluster) costs at most
    # 1 + this many generations per window instead of one every sweep.
    watch_transient_max_retries: int = 2
    # One plan for related tickets (src/app/services/related_tickets.py). The
    # sweep groups the queue's unplanned tickets that share a PR, a source
    # branch, a Jira issue link or a (non-epic) parent, whatever epic each sits
    # under, and writes one multi-ticket plan per group instead of one per
    # ticket. Off: every ticket is planned alone, as before.
    watch_group_related: bool = True
    # Which relations count, comma separated: shared_pr, shared_branch,
    # issue_link, parent_child. Changed files are deliberately not offered.
    watch_group_signals: str = "shared_pr,shared_branch,issue_link,parent_child"
    # A group bigger than this is not merged: each ticket is planned alone.
    watch_group_max_tickets: int = 6
    # A ticket whose merged PR names another ticket that has no plan and has
    # not reached the queue yet waits up to this long after entering the
    # queue, so the two are planned together rather than one now and one on a
    # later sweep. After that it is planned alone. 0 never waits.
    watch_group_wait_minutes: int = 60
    # Post the ticket's plan as its Jira comment when the ticket enters this
    # status — from Pull to testing at once, from a board drag on the next
    # sweep. Empty disables both.
    auto_post_status: str = "In Testing"
    # The sweep only considers tickets that entered `auto_post_status` within
    # this window. Without it the first sweep would post onto every ticket
    # already sitting in the column, including ones a tester chose not to post.
    auto_post_lookback_hours: int = 24
    # Also post when the ticket lands in the QA queue (`watch_status`), not
    # only when testing starts: the watcher posts the plan it just generated
    # straight away, and the auto-post sweep covers a ticket dragged into the
    # queue that already had a plan. Same refusals as every other auto-post.
    # UAT runs (UAT_AUTO_QUEUE) still queue only on `auto_post_status`.
    auto_post_on_queue: bool = False
    # n31 auto-intake: each sweep moves a ticket from `watch_status` (Ready to
    # Test) to `auto_post_status` (In Testing) and assigns it, once it has a
    # counted live plan and every PR tagged with its key is merged
    # (services/auto_intake.py). Off by default: it writes to Jira unattended.
    # The assignee is a Jira accountId; unset, nothing is moved.
    watch_auto_intake_enabled: bool = False
    watch_auto_intake_assignee_account_id: str = ""
    # At most this many tickets moved per sweep.
    watch_auto_intake_max_per_cycle: int = 2
    # No intake while the Mac's 1-minute load is at or above this: every move
    # queues a UAT run on this machine.
    watch_auto_intake_max_load: float = 38.0
    # No intake while this many UAT runs are queued, waiting for a build or
    # running (the dispatcher runs one at a time). 0: no limit.
    watch_auto_intake_max_uat_backlog: int = 3
    # A ticket whose move failed on a Jira error is tried again after this.
    watch_auto_intake_retry_minutes: int = 30
    # n51 gap-ready: after intake, a UAT run that waits for review with
    # nothing tested (0 passed, 0 failed) is announced once, in one batched
    # message per sweep, to a T3 thread (the In Testing lead) via
    # `t3 thread send`, so that lead starts read-only gap workers
    # (services/gap_ready.py). Never writes to Jira or Slack. Off by default.
    watch_gap_ready_enabled: bool = False
    # On: log the message the sweep would send and write nothing.
    watch_gap_ready_dry_run: bool = False
    # The T3 thread id to message (e.g. "mcp:launch:<id>"). Unset: nothing sent.
    watch_gap_ready_thread_id: str = ""
    # Runs created longer ago than this are left alone (no flood of old runs
    # the first time the flag is turned on).
    watch_gap_ready_max_age_hours: int = 72
    # The t3 CLI. Empty: ~/.t3/bin/t3, else `t3` on PATH.
    watch_gap_ready_t3_bin: str = ""
    # n73 `testplan uat-gap KEY --preflight`: a Vault wrapper script that takes
    # `<npe|prod> check` (one line, TTL only, exit 0 ok / 3 no token / 4
    # unreachable / 5 TTL low) and `<npe|prod> caps <mount> <path>`, and never
    # prints a secret or opens a login without a terminal. Empty: preflight
    # says Vault was not checked. ``~`` is expanded.
    uat_preflight_vault_script: str = ""
    # Seconds each wrapper call may take before preflight calls it unknown.
    uat_preflight_vault_timeout_seconds: int = 25
    # n77 `testplan sentry-check`: read-only Sentry lookups for needs-sentry
    # cases. The auth token is read from Vault through the same wrapper
    # (UAT_PREFLIGHT_VAULT_SCRIPT `<env> exec`), held in memory only and sent
    # in one header; it is never printed, logged or stored. Only GET requests.
    # Unset org or path: the helper says "unknown, not checked" and the gap
    # names who owns Sentry access.
    sentry_base_url: str = "https://sentry.io"
    sentry_org: str = ""
    # The Vault KV path <mount>/<path> holding the token, and its field.
    sentry_vault_path: str = ""
    sentry_vault_field: str = "SENTRY_AUTH_TOKEN"
    sentry_vault_env: str = "npe"
    # Repo (owner/name) -> Sentry project slug, so a gap case's command names
    # the project. JSON, e.g. {"acme/ios-app": "ios-app"}.
    sentry_projects: dict[str, str] = {}
    # Who gets a Sentry token into Vault when there is none ("Ram"). Shown in
    # "needs-sentry (<owner>): no Sentry token in Vault ...".
    sentry_access_owner: str = ""
    # Seconds each Sentry request may take before the answer is unknown.
    sentry_timeout_seconds: int = 20
    # n75 `testplan qa-fixtures-check` (src/app/qa_fixtures.py): the shared
    # QA fixtures UAT cases need, checked READ-ONLY (Vault check/caps/list via
    # UAT_PREFLIGHT_VAULT_SCRIPT, GETs only). Every value is local: unset means
    # that fixture is "not registered" (missing), never guessed.
    # (1) DigiSign: the Partner API base (…/api/v1), a bearer for the fixture
    # owner (a mode-600 file, or a Keychain service read with -w and never
    # printed), the 2-role template and the sent 2-order envelope, and a label
    # for the owner account (an alias, not an email).
    qa_fixture_digisign_api_base: str = ""
    qa_fixture_digisign_token_file: str = ""
    qa_fixture_digisign_token_keychain: str = ""
    qa_fixture_digisign_template_id: str = ""
    qa_fixture_digisign_envelope_id: str = ""
    qa_fixture_digisign_owner: str = ""
    # When the bearer above is absent or expired (401/403): mint a 5-minute
    # MCP token for this identity ("cred-a") with mint-mcp-token.sh and read
    # that identity's own template/envelope through the MCP server's read
    # tools (a minted token's audience is the MCP resource, which the
    # DigiSign API refuses). Empty MCP URL falls back to QA_CLEANUP_MCP_URL.
    qa_fixture_digisign_mint_identity: str = ""
    qa_fixture_digisign_mint_template_id: str = ""
    qa_fixture_digisign_mint_envelope_id: str = ""
    qa_fixture_digisign_mcp_url: str = ""
    # (2) The MCP-auth identities ("cred-a,cred-b") and mint-mcp-token.sh,
    # which holds their Vault paths (QA_RUNNER_MCP_MINT_IDENTITIES in
    # qa-runner.env). Empty script: agents/qa-runner/scripts/mint-mcp-token.sh.
    # Optional Keychain services ("cred-a=svc,cred-b=svc") are looked up by
    # attribute only, to say where the creds live today.
    qa_fixture_mcp_identities: str = "cred-a,cred-b"
    qa_fixture_mint_script: str = ""
    qa_fixture_mcp_cred_keychain: str = ""
    # (3) The Vault path a JumpCloud group binding should open
    # ("<mount>/<path>"), and the group's name (a label).
    qa_fixture_sso_binding_path: str = ""
    qa_fixture_sso_binding_group: str = ""
    # (4) The Coach QA account's Vault path ("<mount>/<dir>/<leaf>") and an
    # optional unauthenticated GET that shows the Coach API is up.
    qa_fixture_coach_vault_path: str = ""
    qa_fixture_coach_health_url: str = ""
    # (5) `testplan qa-cleanup` (src/app/qa_cleanup.py): throwaway records a
    # runner made ("QA SK-123 …", "QA3318 …"). Dry-run by default; --apply
    # needs that day's --go token and a configured DELETE route per kind.
    # Extra name regexes (JSON list) replace the defaults when set.
    qa_cleanup_name_patterns: list[str] = []
    qa_cleanup_min_age_hours: int = 24
    # Read sources: an MCP server URL, a mode-600 bearer file for it, and the
    # read-only tools to call, JSON: [{"product","kind","tool","arguments"}].
    qa_cleanup_mcp_url: str = ""
    qa_cleanup_mcp_token_file: str = ""
    qa_cleanup_mcp_reads: list[dict] = []
    # JSON {"<product>:<kind>": {"url": "https://…/{id}", "token_file": "…"}};
    # DELETE only. A kind with no route is listed as manual, never deleted.
    qa_cleanup_delete_routes: dict = {}
    # Ids that are never cleaned up (the registered fixtures are added to it).
    qa_cleanup_protected_ids: list[str] = []
    # The last dry-run, read by qa-fixtures-check (fixture 5).
    qa_cleanup_state_file: str = "~/.config/jira-testplan-bot/qa-cleanup-last.json"
    # Who a tick in the browser is recorded as. The app has no login, so a
    # person's results name whoever this email belongs to (a `users` row).
    # Unset: results are still recorded as human, with no identity.
    qa_actor_email: str = ""

    # UAT runs (docs/design/uat-loop.md). Runner profiles are local: a JSON
    # file mapping a profile name to the repos and surfaces it tests and the
    # agent, working directory and allowlist it runs with. See
    # src/app/services/uat_runs.py for the shape. Missing file: no profiles,
    # so every case is reported no_runner_profile.
    uat_runner_profiles_file: str = "~/.config/jira-testplan-bot/uat-runner-profiles.json"
    # Backend checks (src/app/backend_check.py): the MCP server in the user's
    # Claude config a UAT runner reads non-production Loki logs through, and the
    # Grafana URL that server must point at (its X-Grafana-URL header). A server
    # pointing anywhere else is not handed to the runner, so a production
    # Grafana never is. Unset: no leg has log access, and a case whose Expected
    # is a backend effect is recorded not_run backend_unchecked, never passed
    # by a leg (a gap worker may still pass it with a check it made itself:
    # mark-gap.sh --backend-check, backend_check.worker_evidence).
    uat_backend_logs_mcp: str = ""
    uat_backend_logs_grafana_url: str = ""
    # Shared test logins runners must leave as found (n35, app/account_guard.py):
    # their protected fields go into every runner prompt, and where a read path
    # exists the dispatcher compares them before and after each leg. Local only,
    # never in the repo (it names real accounts); missing file: no guard.
    uat_protected_accounts_file: str = "~/.config/jira-testplan-bot/protected-accounts.json"
    # The deploy-state environment runners test against, as the names repos
    # use for it, in order: "integ,integ-west" means each repo's "integ" if it
    # has one, else its "integ-west". Unset works only for repos that deploy to
    # a single environment; others are reported unverifiable.
    uat_test_env: str = ""
    # The branch lines a build on integ may come from (n30): an image tag's
    # line is the tag without its commit suffix (dev-1a9251f -> dev). Comma
    # separated; an entry may be a glob (release*). Release and hotfix builds
    # count: they carry dev's work (SK-3031's cherry-pick read as deployed).
    # A build from any other line
    # (featureforms-reskin-climb-c78477f) holds UAT runs and Swarm handoffs
    # with "not a dev build", unless it is a branch of the ticket's own PRs.
    integ_expected_build_lines: str = "dev,develop,main,master,release*,hotfix*"
    # Additional Jira project keys to search for UAT bug duplicates.
    uat_bug_project_keys: list[str] = []
    # Where each run's evidence (screenshots, video, results spool) is written:
    # <root>/<TICKET>/run-<id>/.
    uat_evidence_root: str = "~/uat-walkthroughs"
    # Alert (never stop) when one run costs more than this, in dollars.
    uat_run_budget_usd: float = 10.0
    # Hard stop for one leg, in minutes: SIGINT so recordings finalize, then the
    # cases it did not reach become dropped_time_cap.
    uat_leg_wall_clock_min: int = 60
    # Queue a run when the watcher sweep sees a ticket enter AUTO_POST_STATUS
    # with its own plan live. Off by default: runs cost money, so a team turns
    # them on after setting up runner profiles and the dispatcher.
    uat_auto_queue: bool = False
    # Alert (never stop) when runs started today cost more than this in total.
    uat_daily_budget_usd: float = 30.0
    # Cases waiting for a deploy are rechecked this often, alerted on after
    # UAT_BUILD_ALERT_HOURS, and given up on (the review opens with them
    # listed as waiting) after UAT_BUILD_WAIT_HOURS.
    uat_build_recheck_min: int = 30
    uat_build_alert_hours: int = 4
    uat_build_wait_hours: int = 24
    # Automatic re-run on build (p3, services/auto_rebuild.py): a sweep run
    # that closed with cases Not Run on a wrong build (wrong_build, or still
    # waiting_for_build after UAT_BUILD_WAIT_HOURS) is re-queued by the
    # watcher, trigger "auto_rebuild", once the build check reads "included"
    # for every such case, while the ticket is still in testing and no newer
    # run exists. Needs UAT_AUTO_QUEUE too. Set false to turn it off.
    uat_auto_rebuild_enabled: bool = True
    # At most this many automatic re-runs per ticket.
    uat_auto_rebuild_max_per_ticket: int = 2
    # One run's build is re-checked at most this often (the watcher sweeps
    # every 300 s, so 5 means every sweep).
    uat_auto_rebuild_recheck_min: int = 5
    # Runs that closed longer ago than this are left alone.
    uat_auto_rebuild_max_age_hours: int = 72
    # Retest on re-entry (p3, services/retest_reentry.py): a watcher run that
    # closed as a fail (pass-ticket fail, or reviewed with a fail next step)
    # is re-queued once, trigger "retest_reentry", when its ticket left
    # testing and came back (Ready to Test / In Testing) after the run
    # closed, on the same live plan, with no newer run. Passes recorded
    # before the re-entry do not count on the new run. Needs UAT_AUTO_QUEUE
    # too. Set false to turn it off.
    uat_retest_reentry_enabled: bool = True
    # At most this many automatic retests per ticket.
    uat_retest_max_per_ticket: int = 3
    # Fail-closed runs older than this are left alone.
    uat_retest_max_age_days: int = 14
    # Where an approved run's walkthrough video goes (src/app/services/uat_video.py).
    # "jira" attaches the shrunk video to the ticket and works anywhere.
    # "drive_folder" copies it into UAT_VIDEO_DRIVE_DIR, a folder Google Drive
    # for desktop syncs, and posts the Drive link; it falls back to Jira when
    # Drive is not running. Share that folder once (e.g. anyone at the company
    # with the link) and every video in it inherits the setting.
    # MOVING TO THE MAC MINI OR A SERVER: sign Drive for desktop in there, or
    # set "jira", or add a host that needs no desktop app (Drive API with a
    # service account, or the hosted hub serving the file). See uat_video.py.
    uat_video_host: str = "jira"
    uat_video_drive_dir: str = ""
    # How long to wait for Drive for desktop to give a copied file its id.
    uat_video_drive_wait_s: int = 90

    # Test routing (src/app/services/qa_router.py): when a ticket enters
    # testing with UAT_AUTO_QUEUE on, decide who tests it — the local runner,
    # an outside human test team ("Swarm"), or both. Unset SWARM_LOGINS means
    # every ticket goes to the local runner, exactly as before.
    # SWARM_LOGINS maps an account label (never a username) to the repos its
    # web cases run on, the base URL, and optional mention regexes. See .env.example.
    swarm_logins: dict[str, dict] = {}
    # Products Swarm has no login for, as name -> regex. A case whose text or
    # credentials name one stays with the local runner (or a person).
    swarm_missing_logins: dict[str, str] = {}

    @field_validator("swarm_logins", "swarm_missing_logins")
    @classmethod
    def _swarm_mention_patterns(cls, value: dict) -> dict:
        for label, config in value.items():
            patterns = config.get("mentions") if isinstance(config, dict) else config
            if isinstance(patterns, str):
                patterns = [patterns]
            if not isinstance(patterns, (list, tuple)):
                continue
            for pattern in patterns:
                if isinstance(pattern, str) and any(category(char) == "Cc" for char in pattern):
                    raise ValueError(f"mention pattern for {label!r} contains a control character. "
                                     "Check the regex escaping in .env against .env.example.")
        return value

    # Swarm's pilot rules: one ticket at a time, at most this many cases.
    swarm_max_cases: int = 10
    # A sent handoff counts as "Swarm busy" until results are marked received
    # or this many hours pass.
    swarm_result_wait_hours: int = 48
    # A handoff awaiting Ram's approval holds Swarm's slot this many hours at
    # most, so an unapproved one never blocks routing for days. Blocked and
    # build_failed handoffs never hold it (n23; qa_router.slot_windows).
    swarm_pending_hold_hours: int = 4
    # Where "Send to Swarm" posts: a Slack DM/channel id. Unset: the send
    # button is off and the handoff is copied by hand, then marked sent.
    swarm_slack_channel: str = ""
    # n16: let scripts/swarm_autosend.py post a handoff that passes every gate
    # (deploy check, case limit, Swarm not busy) through a headless agent with
    # the Slack connector. Off: --dry-run only. Turn on after Ram's OK.
    swarm_autosend_enabled: bool = False
    # A send claims the handoff with a lease this long (n16 send lock). A
    # 'sending' handoff whose lease ran out (a crash mid-send) holds Swarm's
    # slot no longer than this; the next sweep checks the DM for the post and
    # either marks it sent or returns it, and never re-sends blindly.
    swarm_send_lease_minutes: int = 15
    # n16 follow-up (services/swarm_followup.py), run by the watcher sweep:
    # read each sent handoff's Swarm thread at most this often.
    swarm_followup_enabled: bool = True
    swarm_followup_poll_minutes: int = 15
    # Nudge once (one "[agent] " reply asking for an ETA) when Swarm has not
    # replied this many hours after the send ...
    swarm_nudge_no_reply_hours: float = 2.0
    # ... or when a window Swarm promised ended this long ago with no results.
    swarm_nudge_grace_minutes: int = 60
    # ... or when Swarm replied (no window, no final results) and then went
    # quiet this many hours.
    swarm_nudge_quiet_hours: float = 24.0
    # After a nudge, this many hours with still nothing new: marked for a human.
    swarm_nudge_human_after_hours: float = 4.0
    # How often the sweep re-checks a pending handoff for auto-send (each check
    # re-reads the ticket's builds, so not every 5-minute sweep).
    swarm_autosend_retry_minutes: int = 30
    # c5: repos whose devs opted in to Swarm fix PRs (plan item d3), as
    # comma-separated repo names, e.g. "forms-api,web-app" (owner optional).
    # `testplan swarm-fix-brief KEY --send` refuses a brief whose target repo
    # is not listed. Drafts and --dry-run-send work on any repo. Empty (the
    # default): no live fix-brief send at all.
    swarm_fix_repos: str = ""
    # c5 PR guard: when Swarm replies with a fix PR, one read-only GitHub read
    # checks it (draft, <=5 files, <=150 changed lines, no forbidden path). It
    # is skipped (verdict "unverified") while the shared GitHub token has fewer
    # core calls left than this.
    swarm_fix_pr_guard_min_github_remaining: int = 300
    # A fix PR that fails the guard, or cannot be read, raises a decision card
    # through this script, called as `<script> --if-away --ticket KEY --option
    # ... "<question>"` (the n53 notify-decision.sh shape). Empty: no card, the
    # watch-log line only.
    swarm_fix_pr_alert_script: str = "~/.agents/scripts/notify-decision.sh"
    # Time zone shown beside UTC in the handoff's build line, e.g.
    # "America/Los_Angeles". Unset: UTC only.
    swarm_local_tz: str = ""
    # A ticket is "risky" (both Swarm and the local runner test it) with this
    # many repos, this many open cases, or any open security case or case
    # taken from a product risk profile.
    test_route_risky_repos: int = 3
    test_route_risky_cases: int = 25
    # Route to Swarm (for cases it can run) while the Mac is this loaded.
    test_route_busy_load: float = 38.0
    # The small model asked only when rules cannot tell where a case runs.
    test_route_model: str = "claude-haiku-5-5"

    # Escaped bugs per ticket (N4, services/escaped_bugs.py). A ticket "left QA"
    # when it moved from one of the QA statuses to one of the sign-off statuses.
    escaped_bug_qa_statuses: list[str] = ["In Testing"]
    escaped_bug_signoff_statuses: list[str] = [
        "Ready for UAT", "Ready for Release", "Waiting on Release", "Done", "Closed",
    ]
    escaped_bug_issue_types: list[str] = ["Bug"]
    # Extra bug fields read as bug text, e.g. a team's bug-template rich-text
    # field ("customfield_11361"). Team-specific, so empty by default.
    escaped_bug_text_fields: list[str] = []
    # The small model asked only when text overlap cannot tell whether a plan
    # case covered the bug.
    escaped_bug_match_model: str = "claude-haiku-5-5"
    # File-overlap ("possible") links: only tickets signed off this many days
    # before the bug, and only while the shared GitHub token has this many
    # calls left.
    escaped_bug_weak_window_days: int = 30
    escaped_bug_min_github_remaining: int = 1500
    # Handoff tickets are QA or design-review hand-offs (e.g. "integration QA and
    # design review handoff"): bugs found in them are QA catches, not escapes, so
    # they leave the signed-off count and every headline number. A ticket is a
    # handoff when it carries one of these labels (case-insensitive), its summary
    # contains one of these phrases (case-insensitive; a bare "handoff" is NOT
    # one, it also names product features), or its key is listed. Set the JSON
    # lists in .env (ESCAPED_BUG_HANDOFF_LABELS, ESCAPED_BUG_HANDOFF_KEYWORDS,
    # ESCAPED_BUG_EXCLUDE_KEYS) to match your team's wording.
    escaped_bug_handoff_labels: list[str] = ["qa-handoff", "design-review"]
    escaped_bug_handoff_keywords: list[str] = [
        "qa handoff", "qa hand-off", "design review handoff", "design review hand-off", "integration qa",
    ]
    escaped_bug_exclude_keys: list[str] = []

    # Monthly quality scorecard (n69, `testplan quality-scorecard`): smoke
    # workflows whose GitHub Actions runs it counts, as a JSON list of
    # "owner/repo:workflow.yml" with an optional "|note" (e.g. "dispatch only;
    # the suite runs elsewhere"). Team-specific, so empty by default;
    # --workflow on the command line overrides it.
    quality_scorecard_workflows: list[str] = []

    # Mission control (n82, `testplan mission-control`): the local files it
    # reads, all read-only. Globs pick the newest file by modification time.
    # The scorecard glob has no extension: .json is read first, .md is the
    # fallback. Any path whose name contains "secret" is never opened.
    mission_control_scorecard_glob: str = "~/uat-walkthroughs/n69-quality-scorecard-*"
    mission_control_canary_state: str = "~/.agents/routines/integ-canary-state.json"
    mission_control_fixtures_glob: str = "~/uat-walkthroughs/n75-qafix-live-*.txt"
    mission_control_radar_glob: str = "~/uat-walkthroughs/n81-swarm-pr-radar/radar-*.json"
    mission_control_registry: str = "~/.agents/director/registry.json"
    mission_control_plan: str = "~/.agents/state/next-cycle-plan.json"
    mission_control_slack_config: str = "~/.agents/state/personal-slack-bot-config.json"

    # Database (MongoDB)
    # Connection string for the QA bot's Mongo database. Point this at the NPE
    # Atlas cluster — never the prod one; this app writes on every ticket fetch.
    mongodb_uri: str | None = None
    # Optional override when the URI carries no database name in its path.
    mongodb_db: str | None = None

    # The retired Neon connection string. Kept only so scripts/backfill_mongo.py
    # can read the old database during the cutover, and so an .env that still
    # carries it does not fail validation. Remove both once the backfill is done.
    database_url: str | None = None


settings = Settings()

# Issue types that don't require test plans
# Epic only: an Epic is a container, its children are planned. A Spike is
# planned (n50) from its PRs, or, with none, from its description and comments.
NON_TESTABLE_ISSUE_TYPES = {
    "Epic",
}
