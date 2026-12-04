# Repeat-Failure Log

> **Rule:** When an agent gets the same thing wrong twice, log it here and fix the **source** (prompt rule, `CLAUDE.md`/`AGENTS.md` context, skill, or code guardrail) instead of correcting it in chat.

This log tracks recurring failure modes across Test Plan Bot, UAT runs, and repo agent workflows, along with the permanent source fix that closed each one.

---

## Entry Template

```markdown
### YYYY-MM-DD — Short failure title
- **Symptom / repeat failure:** What the agent kept getting wrong.
- **Examples:** Ticket / plan / run IDs where it showed up.
- **Source fix type:** `Prompt rule` | `Code guardrail` | `Context (CLAUDE.md/AGENTS.md)` | `Skill`
- **Fix:** Concrete change made at the source (file, rule ID, commit/PR).
- **Status:** `Open` | `In progress` | `Fixed`
```

---

## Open Repeat Failures

### Extra per-ticket plans for related tickets across epics
- **Symptom / repeat failure:** Related tickets that belong to different epics still get separate per-ticket plans and testing passes instead of a single combined plan/pass.
- **Examples:** Multi-ticket mode (`POST /generate-test-plan/multi`) exists, but queue/auto-post still generates separate per-ticket plans when tickets span epics.
- **Root cause:** the watcher planned each queued ticket on its own (`generate_single` per key); auto-post and UAT only accepted a ticket's own single-ticket plan, so even a batch plan was never posted or run unattended. Jira "relates to" links were dropped at parse time.
- **Source fix type:** `Code guardrail` / watcher grouping
- **Fix:** `src/app/services/related_tickets.py` groups unplanned queue tickets on shared PR / branch / issue link / non-epic parent (never on epic); the sweep writes one `generate_multi` plan per group; auto-post posts a watcher group plan to its host with pointers under the host's lease; UAT queues one run on the host (`covered_by_group` for members). Branch `feat/related-tickets-one-plan-cross-epic`.
- **Status:** `In progress` (in branch, not merged)

---

## Resolved Repeat Failures (Backfilled Nov 2026)

| Date | Failure Pattern | Example / Trigger | Source Fix Type | Fix & Commit |
|---|---|---|---|---|
| 2026-12-03 | List steps indexed rows as if every list starts empty, and test data ignored the field's own validation and the section's render condition | SK-3123 plan 866 v1: happy_path:0 "Tap add twice. Fill row 0 … row 1 …", Expected "No row 1 remains" when Miscellaneous Fees opens with two account-default fees; edge_cases:2 fee names A/B/C under a 2-character minimum and "B (row 1)"; edge_cases:3 assumed a section rendered only when `additional.length > 0` | `Prompt rule` + `Code guardrail` | Rule **AS** (`src/app/fixture_state.py`, from `plan_recheck.recheck_before_save`): the prompt asks for the list's starting state, the field's validation and the section's render condition as `fixture_facts`; before save, positional row references and absolute counts in cases that edit a list (without a cited empty start or a clearing step), literal values outside the field's limits (cited or from "at least N characters" in the files read), one-letter names with no checked limit, and "if X section is shown" gates without a checked condition are marked unverified; a cited false condition makes the case not applicable. Fixture `tests/fixtures/sk3123`, tests `tests/test_fixture_state.py` |
| 2026-12-04 | A navigation case reached a gated screen through setup written once as a shared precondition, which rule AQ never read | SK-1323 eval (plan mode, with rule AS): case "Precondition: S1 and S3 passed", S3 "a newly created test account … way to reach this screen was not checked" — email sign-up always saves the name, so the onboarding name step never opens | `Code guardrail` + `Prompt rule` | Rule **AQ** now gives the route critic the text of every shared precondition a case cites as part of the case's own setup (`navigation_routes.shared_setup`); a clash there sets `contradicted_by_case.shared_precondition`, and the rewrite drops that reference (`drop_shared_refs`, `route_check.dropped_shared_preconditions`). Tests at the end of `tests/test_navigation_routes.py` |
| 2026-12-02 | UI navigation steps assumed a route between screens without reading the router: a flag- and data-gated onboarding step, and a sheet switch whose prop was declared but never used | SK-1323 plan 831 v1: happy_path:2 "continue onboarding until the name step" after an email sign-up that always saves the name; edge_cases:1 "switch to Create Account without leaving the sheets" (rule P said "cannot do this" but the step was kept) | `Prompt rule` + `Code guardrail` | Rule **AQ** (`src/app/navigation_routes.py`): a critic after rule P cites the routing code and gating conditions for every navigation step; code checks quotes and unused props against the file, adds producible conditions as preconditions, uses cited alternate entries, rewrites or routes out cases with no route, resolves rule P's uncited "cannot do this" steps, and never drops a case when the critic failed or said nothing; before save every navigation step must cite `file:line` + condition (`check_navigation_citations`). Fixture `tests/fixtures/sk1323`, eval `evals/sk1323_navigation_routes.py` |
| 2026-12-01 | `unit_test_gap` called a claim "missing" after reading only the one cited test (an `it.each` table), while sibling tests in the same file asserted it | SK-3234 plan 813: null-label, unmeasured-row and exact-fill boundaries asserted by the three tests after the table | `Prompt rule` + `Code guardrail` | Rule **AP**: the coverage critic sees every test in the cited file plus matching tests from the PR's test files; refs may list several tests (`a › one; a › two`); model-written gaps are re-grepped and re-checked before save (`evidence_checks.collect_gap_rechecks` / `apply_gap_verdicts`); an unread or truncated file makes the gap "gap not verified" |
| 2026-11-28 | Multi-action AC lines collapsed into a single test case instead of one case per action | Base-form verb lists (`add, edit, or delete`), slash lists, and single combined cases passing coverage | `Prompt rule` + `Code guardrail` | `src/app/compound_ac_split.py` + `description_analyzer.py` + prompt/UI updates (`4cb316b`) |
| 2026-11-25 | Regression "at risk via" lines did not trace a real caller chain to the changed symbol | Regression risk section citing unrelated callers | `Prompt rule` + `Code guardrail` | Rule **AO**: regression lines must trace a caller chain to the changed symbol (`8816e30`) |
| 2026-11-24 | Request steps omitted the caller principal or expected a downstream layer's response when an earlier layer answered first | Multi-layer HTTP/auth routes | `Prompt rule` + `Code guardrail` | Rule **AM**: state the principal on every request line and expect the first layer that answers (`f20e33c`) |
| 2026-11-20 | Plans trusted stale deployment state from Jira ticket comments instead of the deployments repo | Ticket comments out of sync with live env | `Code guardrail` | Read deployment state from the deployments repo, never from a ticket comment (`23e7e05`) |
| 2026-11-20 | Regenerating a plan posted a duplicate Jira comment; route prefixes missed the registration called by the entry point | Regenerated plans & mounted routers | `Code guardrail` | Update regenerated plan's Jira comment in place; read route prefixes from entry registration (`c3beb25`) |
| 2026-11-19 | Mounted endpoints named by handler path instead of full mounted path | Sub-router API endpoints | `Prompt rule` + `Code guardrail` | Rule **AI**: name every endpoint by its full mounted path (`75d1b19`) |
| 2026-11-19 | Facts marked "unverified" even when the code at the plan's commit already proved them | Grounding re-read false downgrades | `Code guardrail` | Never mark a fact unverified when the code at the plan's commit has it (`90f43ca`) |
| 2026-11-18 | `Expected` asserted internal implementation paths instead of what a tester observes | Internal branch assertions in UAT steps | `Prompt rule` + `Code guardrail` | Rule **AK**: `Expected` asserts tester-observable behavior, never which internal path ran (`673f37f`) |
| 2026-11-18 | Raw tool-call markup leaked into stored plan fields | Model output artifacts in plan JSON | `Prompt rule` + `Code guardrail` | Rule **AL**: strip/keep tool-call markup out of stored plan fields (`70db288`) |
| 2026-11-18 | Lockfile install claims checked only one Dockerfile stage | Multi-stage Docker builds | `Code guardrail` | Read every Dockerfile stage before stating whether the image installs from the lockfile (`bd6f5a2`) |
| 2026-11-18 | Contradicted `Expected` text was kept alongside its rule Q correction, making cases ungradeable | SK-3060 plan 721 (17 cases across 15 of last 400 plans) | `Prompt rule` + `Code guardrail` | Rule **Q**: replace contradicted `Expected` in place (or refit/split); never truncate cited names (`143f98d`) |
| 2026-11-18 | Build checks and log steps targeted an internal worker/cron deployment instead of the public serving deployment | SK-3060 plan 721 (pointed at internal Agenda worker instead of public tRPC host) | `Prompt rule` + `Code guardrail` | Rule **AJ**: `deployment_roles.py` classifies `SERVING` vs `INTERNAL` copies and targets the serving copy (`12757a7`) |
| 2026-11-18 | Plans posted with stale PR state (e.g., blocking runnable cases on a PR that had already merged) | SK-3084 plan 728 | `Code guardrail` | Re-check grounded PR state before save and every post; refresh in place or refuse with `409` (`07ab144`) |
| 2026-11-09 | Plans predicted results invisible on the deployed environment (edge 404 vs handler 400, unbacked routes/fields, exact per-pod rate limits) | HTTP service plans on integ | `Prompt rule` + `Code guardrail` | Rules **AA–AH** + `src/app/deployed_env_checks.py` (`9069282`) |
| 2026-11-09 | Plans quoted exact error text from a deep function instead of the first check that actually rejects the input | SK-2825 plan 673 (`method=PUT`, `[::1]`) | `Prompt rule` + `Code guardrail` | Rule **Q** ("first rejecting check") + `first_rejection.check_pinned_messages` (`fdd7d9b`) |
| 2026-11-05 | Plans missed error paths, claimed unconsumed results were surfaced, or graded untouched code | Android UAT run | `Prompt rule` + `Code guardrail` | Rules **Q–Z**, `src/app/plan_recheck.py`, and `src/app/build_commands.py` (`74a5cc3`) |
| 2026-11-04 | UI steps asked testers to enter inputs that the target surface doesn't have | SK-2948 (mobile case asked to "leave city blank" when mobile only allows autocomplete full address) | `Prompt rule` + `Code guardrail` | Rule **P** + `src/app/surface_inputs.py` critic (`1c88640`) |
| 2026-11-03 | Bug Lens blamed a ticket's own fix commit as the cause; `had_figma` always read 0 | Bug Lens & plan metrics | `Code guardrail` | Fixed `had_figma` and excluded the ticket's own fix from Bug Lens (`07ba656`) |
| *In branch* | Boundary test inputs collapsed into `<test-account>` placeholders, breaking test data | Plan redaction/placeholder pass | `Prompt rule` + `Code guardrail` | Rule **AN** on `plan-fix/test-data-placeholders-must-stay-distinct` (`bd29a54`) |
