/**
 * Markdown formatting utilities
 */

// The three card sections whose cases can be flagged as already covered by an
// existing unit test. `regression_checklist` is plain strings and never flagged.
const CARD_SECTION_KEYS = [
  'happy_path',
  'edge_cases',
  'integration_tests',
  // Appended last, and it must stay last: this order IS the
  // `covered_by_unit_test:<n>` numbering, so inserting the security
  // section anywhere earlier would renumber the covered cases of every
  // plan written before it existed. `progress_key.COVERABLE_KEYS`
  // repeats this order on the server.
  'security_negative_tests',
]

const isCoveredByUnitTest = (test) => !!(test && test.covered_by_unit_test)

// Cases the planner flagged as already exercised by automated tests, pulled out
// of their original sections so QA isn't asked to re-run them manually. Each
// keeps the section it came from: the case is addressed as
// `covered_by_unit_test:<n>` from here on, so where it used to live is
// otherwise unrecoverable — including by `plan_adoption`, which rebuilds a plan
// from this very text.
//
// The flat order — card sections in `CARD_SECTION_KEYS` order, plan order
// within each — is the numbering, and `progress_key.case_index` repeats it on
// the server. Two producers again, which is exactly the shape of the bug this
// file keeps being fixed for; `tests/test_progress_key.py` pins them together.
export const collectCoveredCasesWithOrigin = (plan) => {
  const out = []
  CARD_SECTION_KEYS.forEach((key) => {
    const items = Array.isArray(plan?.[key]) ? plan[key] : []
    items.forEach((test) => {
      if (isCoveredByUnitTest(test)) out.push({ test, section: key })
    })
  })
  return out
}


// A section's cases minus the ones already covered by unit tests.
const uncovered = (items) =>
  Array.isArray(items) ? items.filter((t) => !isCoveredByUnitTest(t)) : []

// The namespace covered cases are addressed in — they are optional, not absent.
export const COVERED_SECTION_KEY = 'covered_by_unit_test'

/**
 * The canonical id of a case: `<section>:<zero-based index within section>`.
 *
 * This is what `test_plan_progress` stores, what `mark-passed.sh` writes and
 * what `src/app/services/progress_key.py::case_index` derives on the server.
 * It is printed beside every case in the exported and posted plan because the
 * *displayed* grouping does not match it and never did: the plan shows
 * happy_path, edge [error_handling], edge [boundary], integration
 * [Cross-project] and integration as five visible groups, while storage has
 * four sections, and `edge_cases` interleaves the two edge categories by plan
 * position — so the second boundary case on screen is `edge_cases:3`, not
 * `edge_cases:1`. Anyone mapping from the visible labels marked the wrong case
 * (SK-2325). Printing the id removes the mapping step instead of documenting it.
 */
export const caseId = (section, index) => `${section}:${index}`

const formatCoversAcs = (test) => {
  const acIds = Array.isArray(test.covers_acs)
    ? test.covers_acs.filter((id) => typeof id === 'string' && id.trim())
    : []
  return acIds.length > 0 ? `**Covers:** ${acIds.join(', ')}\n\n` : ''
}

const planHasAnyAcs = (plan) =>
  ['happy_path', 'edge_cases', 'integration_tests', 'security_negative_tests'].some((key) => {
    const items = plan?.[key]
    if (!Array.isArray(items)) return false
    return items.some(
      (t) =>
        Array.isArray(t?.covers_acs) &&
        t.covers_acs.some((id) => typeof id === 'string' && id.trim())
    )
  })

const formatGroundedIn = (test, planHasAcs) => {
  const sources = Array.isArray(test.grounded_in)
    ? test.grounded_in.filter((s) => typeof s === 'string' && s.trim())
    : []
  const acIds = Array.isArray(test.covers_acs)
    ? test.covers_acs.filter((id) => typeof id === 'string' && id.trim())
    : []
  if (sources.length > 0) {
    const formatted = sources.map((s) => `\`${s}\``).join(', ')
    return `**Grounded in:** ${formatted}\n\n`
  }
  if (planHasAcs && acIds.length === 0) {
    return '> ⚠️ **Untraced** — no AC coverage and no `grounded_in` source. Verify any specific numbers, strings, or symbols in this test before running it.\n\n'
  }
  return ''
}

const formatNeedsVerification = (test) => {
  if (!test.needs_manual_verification) return ''
  return '> ⚠️ **Needs manual verification** — the AC element referenced here could not be verified in the PR diff or testID reference. See UI Grounding Warnings above for details.\n\n'
}

const SURFACE_LABELS = {
  backend_http: 'Backend / HTTP',
  web_ui: 'Web UI',
  mobile: 'Mobile',
  cli: 'CLI',
  manual_only: 'Manual only',
}

// Security cases carry a principal and a concrete request. The request is
// the whole point of the section being API-level: the runner builds a curl or
// Postman call from these fields and never opens the app, because no UI can
// send an absent Authorization header or another sender's draft UUID.
const PERSONA_LABELS = {
  anonymous: 'Anonymous (no token)',
  other_user: 'Another authenticated user (not the owner)',
  owner: 'The owner — control case, expected to succeed',
  deleted_user: 'Soft-deleted user, token still valid',
  guest_capability: 'Capability-link holder, no user session',
  service: 'Service principal',
}

const formatPersona = (test) => {
  if (typeof test.persona !== 'string' || !test.persona.trim()) return ''
  const label = PERSONA_LABELS[test.persona] || test.persona
  return `**Runs as:** ${label}\n\n`
}

const formatRequest = (test) => {
  const req = test.request
  if (!req || typeof req !== 'object') return ''
  const method = typeof req.method === 'string' ? req.method.trim() : ''
  const route = typeof req.route === 'string' ? req.route.trim() : ''
  if (!method && !route) return ''
  let out = `**Request:** \`${[method, route].filter(Boolean).join(' ')}\``
  if (typeof req.protocol === 'string' && req.protocol.trim()) {
    out += ` _(${req.protocol.trim()})_`
  }
  out += '\n\n'
  if (typeof req.params === 'string' && req.params.trim()) {
    out += `**Params:** \`${req.params.trim()}\`\n\n`
  }
  if (typeof req.auth === 'string' && req.auth.trim()) {
    out += `**Auth:** ${req.auth.trim()}\n\n`
  }
  return out
}

// What a runner needs to execute the case: surface, as whom, and where.
const formatSurface = (test) => {
  const bits = []
  if (typeof test.surface === 'string' && test.surface.trim()) {
    bits.push(SURFACE_LABELS[test.surface] || test.surface)
  }
  if (typeof test.credentials === 'string' && test.credentials.trim()) {
    bits.push(`credentials: ${test.credentials.trim()}`)
  }
  if (typeof test.environment === 'string' && test.environment.trim()) {
    bits.push(`environment: ${test.environment.trim()}`)
  }
  return (bits.length > 0 ? `**Runs on:** ${bits.join(' · ')}\n\n` : '') + formatClientToken(test)
}

// The token a backend case needs when it reproduces a client app's call, read
// from that client's auth config by the grounding re-read
// (src/app/grounding_verification.py). A runner with no such token reports the
// case BLOCKED: with the wrong token the downstream answers 401 and the case
// looks failed when it never ran.
export const clientTokenParts = (test) => {
  const t = test?.client_token
  if (!t || typeof t !== 'object') return null
  const scopes = Array.isArray(t.required_scopes) && t.required_scopes.length > 0
    ? t.required_scopes
    : (Array.isArray(t.scopes) ? t.scopes : [])
  return {
    client: t.platform ? `${t.platform} app` : (t.client || 'client app'),
    scopes: scopes.join(' '),
    audience: typeof t.audience === 'string' && t.audience ? t.audience : '',
    source: typeof t.source === 'string' ? t.source : '',
    runner: typeof t.runner_source === 'string' ? t.runner_source : '',
    blocked: test.needs_client_equivalent_token === true,
    reason: test.needs_client_equivalent_token_reason || '',
  }
}

const formatClientToken = (test) => {
  const p = clientTokenParts(test)
  if (!p) return ''
  let md = `**Token:** must carry the ${p.client}'s scopes \`${p.scopes}\``
  if (p.audience) md += `, audience \`${p.audience}\``
  if (p.source) md += ` (from \`${p.source}\`)`
  if (p.runner) md += ` — runner token: ${p.runner}`
  md += '\n\n'
  if (p.blocked) {
    md += `> ⛔ **Needs client-equivalent token** — ${p.reason || 'no runner token carries these scopes'}.\n\n`
  }
  return md
}

const formatClientTokenJira = (test) => {
  const p = clientTokenParts(test)
  if (!p) return ''
  let out = `Token: must carry the ${p.client}'s scopes ${p.scopes}`
  if (p.audience) out += `, audience ${p.audience}`
  if (p.source) out += ` (from ${p.source})`
  if (p.runner) out += ` — runner token: ${p.runner}`
  out += '\n\n'
  if (p.blocked) {
    out += `⛔ NEEDS CLIENT-EQUIVALENT TOKEN — ${p.reason || 'no runner token carries these scopes'}.\n\n`
  }
  return out
}

// Whether the expected result was read out of the implementation or assumed.
// A reviewer needs to know which assertions carry weight.
// What KIND of ask a case's test data is. A record someone searches for, a
// payload someone mocks, and a shape no record can deliver to the code are
// three different asks to three different people — a plan that leaves the
// reader to guess sends QA hunting for data that may not exist.
const PROVISIONING_LABELS = {
  real_record: 'real record — confirmed',
  real_record_unconfirmed: 'real record — UNCONFIRMED',
  stub: 'needs a stubbed payload (Engineering)',
  unreachable: 'not producible from live data',
}

const dataShapeParts = (test) => {
  const shape = test?.data_shape
  if (!shape || typeof shape !== 'object') return null
  const what = typeof shape.shape === 'string' ? shape.shape.trim() : ''
  const route = typeof shape.provisioning === 'string' ? shape.provisioning.trim() : ''
  const obtain = typeof shape.obtain === 'string' ? shape.obtain.trim() : ''
  const evidence = typeof shape.evidence === 'string' ? shape.evidence.trim() : ''
  if (!what && !route && !obtain) return null
  return {
    what,
    route: PROVISIONING_LABELS[route] || route,
    obtain,
    evidence,
  }
}

const formatDataShape = (test) => {
  const parts = dataShapeParts(test)
  let md = ''
  if (parts) {
    const head = [parts.what, parts.route && `_${parts.route}_`].filter(Boolean).join(' — ')
    md += `**Data shape:** ${head}\n\n`
    if (parts.obtain) md += `- How to get it: ${parts.obtain}\n`
    if (parts.evidence) md += `- Evidence: ${parts.evidence}\n`
    if (parts.obtain || parts.evidence) md += '\n'
  }
  if (test?.data_ask_unactionable) {
    md += `> ⚠️ **Data ask is not actionable** — ${test.data_ask_unactionable_reason || 'no provisioning route given'}. Settle whether a real record can produce this shape before sending anyone to look for one.\n\n`
  }
  return md
}

const formatDataShapeJira = (test) => {
  const parts = dataShapeParts(test)
  let out = ''
  if (parts) {
    const head = [parts.what, parts.route].filter(Boolean).join(' — ')
    out += `Data shape: ${head}\n`
    if (parts.obtain) out += `How to get it: ${parts.obtain}\n`
    if (parts.evidence) out += `Evidence: ${parts.evidence}\n`
    out += '\n'
  }
  if (test?.data_ask_unactionable) {
    out += `⚠️ Data ask is not actionable — ${test.data_ask_unactionable_reason || 'no provisioning route given'}. Settle whether a real record can produce this shape before sending anyone to look for one.\n\n`
  }
  return out
}

// The rule a case restates, written out whole with the lines it comes from
// (the generator's logic_claims). The re-read checks it names every condition
// in those lines, and the expected result may then refer to it in brief.
export const logicClaims = (test) => (Array.isArray(test?.logic_claims) ? test.logic_claims : [])
  .filter((c) => c && typeof c.rule === 'string' && c.rule.trim())

const formatLogicClaims = (test, jira = false) => logicClaims(test)
  .map((c) => {
    const src = typeof c.source === 'string' && c.source.trim() ? c.source.trim() : ''
    if (jira) return `Rule, from the code${src ? ` (${src})` : ''}: ${c.rule.trim()}\n\n`
    return `**Rule, from the code**${src ? ` (\`${src}\`)` : ''}: ${c.rule.trim()}\n\n`
  })
  .join('')

// Rule X: where the tester looks to tell pass from fail.
const howToVerify = (test) => (typeof test?.how_to_verify === 'string' ? test.how_to_verify.trim() : '')

// Rule AK (src/app/observable_expected.py): the internal mechanism behind the
// result. Shown as the reason, never as something to grade.
export const MECHANISM_LABEL = 'Why (not a pass condition)'
export const mechanismNote = (test) => {
  const note = typeof test?.mechanism_note === 'string' ? test.mechanism_note.trim() : ''
  return note.replace(/^Why \(the reason, not a pass condition — rule AK\):\s*/, '')
}

// Rule Q, first rejecting check (src/app/first_rejection.py): the path each
// input takes from the entry point to the check that rejects it first. It is
// the citation for any exact error text in Expected.
export const rejectionTraces = (test) =>
  (Array.isArray(test?.rejection_traces) ? test.rejection_traces : [])
    .filter((t) => t && typeof t === 'object' && (t.first_rejecting_check || t.traced_path))
    .map((t) => ({
      input: String(t.input || 'input'),
      path: String(t.traced_path || ''),
      check: String(t.first_rejecting_check || ''),
      message: String(t.message || ''),
    }))

export const formatRejectionTraces = (test, jira = false) => {
  const traces = rejectionTraces(test)
  if (traces.length === 0) return ''
  const code = (x) => (jira ? x : `\`${x}\``)
  const head = jira ? 'First rejecting check, traced from the entry point:' : '**First rejecting check, traced from the entry point:**'
  return `${head}\n` + traces.map((t) =>
    `- ${t.input}: ${t.message ? `"${t.message}"` : 'rejected'}${t.check ? ` at ${code(t.check)}` : ''}${t.path ? ` (${t.path})` : ''}`,
  ).join('\n') + '\n\n'
}

const formatExpectedVerification = (test) =>
  (howToVerify(test) ? `**How to verify:** ${howToVerify(test)}\n\n` : '') +
  (mechanismNote(test) ? `**${MECHANISM_LABEL}:** ${mechanismNote(test)}\n\n` : '') +
  formatLogicClaims(test) + formatRejectionTraces(test) + formatExpectedVerificationOnly(test)

const formatExpectedVerificationOnly = (test) => {
  if (test.expected_verified === true) {
    const src = typeof test.expected_source === 'string' && test.expected_source.trim()
      ? `\`${test.expected_source.trim()}\``
      : '_source not cited_'
    return `**Expected verified against:** ${src}\n\n`
  }
  if (test.expected_verified === false && test.expected_verification_downgraded) {
    const src = typeof test.expected_source === 'string' && test.expected_source.trim()
      ? ` against \`${test.expected_source.trim()}\`` : ''
    return `> ⚠️ **Unverified — downgraded on re-read.** The plan claimed this was verified${src}, but it ${test.expected_verification_downgraded}. Confirm it against the code before treating a failure as a defect.\n\n`
  }
  if (test.expected_verified === false) {
    return '> ⚠️ **Unverified — assumption.** This expected result was not read from the implementation. Confirm it against the code before treating a failure as a defect.\n\n'
  }
  return ''
}

// ─── evidence rules A–F ─────────────────────────────────────────────────────
// Built by the backend from evidence, not from the model's prose (see
// src/app/evidence_checks.py), and rendered first: whether the change is even
// deployed, what the ticket asked for that the work does not do, and what the
// build and CI actually run decide how every case below is read.

const GAP_STATUS = {
  unmet: 'Not met',
  partial: 'Partly met',
  not_verifiable: 'Cannot be confirmed from the code',
  not_assessed: 'Not assessed',
}

const deploymentWarnings = (plan) =>
  (plan?.deployment_status?.warnings || []).filter(Boolean)

// Rule Z: the build check and the setup several cases share, written once.
// Cases say "Precondition: Build check passed" / "Precondition: S1 passed".
const sharedPreconditions = (plan) =>
  (Array.isArray(plan?.shared_preconditions) ? plan.shared_preconditions : [])
    .filter((p) => p && typeof p.text === 'string' && p.text.trim())

// Rule AD (src/app/deployed_env_checks.py): what sits in front of the service
// and how it runs per environment. Counts and limits in cases rest on it.
const str = (v) => (typeof v === 'string' ? v.trim() : (v == null ? '' : String(v).trim()))
export const environmentTopologyLines = (plan) =>
  (Array.isArray(plan?.environment_topology) ? plan.environment_topology : [])
    .filter((t) => t && str(t.environment))
    .map((t) => {
      const parts = []
      if (str(t.in_front)) parts.push(`${str(t.in_front)} (${str(t.in_front_source) || 'unverified'})`)
      parts.push(`${str(t.replicas) || 'unknown'} pod(s) (${str(t.replicas_source) || 'unverified'})`)
      const states = (Array.isArray(t.state) ? t.state : []).filter((x) => x && str(x.what))
        .map((x) => `${str(x.what)}: ${(str(x.scope) || 'unknown').replace('_', ' ')}${str(x.source) ? ` (${str(x.source)})` : ''}`)
      if (states.length > 0) parts.push(states.join(', '))
      return `${str(t.environment)} — ${parts.join('; ')}`
    })

const TOPOLOGY_NOTE = 'Requests pass through these layers before the service; counts and limits in the cases are per this layout.'

const formatTopologyMarkdown = (plan) => {
  const lines = environmentTopologyLines(plan)
  if (lines.length === 0) return ''
  return `## 🌐 In Front of the Service\n\n${lines.map((l) => `- ${l}`).join('\n')}\n\n_${TOPOLOGY_NOTE}_\n\n`
}

const formatTopologyJira = (plan) => {
  const lines = environmentTopologyLines(plan)
  if (lines.length === 0) return ''
  return `🌐 IN FRONT OF THE SERVICE\n\n${lines.map((l) => `  • ${l}`).join('\n')}\n\n${TOPOLOGY_NOTE}\n\n`
}

// Rule AV: where the code the generator read contradicts or narrows the
// ticket (src/app/code_ticket_disagreements.py). A table at the very top of
// the plan, 0–4 rows; no heading at all when there are none. Outside every
// case section, so never part of the progress key.
export const DISAGREEMENT_HEADING = 'Where Code & Ticket Disagree'
const DISAGREEMENT_FIELDS = ['jira_says', 'code_shows', 'code_source', 'qa_impact']
export const codeTicketDisagreements = (plan) => {
  const raw = Array.isArray(plan?.code_ticket_disagreements) ? plan.code_ticket_disagreements : []
  return raw
    .filter((r) => r && typeof r === 'object' && DISAGREEMENT_FIELDS.every((k) => typeof r[k] === 'string' && r[k].trim()))
    .slice(0, 4)
}
const tableCell = (v) => str(v).replace(/\s+/g, ' ').replace(/\|/g, '\\|')
const disagreementTable = (rows) => {
  let t = '| Jira says | Code shows | QA impact |\n|---|---|---|\n'
  rows.forEach((r) => {
    t += `| ${tableCell(r.jira_says)} | ${tableCell(r.code_shows)} (\`${tableCell(r.code_source)}\`) | ${tableCell(r.qa_impact)} |\n`
  })
  return t
}
const formatDisagreementsMarkdown = (plan) => {
  const rows = codeTicketDisagreements(plan)
  if (rows.length === 0) return ''
  return `## ⚖️ ${DISAGREEMENT_HEADING} (${rows.length})\n\n${disagreementTable(rows)}\n`
}
const formatDisagreementsJira = (plan) => {
  const rows = codeTicketDisagreements(plan)
  if (rows.length === 0) return ''
  return `⚖️ ${DISAGREEMENT_HEADING.toUpperCase()} (${rows.length})\n\n${disagreementTable(rows)}\n════════════════════════════════════════════\n\n`
}

const formatSharedStepsMarkdown = (plan) => {
  const check = plan?.build_check
  const shared = sharedPreconditions(plan)
  if (!check?.step && shared.length === 0) return ''
  let md = '## ✅ Before Any Case (do these once)\n\n'
  if (check?.step) md += `- **Build check** — ${check.step}\n`
  shared.forEach((p) => { md += `- **${p.id}** — ${p.text}\n` })
  return `${md}\n_Cases refer to these as "Precondition: Build check passed" or "Precondition: <id> passed" instead of repeating them._\n\n`
}

const formatSharedStepsJira = (plan) => {
  const check = plan?.build_check
  const shared = sharedPreconditions(plan)
  if (!check?.step && shared.length === 0) return ''
  let jira = '✅ BEFORE ANY CASE (DO THESE ONCE)\n\n'
  if (check?.step) jira += `  • Build check — ${check.step}\n`
  shared.forEach((p) => { jira += `  • ${p.id} — ${p.text}\n` })
  return `${jira}\nCases refer to these as "Precondition: Build check passed" or "Precondition: <id> passed" instead of repeating them.\n\n`
}

// ─── PR state re-check (src/app/pr_state_recheck.py) ─────────────────────────
// Before save and before every post the plan's grounding PRs are re-read. A PR
// that merged after the plan was written, with the code the plan read, updates
// the plan in place; this block says what changed, so a tester comparing it
// with an earlier copy knows why blockers went away. Unconfirmed is said too.
export const prStateRefreshLines = (plan) => {
  const r = plan?.pr_state_refresh
  if (!r || typeof r !== 'object') return null
  const when = r.phase === 'save' ? 'before save' : 'at post time'
  const lines = []
  ;(Array.isArray(r.refuse) ? r.refuse : []).forEach((x) => lines.push(`⚠️ Grounding out of date: ${x}.`))
  ;(Array.isArray(r.changes) ? r.changes : []).forEach((c) => {
    const files = Array.isArray(c.files_compared) ? c.files_compared.length : 0
    const merged = c.merged_at ? ` ${String(c.merged_at).replace('T', ' ').replace(/(:\d\d)(\.\d+)?(Z|\+00:00)$/, '$1 UTC')}` : ''
    lines.push(`${c.pr}: ${c.from || 'open'} → merged${merged} (merge commit ${shortSha(c.merge_commit_sha) || 'unknown'}). ` +
      `Head ${shortSha(c.head_sha) || 'unknown'} unchanged; ${files} cited file(s) identical in the merged tree.`)
  })
  ;(Array.isArray(r.blockers_dropped) ? r.blockers_dropped : []).forEach((b) =>
    lines.push(`Blocker removed from ${b.case}${b.title ? ` “${b.title}”` : ''}: ${b.blocker}`))
  ;(Array.isArray(r.blockers_unverified) ? r.blockers_unverified : []).forEach((b) =>
    lines.push(`Blocker unverified ${when} on ${b.case}${b.title ? ` “${b.title}”` : ''}: ${b.blocker} (${b.why})`))
  const stale = Array.isArray(r.stale_sentences_marked) ? r.stale_sentences_marked : []
  if (stale.length > 0) {
    lines.push(`Marked [stale] where a case or setup step still calls a merged PR a draft or unmerged: ${[...new Set(stale.map((x) => x.case))].join(', ')}.`)
  }
  ;(Array.isArray(r.build_check_added) ? r.build_check_added : []).forEach((b) =>
    lines.push(`Build check now also requires merge commit ${shortSha(b.sha)} (${b.pr}).`))
  if (Array.isArray(r.unreadable) && r.unreadable.length > 0 && r.phase !== 'save') {
    lines.push(`Could not re-read ${r.unreadable.join(', ')}: their state is as recorded when the plan was written, unconfirmed now.`)
  }
  if (lines.length === 0) return null
  const head = `PR state refreshed ${when}${r.checked_at ? ` (${r.checked_at})` : ''}` +
    (r.plan_created_at ? ` — plan written ${r.plan_created_at}` : '')
  return { head, lines }
}

const formatPrStateRefreshMarkdown = (plan) => {
  const r = prStateRefreshLines(plan)
  if (!r) return ''
  return `## 🔄 ${r.head}\n\n${r.lines.map((l) => `- ${l}`).join('\n')}\n\n`
}

const formatPrStateRefreshJira = (plan) => {
  const r = prStateRefreshLines(plan)
  if (!r) return ''
  return `🔄 ${r.head.toUpperCase()}\n\n${r.lines.map((l) => `  • ${l}`).join('\n')}\n\n════════════════════════════════════════════\n\n`
}

const formatEvidenceMarkdown = (plan) => {
  let md = formatSharedStepsMarkdown(plan) + formatTopologyMarkdown(plan)
  const warnings = deploymentWarnings(plan)
  if (warnings.length > 0) {
    const notDeployed = plan.deployment_status.status === 'not_deployed'
    md += notDeployed ? '## 🚫 Not Deployed\n\n' : '## 🚢 Deployment\n\n'
    warnings.forEach((w) => { md += `> ⚠️ ${w}\n>\n` })
    md += '\n'
  }
  const gaps = Array.isArray(plan?.acceptance_gaps) ? plan.acceptance_gaps : []
  if (gaps.length > 0) {
    md += `## ❗ Acceptance Gaps (${gaps.length})\n\n`
    md += '_What the ticket asks for that the merged work does not (fully) do. Not test cases — these block sign-off until resolved or accepted._\n\n'
    gaps.forEach((g) => {
      md += `- **${GAP_STATUS[g.status] || g.status}** — ${g.source}: “${g.requirement}”\n`
      if (g.missing) md += `  - Missing: ${g.missing}\n`
      if (g.evidence) md += `  - Code: \`${g.evidence}\`\n`
    })
    md += '\n'
  }
  const facts = Array.isArray(plan?.build_and_ci) ? plan.build_and_ci : []
  if (facts.length > 0) {
    md += '## 🏗️ Build & CI\n\n'
    facts.forEach((f) => {
      md += `- ${f.finding}\n`
      if (f.evidence) md += `  - Evidence: \`${f.evidence}\`\n`
    })
    md += '\n'
  }
  const notes = plan?.evidence_notes
  if (notes && ((notes.unused || []).length > 0 || (notes.disagreements || []).length > 0)) {
    md += '## 📝 Testing Notes on the Ticket\n\n'
    ;(notes.unused || []).forEach((n) => {
      md += `- ⚠️ Comment ${n.id} (${n.kind}, ${n.author}) was not used by any case. Read it before testing.\n`
    })
    ;(notes.disagreements || []).forEach((d) => {
      md += `- Plan departs from comment ${d.comment_id}: the note says ${d.note_says}; the plan ${d.plan_does} — ${d.why}\n`
    })
    md += '\n'
  }
  return md
}

const formatEvidenceJira = (plan) => {
  let jira = formatSharedStepsJira(plan) + formatTopologyJira(plan)
  const warnings = deploymentWarnings(plan)
  if (warnings.length > 0) {
    jira += plan.deployment_status.status === 'not_deployed' ? '🚫 NOT DEPLOYED\n\n' : '🚢 DEPLOYMENT\n\n'
    warnings.forEach((w) => { jira += `  ⚠️ ${w}\n` })
    jira += '\n'
  }
  const gaps = Array.isArray(plan?.acceptance_gaps) ? plan.acceptance_gaps : []
  if (gaps.length > 0) {
    jira += `❗ ACCEPTANCE GAPS (${gaps.length})\n\n`
    jira += 'What the ticket asks for that the merged work does not (fully) do. Not test cases — these block sign-off until resolved or accepted.\n\n'
    gaps.forEach((g) => {
      jira += `  • ${GAP_STATUS[g.status] || g.status} — ${g.source}: “${g.requirement}”\n`
      if (g.missing) jira += `    Missing: ${g.missing}\n`
      if (g.evidence) jira += `    Code: \`${g.evidence}\`\n`
    })
    jira += '\n'
  }
  const facts = Array.isArray(plan?.build_and_ci) ? plan.build_and_ci : []
  if (facts.length > 0) {
    jira += '🏗️ BUILD & CI\n\n'
    facts.forEach((f) => { jira += `  • ${f.finding}\n` })
    jira += '\n'
  }
  const notes = plan?.evidence_notes
  if (notes && ((notes.unused || []).length > 0 || (notes.disagreements || []).length > 0)) {
    jira += '📝 TESTING NOTES ON THE TICKET\n\n'
    ;(notes.unused || []).forEach((n) => {
      jira += `  • ⚠️ Comment ${n.id} (${n.kind}) was not used by any case. Read it before testing.\n`
    })
    ;(notes.disagreements || []).forEach((d) => {
      jira += `  • Plan departs from comment ${d.comment_id}: the note says ${d.note_says}; the plan ${d.plan_does} — ${d.why}\n`
    })
    jira += '\n'
  }
  if (jira) jira += '════════════════════════════════════════════\n\n'
  return jira
}

// Per case: which testing note it came from, and what an existing test does
// not cover (rule C keeps a partly covered case in the checklist).
const formatCaseEvidence = (test) => {
  let md = ''
  const ids = Array.isArray(test.source_comment_ids) ? test.source_comment_ids.filter(Boolean) : []
  if (ids.length > 0) md += `**From testing notes:** comment ${ids.join(', ')}\n\n`
  if (test.unit_test_gap) md += `> 🧪 **Not covered by unit tests:** ${test.unit_test_gap}\n\n`
  return md
}

const formatCaseEvidenceJira = (test) => {
  let jira = ''
  const ids = Array.isArray(test.source_comment_ids) ? test.source_comment_ids.filter(Boolean) : []
  if (ids.length > 0) jira += `From testing notes: comment ${ids.join(', ')}\n\n`
  if (test.unit_test_gap) jira += `🧪 Not covered by unit tests: ${test.unit_test_gap}\n\n`
  return jira
}

// Rule-8 output: gaps that would break the ticket's goal but that no case
// covers. Deliberately not a checklist — these are not pass/fail items.
// Rules R and V: a result nothing consumes, and what a narrowing leaves behind.
export const RISK_KIND = {
  unconsumed_result: 'Result returned but never consumed',
  left_out: 'Left out by the change',
}

const formatRisksAndGaps = (plan) => {
  const gaps = Array.isArray(plan?.risks_and_gaps) ? plan.risks_and_gaps.filter(Boolean) : []
  if (gaps.length === 0) return ''
  let md = '## ⚠️ Risks / Gaps Observed\n\n'
  md += '_Not test cases and not counted toward pass/fail — gaps in the ticket itself, and follow-ups this change cannot fix._\n\n'
  gaps.forEach((g) => {
    if (typeof g === 'string') {
      md += `- ${g}\n`
      return
    }
    md += `- ${g.follow_up ? '**Follow-up, not counted:** ' : ''}${RISK_KIND[g.kind] ? `**${RISK_KIND[g.kind]}:** ` : ''}**${g.gap || 'Unnamed gap'}**\n`
    if (g.impact) md += `  - Impact: ${g.impact}\n`
    if (g.evidence) md += `  - Evidence: \`${g.evidence}\`\n`
    if (g.owner) md += `  - Owner: ${g.owner}\n`
    if (g.suggested_ticket) md += `  - Suggested ticket: ${g.suggested_ticket}\n`
    if (g.left_behind) md += `  - Left behind: ${g.left_behind}\n`
    if (g.matters_for_goal) md += `  - Matters for the goal: ${g.matters_for_goal}\n`
    if (g.how_to_see) md += `  - How to see it: ${g.how_to_see}\n`
  })
  return md + '\n'
}

const formatAcCoverageSummary = (coverage) => {
  if (!coverage || !coverage.tickets) return ''
  const entries = Object.entries(coverage.tickets).filter(
    ([, info]) => info && (info.total > 0 || (info.superseded?.length ?? 0) > 0)
  )
  if (entries.length === 0) return ''

  let md = '## Acceptance Criteria Coverage\n\n'
  entries.forEach(([key, info]) => {
    const covered = info.covered?.length ?? 0
    const total = info.total ?? 0
    const icon = covered === total ? '✅' : '⚠️'
    md += `- **${key}**: ${covered}/${total} ${icon}\n`
    if (info.uncovered && info.uncovered.length > 0) {
      info.uncovered.forEach((u) => {
        md += `    - ❌ \`${u.id}\` — ${u.text}\n`
      })
    }
  })
  md += '\n'
  return md
}

const formatSupersededAcs = (plan) => {
  const list = Array.isArray(plan.superseded_acs) ? plan.superseded_acs : []
  if (list.length === 0) return ''
  let md = '## 🔁 Superseded Acceptance Criteria\n\n'
  md += '_The newer ticket\'s AC overrides the older one; the older AC is intentionally not tested._\n\n'
  list.forEach((s) => {
    md += `- \`${s.loser_id}\` → \`${s.winner_id}\``
    if (s.reason) md += ` — ${s.reason}`
    md += '\n'
    if (s.loser_text) md += `    - Older: ${s.loser_text}\n`
    if (s.winner_text) md += `    - Newer: ${s.winner_text}\n`
  })
  md += '\n'
  return md
}

const formatGroundingWarnings = (plan) => {
  const list = Array.isArray(plan.grounding_warnings) ? plan.grounding_warnings : []
  if (list.length === 0) return ''
  let md = `## 🔍 UI Grounding Warnings (${list.length})\n\n`
  md += '_The model referenced these UI elements in test steps but could not verify them in the PR diff or testID reference. Confirm before running the tests._\n\n'
  list.forEach((w) => {
    md += `- \`${w.ac_id}\` — **${w.missing_element}**\n`
    md += `    - ${w.explanation}\n`
  })
  md += '\n'
  return md
}

// Every flagged case in the comment says "See UI Grounding Warnings." — so the
// comment has to carry the section, or the pointer leads nowhere. It used to be
// rendered only in the markdown export (plans 544, 548 and 550 posted 11, 4 and
// 3 warnings that no Jira reader ever saw). A ⚠️ heading, not the markdown's 🔍:
// the ADF builder splits sections on 🔍, and this is not a case section.
const formatGroundingWarningsJira = (plan) => {
  const list = Array.isArray(plan.grounding_warnings) ? plan.grounding_warnings : []
  if (list.length === 0) return ''
  let jira = `⚠️ UI GROUNDING WARNINGS (${list.length})\n\n`
  jira += 'Test steps reference these UI elements, but they could not be verified in the PR diff or testID reference. Confirm they exist before running the cases that name them.\n\n'
  list.forEach((w) => {
    jira += `  • \`${w.ac_id}\` — ${w.missing_element}: ${w.explanation}\n`
  })
  jira += '\n'
  return jira
}

// Pull together the LLM's "how to see it" orientation and the planner's
// walkthrough (Loom / screenshot / notes) into one normalized shape. Returns
// null when there's nothing worth showing, so callers can skip the section.
const collectUatGuide = (plan, walkthrough) => {
  const complexity = plan?.uat_complexity || null
  const summary = typeof plan?.how_to_see_it?.summary === 'string' ? plan.how_to_see_it.summary.trim() : ''
  const reason = typeof plan?.how_to_see_it?.reason === 'string' ? plan.how_to_see_it.reason.trim() : ''
  const loom = walkthrough?.loom_url?.trim() || ''
  const screenshots = (Array.isArray(walkthrough?.screenshots) ? walkthrough.screenshots : [])
    .map((s) => ({
      url: (s?.url || '').trim(),
      filename: (s?.filename || '').trim(),
    }))
    .filter((s) => s.url)
  const notes = walkthrough?.notes?.trim() || ''
  // What the UAT screen recording covers. Server-owned
  // (src/app/video_walkthrough.py) so this comment
  // and the UAT runner both describe the same recording.
  const wt = plan?.video_walkthrough
  const chapters = (Array.isArray(wt?.chapters) ? wt.chapters : [])
    .map((c) => ({
      title: typeof c?.title === 'string' ? c.title.trim() : '',
      startsChapter: c?.starts_chapter === true,
    }))
    .filter((c) => c.title)
  const videoSeconds = Number.isFinite(wt?.estimated_seconds) ? wt.estimated_seconds : 0
  const videoTruncated = wt?.truncated === true
  if (
    !summary && !reason && !loom && screenshots.length === 0 && !notes &&
    chapters.length === 0
  ) return null
  return {
    complexity, summary, reason, loom, screenshots, notes,
    chapters, videoSeconds, videoTruncated,
  }
}

// The recording's running order. Chapter starts are the cases whose
// precondition differs from the one before — that is where the app resets to a
// different starting state on screen, and a viewer who is not told reads it as
// a glitch. Only 47 of 297 plans share one precondition across every happy
// case, so this is the normal shape, not an edge case.
const formatVideoPlan = (g, { bullet, indent }) => {
  if (g.chapters.length === 0) return ''
  const mins = g.videoSeconds ? ` (~${Math.max(1, Math.round(g.videoSeconds / 60))} min)` : ''
  let out = `🎬 ${bullet ? '**Video should cover**' : 'VIDEO SHOULD COVER'}${mins}:\n`
  g.chapters.forEach((c) => {
    out += c.startsChapter ? `${indent}▸ ${c.title}\n` : `${indent}  ${c.title}\n`
  })
  if (g.videoTruncated) {
    out += `${indent}… later happy-path cases are past the recording budget — screenshots only.\n`
  }
  return `${out}\n`
}

// Markdown variant — prepended to the exported/downloaded plan.
const formatUatGuideMarkdown = (plan, walkthrough) => {
  const g = collectUatGuide(plan, walkthrough)
  if (!g) return ''
  const heading = g.complexity === 'high' ? '## 🧭 How to test this — start here' : '## 🧭 How to test this'
  let md = `${heading}\n\n`
  if (g.complexity) md += `**UAT complexity:** ${g.complexity}\n\n`
  if (g.summary) md += `${g.summary}\n\n`
  if (g.reason) md += `*Why it's tricky: ${g.reason}*\n\n`
  if (g.loom) md += `🎥 **Walkthrough:** ${g.loom}\n\n`
  md += formatVideoPlan(g, { bullet: true, indent: '' })
  if (g.screenshots.length > 0) {
    const label = g.screenshots.length === 1 ? 'Screenshot' : 'Screenshots'
    md += `📷 **${label}:**\n`
    for (const shot of g.screenshots) {
      md += shot.filename
        ? `- [${shot.filename}](${shot.url})\n`
        : `- ${shot.url}\n`
    }
    md += '\n'
  }
  if (g.notes) md += `**Setup / repro notes:**\n${g.notes}\n\n`
  md += '---\n\n'
  return md
}

// Plain-text variant — prepended to the Jira comment so the UAT assignee sees
// it first, above the test cases.
const formatUatGuideJira = (plan, walkthrough) => {
  const g = collectUatGuide(plan, walkthrough)
  if (!g) return ''
  const heading = g.complexity === 'high'
    ? '🧭 HOW TO TEST THIS — START HERE'
    : '🧭 HOW TO TEST THIS'
  let jira = `${heading}\n\n`
  if (g.complexity) jira += `UAT complexity: ${g.complexity.toUpperCase()}\n\n`
  if (g.summary) jira += `${g.summary}\n\n`
  if (g.reason) jira += `Why it's tricky: ${g.reason}\n\n`
  if (g.loom) jira += `🎥 Walkthrough: ${g.loom}\n\n`
  jira += formatVideoPlan(g, { bullet: false, indent: '  ' })
  if (g.screenshots.length > 0) {
    const label = g.screenshots.length === 1 ? 'Screenshot' : 'Screenshots'
    jira += `📷 ${label}:\n`
    for (const shot of g.screenshots) {
      jira += shot.filename
        ? `- ${shot.filename} — ${shot.url}\n`
        : `- ${shot.url}\n`
    }
    jira += '\n'
  }
  if (g.notes) jira += `Setup / repro notes:\n${g.notes}\n\n`
  jira += '════════════════════════════════════════════\n\n'
  return jira
}

// ─── source provenance ──────────────────────────────────────────────────────
// What the plan was derived from. A reader needs this to weigh every case in
// it: cases written from a merged PR describe shipped behaviour, cases written
// from an open one describe a proposal, and a PR that was closed unmerged
// describes nothing at all. Plans generated before the pipeline recorded
// provenance carry none, and render nothing here.

const PR_STATE_LABELS = {
  merged: 'merged',
  open: 'open — not yet merged',
  closed_unmerged: 'closed without merging — NOT used',
  unknown: 'state unconfirmed',
}

// A PR linked to the ticket but tagged with another ticket's key, set aside
// because the ticket has its own tagged PR (source_grounding.scope_to_ticket).
// SK-3325: SK-3355's unmerged PRs became cases and a deploy warning.
const SET_ASIDE_NOTE = "PRs marked “not this ticket's change” are linked to the ticket (they mention its key) but are tagged with another ticket. No case, build check or deploy warning rests on them."

const prLabel = (entry) => {
  const repo = entry.repository || ''
  const num = entry.number
  if (repo && num) return `${repo}#${num}`
  if (num) return `PR #${num}`
  return entry.url || entry.title || 'unidentified PR'
}

const shortSha = (sha) =>
  typeof sha === 'string' && sha.length >= 7 ? sha.slice(0, 7) : null

// A batch lists each ticket's PRs, and tickets in one batch usually share
// them — SK-2687's comment named digisign.sender.envelope#92 three times. An
// entry is dropped only when it would print an identical line.
const provenanceEntries = (plan) => {
  const entries = plan?.source_provenance?.pull_requests
  if (!Array.isArray(entries)) return []
  const seen = new Set()
  return entries.filter((e) => {
    const id = JSON.stringify([
      e?.url, e?.repository, e?.number, e?.state, e?.head_sha,
      e?.borrowed && e?.ticket_key, e?.used_as_grounding,
    ])
    if (seen.has(id)) return false
    seen.add(id)
    return true
  })
}

// A plan written from a ticket's ACs because it has no PR of its own. It has
// to say so at the top: SK-2627 had no plan at all, and a plan in its place
// that read like an ordinary one would hide that no code was checked.
const specOnlyMessage = (plan) => plan?.source_provenance?.spec_only?.message || ''

const formatProvenanceMarkdown = (plan) => {
  const entries = provenanceEntries(plan)
  const specOnly = specOnlyMessage(plan)
  if (entries.length === 0 && !specOnly) return ''
  let md = '## 🔗 Grounded in\n\n'
  if (specOnly) md += `> ⚠️ **Written from acceptance criteria.** ${specOnly}\n\n`
  if (plan.source_provenance.grounded_on_unmerged) {
    md += '> ⚠️ Part of this plan rests on code that has not merged. Those cases describe proposed behaviour and can drift as the PR changes.\n\n'
  }
  entries.forEach((e) => {
    const state = PR_STATE_LABELS[e.state] || e.state || 'unknown'
    const sha = shortSha(e.head_sha)
    md += `- ${e.url ? `[${prLabel(e)}](${e.url})` : prLabel(e)} — ${state}`
    if (e.borrowed && e.ticket_key) md += ` — from ${e.ticket_key}`
    const merge = e.state === 'merged' ? shortSha(e.merge_commit_sha) : null
    if (merge) md += ` @ merge \`${merge}\`${sha ? ` (head \`${sha}\`)` : ''}`
    else if (sha) md += ` @ \`${sha}\``
    if (e.state_at_generation) md += ` — was ${e.state_at_generation} when the plan was written; refreshed ${e.state_refreshed_at || ''}`.trimEnd()
    if (e.set_aside) md += ` — **not this ticket's change, not used**${e.set_aside_reason ? `: ${e.set_aside_reason}` : ''}`
    else if (!e.used_as_grounding) md += ' — **excluded**'
    md += '\n'
  })
  if (entries.some((e) => !e.used_as_grounding && !e.set_aside)) {
    md += '\n_Closed-unmerged pull requests were deliberately not used as source. Code that was abandoned cannot be tested._\n'
  }
  if (entries.some((e) => e.set_aside)) {
    md += `\n_${SET_ASIDE_NOTE}_\n`
  }
  const scopeNote = plan.source_provenance.ticket_scope?.note
  if (scopeNote) md += `\n> ⚠️ ${scopeNote}\n`
  const reread = groundingRereadLine(plan)
  if (reread) md += `\n${reread}\n`
  md += '\n'
  return md
}

// How many code claims the re-read before save checked and downgraded
// (source_provenance.grounding_verification, src/app/grounding_verification.py).
// Plus the re-check against rules Q–AL (source_provenance.plan_recheck,
// src/app/plan_recheck.py), and every downgrade one by one: a count alone
// told nobody which expected results not to trust.
const MAX_LISTED_DOWNGRADES = 40

export const rereadDowngrades = (plan) => {
  const out = []
  const v = plan?.source_provenance?.grounding_verification
  ;(Array.isArray(v?.downgraded_claims) ? v.downgraded_claims : []).forEach((d) => {
    const who = d.title ? `“${d.title}”` : (d.case_id || 'a case')
    out.push(`${who} — ${d.kind || 'claim'}: ${d.reason || 'did not match the cited code'}`)
  })
  const r = plan?.source_provenance?.plan_recheck
  ;(Array.isArray(r?.findings) ? r.findings : []).forEach((f) => {
    // Fixes are counted, not listed — except a corrected endpoint path (rule AI):
    // the tester must know the plan now calls a different path than the generator wrote.
    // So is a unit-test gap corrected by rule AP: the case's coverage changed.
    // A second-model review's rewrites are listed too (rule AU): the case now says something the generator did not write.
    if (f.action === 'fixed' && f.rule !== 'AP' && f.rule !== 'AU' && !(f.rule === 'AI' && /callable path is/.test(f.reason || ''))) return
    const who = f.title ? `“${f.title}”` : (f.section || 'the plan')
    const fixedVerb = f.rule === 'AP' ? 'unit-test gap corrected' : f.rule === 'AU' ? 'corrected by a second review' : 'endpoint path corrected'
    const markedVerb = f.rule === 'AU' ? 'flagged by a second review' : 'downgraded'
    const verb = f.action === 'moved' ? 'moved out of the graded cases' : f.action === 'fixed' ? fixedVerb
      : f.action === 'removed' ? 'removed from the code-vs-ticket table' : markedVerb
    out.push(`${who} — ${verb}: ${f.reason} (rule ${f.rule})`)
  })
  return out
}

export const groundingRereadLine = (plan) => {
  const v = plan?.source_provenance?.grounding_verification
  const r = plan?.source_provenance?.plan_recheck
  const hasV = v && typeof v === 'object'
  const hasR = r && typeof r === 'object' && (Array.isArray(r.findings) || Array.isArray(r.not_run))
  if (!hasV && !hasR) return ''
  const sentences = []
  if (hasV && v.error) {
    sentences.push(`⚠️ Grounding re-read did not run: ${v.error}. Labels, rules and citations below were not re-checked.`)
  } else if (hasV) {
    const parts = [`${v.checked || 0} code claim(s) re-read against the cited files`, `${v.downgraded || 0} downgraded to unverified`]
    if (v.unchecked) parts.push(`${v.unchecked} could not be re-read`)
    const blocked = Array.isArray(v.needs_client_equivalent_token) ? v.needs_client_equivalent_token.length : 0
    if (blocked) parts.push(`${blocked} case(s) need a client-equivalent token`)
    sentences.push(`Grounding re-read: ${parts.join(', ')}.`)
  }
  if (hasR) {
    const findings = Array.isArray(r.findings) ? r.findings : []
    const down = findings.filter((f) => f.action === 'downgraded' || f.action === 'marked' || f.action === 'removed').length
    const moved = findings.filter((f) => f.action === 'moved').length
    const fixed = findings.filter((f) => f.action === 'fixed').length
    let s = `${hasV ? 'Re-check' : 'Grounding re-read'} against the code (rules Q–AL): ${down} downgraded or marked, ${moved} moved out of the graded cases, ${fixed} fixed in place.`
    if (Array.isArray(r.not_run) && r.not_run.length > 0) s += ` ⚠️ Not checked: ${r.not_run.join('; ')}.`
    sentences.push(s)
  }
  const list = rereadDowngrades(plan)
  if (list.length > 0) {
    const shown = list.slice(0, MAX_LISTED_DOWNGRADES).map((d, i) => `(${i + 1}) ${d}`).join('; ')
    const more = list.length > MAX_LISTED_DOWNGRADES ? `; and ${list.length - MAX_LISTED_DOWNGRADES} more` : ''
    sentences.push(`Downgrades: ${shown}${more}.`)
  }
  return sentences.join(' ')
}

const formatProvenanceJira = (plan) => {
  const entries = provenanceEntries(plan)
  const specOnly = specOnlyMessage(plan)
  if (entries.length === 0 && !specOnly) return ''
  let jira = '🔗 GROUNDED IN\n\n'
  if (specOnly) jira += `⚠️ WRITTEN FROM ACCEPTANCE CRITERIA. ${specOnly}\n\n`
  if (plan.source_provenance.grounded_on_unmerged) {
    jira += '⚠️ Part of this plan rests on code that has not merged. Those cases describe proposed behaviour and can drift as the PR changes.\n\n'
  }
  entries.forEach((e) => {
    const state = PR_STATE_LABELS[e.state] || e.state || 'unknown'
    const sha = shortSha(e.head_sha)
    jira += `  • ${prLabel(e)} — ${state}`
    if (e.borrowed && e.ticket_key) jira += ` — from ${e.ticket_key}`
    const merge = e.state === 'merged' ? shortSha(e.merge_commit_sha) : null
    if (merge) jira += ` @ merge ${merge}${sha ? ` (head ${sha})` : ''}`
    else if (sha) jira += ` @ ${sha}`
    if (e.state_at_generation) jira += ` — was ${e.state_at_generation} when the plan was written; refreshed ${e.state_refreshed_at || ''}`.trimEnd()
    if (e.set_aside) jira += ` (not this ticket's change, not used${e.set_aside_reason ? `: ${e.set_aside_reason}` : ''})`
    else if (!e.used_as_grounding) jira += ' (excluded)'
    if (e.url) jira += `\n    ${e.url}`
    jira += '\n'
  })
  if (entries.some((e) => !e.used_as_grounding && !e.set_aside)) {
    jira += '\nClosed-unmerged pull requests were deliberately not used as source. Code that was abandoned cannot be tested.\n'
  }
  if (entries.some((e) => e.set_aside)) {
    jira += `\n${SET_ASIDE_NOTE}\n`
  }
  const scopeNote = plan.source_provenance.ticket_scope?.note
  if (scopeNote) jira += `\n⚠️ ${scopeNote}\n`
  const reread = groundingRereadLine(plan)
  if (reread) jira += `\n${reread}\n`
  jira += '\n════════════════════════════════════════════\n\n'
  return jira
}

// ─── no implementation found ────────────────────────────────────────────────
// Replaces the plan entirely when nothing grounds it. Names where we looked,
// because "no plan" on its own reads as a bot failure rather than as a
// missing PR.

const formatNoSourceMarkdown = (plan, ticketData) => {
  let md = `# Test Plan: ${ticketData?.key || plan.ticket_key || ''}\n\n`
  if (ticketData?.summary) md += `## ${ticketData.summary}\n\n`
  md += '## 🚫 No implementation found — no plan generated\n\n'
  md += `${plan.no_source_message || ''}\n\n`
  const searched = Array.isArray(plan.searched) ? plan.searched : []
  if (searched.length > 0) {
    md += '**Searched:**\n\n'
    searched.forEach((item) => { md += `- ${item}\n` })
    md += '\n'
  }
  md += formatProvenanceMarkdown(plan)
  return md
}

const formatNoSourceJira = (plan) => {
  let jira = '🚫 NO IMPLEMENTATION FOUND — NO PLAN GENERATED\n\n'
  jira += `${plan.no_source_message || ''}\n\n`
  const searched = Array.isArray(plan.searched) ? plan.searched : []
  if (searched.length > 0) {
    jira += 'Searched:\n'
    searched.forEach((item) => { jira += `  • ${item}\n` })
    jira += '\n'
  }
  jira += formatProvenanceJira(plan)
  return jira
}

// ─── needs-spec quarantine ──────────────────────────────────────────────────
// Cases the pipeline could not trace to any source. Kept visible so nothing is
// silently dropped, but held outside the numbered sections and marked
// explicitly non-gradeable: before this section existed they were numbered
// alongside verified cases and testers graded them like everything else.

const needsSpecCases = (plan) =>
  Array.isArray(plan?.needs_spec_cases) ? plan.needs_spec_cases : []

const NEEDS_SPEC_BLURB =
  'Not test cases. Neither the UI these describe nor their expected results could be traced to the linked code, so they cannot be marked pass or fail. Confirm the intended behaviour, then regenerate.'

const formatNeedsSpecMarkdown = (plan) => {
  const cases = needsSpecCases(plan)
  if (cases.length === 0) return ''
  let md = `## 🚧 Needs spec — not verifiable from source (${cases.length})\n\n`
  md += `_${NEEDS_SPEC_BLURB}_\n\n`
  cases.forEach((test, index) => {
    md += `${index + 1}. **${typeof test.title === 'string' ? test.title : JSON.stringify(test.title)}**\n`
    if (test.needs_spec_reason) md += `   - ${test.needs_spec_reason}\n`
  })
  md += '\n'
  return md
}

const formatNeedsSpecJira = (plan) => {
  const cases = needsSpecCases(plan)
  if (cases.length === 0) return ''
  let jira = `🚧 NEEDS SPEC — NOT VERIFIABLE FROM SOURCE (${cases.length})\n\n`
  jira += `${NEEDS_SPEC_BLURB}\n\n`
  cases.forEach((test, index) => {
    jira += `${index + 1}. ${typeof test.title === 'string' ? test.title : JSON.stringify(test.title)}\n`
    if (test.needs_spec_reason) jira += `   ${test.needs_spec_reason}\n`
  })
  jira += '\n'
  return jira
}

// ─── outside the UAT checklist (plan shape v2) ──────────────────────────────
// What the plan itself concluded a tester cannot grade
// (src/app/case_disposition.py): behaviour nothing in the product reaches,
// behaviour that existed before the change, and regression lines that cite no
// changed code. None of it has a case id, and none of it counts towards the
// checklist or the progress key. Plans stored before shape v2 have none of
// these lists; their cases render where they always did.

const listOf = (plan, key) => (Array.isArray(plan?.[key]) ? plan[key] : [])

export const outOfUatSections = (plan) => ({
  codeReview: listOf(plan, 'code_review_checks'),
  preExisting: listOf(plan, 'pre_existing_behaviour'),
  lowConfidence: listOf(plan, 'regression_low_confidence'),
  securityExploratory: listOf(plan, 'security_exploratory'),
})

export const CODE_REVIEW_BLURB =
  'Not UAT cases. The plan found that a tester cannot grade these in the product (nothing a tester does produces the condition, or the result cannot be checked against the shipped code), so they cannot pass or fail in UAT. Verify each in code review or with the suggested unit test.'
export const PRE_EXISTING_BLURB =
  'Behaviour that existed before this change and that it did not touch. Shown for context; a result here is not a pass or fail for this ticket.'
export const SECURITY_EXPLORATORY_BLURB =
  'Not UAT cases and not counted. Authorization checks for this product that run outside the checklist (`testplan authz-check`), and open items to re-check. Results are recorded on the UAT run; any finding goes to Ram privately, never here.'
export const LOW_CONFIDENCE_BLURB =
  'Regression ideas that cite no file the change touched and no call site of changed code, or whose feature does not reach the code the change touched. Kept out of the core checklist; check one only if you know why it is at risk.'

const titleText = (t) => (typeof t === 'string' ? t : JSON.stringify(t))

const formatOutOfUatMarkdown = (plan) => {
  const { codeReview, preExisting, lowConfidence, securityExploratory } = outOfUatSections(plan)
  let md = ''
  if (codeReview.length > 0) {
    md += `## 🔍 Verify by Code Review / Unit Test (${codeReview.length})\n\n_${CODE_REVIEW_BLURB}_\n\n`
    codeReview.forEach((c, i) => {
      md += `${i + 1}. **${titleText(c.title)}**\n`
      if (c.why_not_uat) md += `   - Why not UAT: ${c.why_not_uat}\n`
      if (c.what_to_verify) md += `   - Verify: ${c.what_to_verify}\n`
      if (c.suggested_test) md += `   - Suggested test: ${c.suggested_test}\n`
      if (c.code_refs?.length) md += `   - Code: ${c.code_refs.map((r) => `\`${r}\``).join(', ')}\n`
      if (c.owner) md += `   - Owner: ${c.owner}\n`
    })
    md += '\n'
  }
  if (preExisting.length > 0) {
    md += `## 📎 Pre-existing Behaviour — Notes (${preExisting.length})\n\n_${PRE_EXISTING_BLURB}_\n\n`
    preExisting.forEach((c, i) => {
      md += `${i + 1}. **${titleText(c.title)}**\n`
      if (c.note && c.note !== c.title) md += `   - ${c.note}\n`
      if (c.code_refs?.length) md += `   - Code: ${c.code_refs.map((r) => `\`${r}\``).join(', ')}\n`
    })
    md += '\n'
  }
  if (lowConfidence.length > 0) {
    md += `## 🌫️ Low-confidence Regression Ideas (${lowConfidence.length})\n\n_${LOW_CONFIDENCE_BLURB}_\n\n`
    lowConfidence.forEach((c) => { md += `- ${c.line}\n` })
    md += '\n'
  }
  if (securityExploratory.length > 0) {
    md += `## 🛡️ Security Exploratory (${securityExploratory.length})\n\n_${SECURITY_EXPLORATORY_BLURB}_\n\n`
    securityExploratory.forEach((c) => {
      md += `- **[${c.product}] ${titleText(c.title)}**: ${c.check}${c.how ? ` (\`${c.how}\`)` : ''}\n`
    })
    md += '\n'
  }
  return md
}

const formatOutOfUatJira = (plan) => {
  const { codeReview, preExisting, lowConfidence, securityExploratory } = outOfUatSections(plan)
  let jira = ''
  if (codeReview.length > 0) {
    jira += `🔍 VERIFY BY CODE REVIEW / UNIT TEST (${codeReview.length})\n\n${CODE_REVIEW_BLURB}\n\n`
    codeReview.forEach((c, i) => {
      jira += `${i + 1}. ${titleText(c.title)}\n`
      if (c.why_not_uat) jira += `   Why not UAT: ${c.why_not_uat}\n`
      if (c.what_to_verify) jira += `   Verify: ${c.what_to_verify}\n`
      if (c.suggested_test) jira += `   Suggested test: ${c.suggested_test}\n`
      if (c.code_refs?.length) jira += `   Code: ${c.code_refs.join(', ')}\n`
    })
    jira += '\n'
  }
  if (preExisting.length > 0) {
    jira += `📎 PRE-EXISTING BEHAVIOUR — NOTES (${preExisting.length})\n\n${PRE_EXISTING_BLURB}\n\n`
    preExisting.forEach((c, i) => {
      jira += `${i + 1}. ${titleText(c.title)}\n`
      if (c.note && c.note !== c.title) jira += `   ${c.note}\n`
    })
    jira += '\n'
  }
  if (lowConfidence.length > 0) {
    jira += `🌫️ LOW-CONFIDENCE REGRESSION IDEAS (${lowConfidence.length})\n\n${LOW_CONFIDENCE_BLURB}\n\n`
    lowConfidence.forEach((c) => { jira += `  • ${c.line}\n` })
    jira += '\n'
  }
  if (securityExploratory.length > 0) {
    jira += `🛡️ SECURITY EXPLORATORY (${securityExploratory.length})\n\n${SECURITY_EXPLORATORY_BLURB}\n\n`
    securityExploratory.forEach((c) => { jira += `  • [${c.product}] ${titleText(c.title)}: ${c.check}\n` })
    jira += '\n'
  }
  return jira
}

// Cases written against a PR that has not merged, flagged inline so a tester
// who hits a mismatch knows the code may simply have moved on.
const formatUnmergedGrounding = (test) => {
  if (!test.grounded_in_unmerged) return ''
  return '> ⚠️ **Grounded in unmerged code** — the PR behind this case has not landed. Confirm it is still current before treating a failure as a defect.\n\n'
}

const formatUnmergedGroundingJira = (test) => {
  if (!test.grounded_in_unmerged) return ''
  return '⚠️ Grounded in unmerged code — the PR behind this case has not landed; confirm it is still current before treating a failure as a defect.\n\n'
}

export const formatTestPlanAsMarkdown = (plan, ticketData, walkthrough = null) => {
  // Nothing grounded this ticket, so there is no plan to render — only the
  // report of what was searched for.
  if (plan?.no_source) return formatNoSourceMarkdown(plan, ticketData)

  let markdown = `# Test Plan: ${ticketData.key}\n\n`
  markdown += `## ${ticketData.summary}\n\n`

  const hasAcs = planHasAnyAcs(plan)

  markdown += formatDisagreementsMarkdown(plan)
  markdown += formatPrStateRefreshMarkdown(plan)
  markdown += formatEvidenceMarkdown(plan)
  markdown += formatUatGuideMarkdown(plan, walkthrough)
  markdown += formatProvenanceMarkdown(plan)
  markdown += formatAcCoverageSummary(plan.ac_coverage)
  markdown += formatSupersededAcs(plan)
  markdown += formatGroundingWarnings(plan)

  const happyPathCases = uncovered(plan.happy_path)
  if (happyPathCases.length > 0) {
    markdown += '## ✅ Happy Path Test Cases\n\n'
    happyPathCases.forEach((test, index) => {
      markdown += `### ${index + 1}. \`${caseId('happy_path', index)}\` ${test.title}`
      if (test.priority) {
        const emoji = test.priority === 'critical' ? '🔴' : test.priority === 'high' ? '🟡' : '🟢'
        markdown += ` ${emoji} *${test.priority}*`
      }
      markdown += '\n\n'
      markdown += formatNeedsVerification(test)
      markdown += formatUnmergedGrounding(test)
      if (test.preconditions) {
        markdown += `**Preconditions:** ${test.preconditions}\n\n`
      }
      if (test.steps && test.steps.length > 0) {
        markdown += '**Steps:**\n'
        test.steps.forEach((step, stepIndex) => {
          markdown += `${stepIndex + 1}. ${step}\n`
        })
        markdown += '\n'
      }
      if (test.expected) {
        markdown += `**Expected Result:** ${test.expected}\n\n`
      }
      if (test.test_data) {
        markdown += `**Test Data:** ${test.test_data}\n\n`
      }
      markdown += formatDataShape(test)
      markdown += formatSurface(test)
      markdown += formatExpectedVerification(test)
      markdown += formatCaseEvidence(test)
      markdown += formatCoversAcs(test)
      markdown += formatGroundedIn(test, hasAcs)
    })
  }

  const edgeCases = uncovered(plan.edge_cases)
  if (edgeCases.length > 0) {
    markdown += '## 🔍 Edge Cases & Error Scenarios\n\n'
    edgeCases.forEach((test, index) => {
      markdown += `### ${index + 1}. \`${caseId('edge_cases', index)}\` ${test.title}`
      if (test.priority) {
        const emoji = test.priority === 'critical' ? '🔴' : test.priority === 'high' ? '🟡' : '🟢'
        markdown += ` ${emoji} *${test.priority}*`
      }
      if (test.category) {
        markdown += ` [${test.category}]`
      }
      markdown += '\n\n'
      markdown += formatNeedsVerification(test)
      markdown += formatUnmergedGrounding(test)
      if (test.preconditions) {
        markdown += `**Preconditions:** ${test.preconditions}\n\n`
      }
      if (test.steps && test.steps.length > 0) {
        markdown += '**Steps:**\n'
        test.steps.forEach((step, stepIndex) => {
          markdown += `${stepIndex + 1}. ${step}\n`
        })
        markdown += '\n'
      }
      if (test.expected) {
        markdown += `**Expected Result:** ${test.expected}\n\n`
      }
      if (test.test_data) {
        markdown += `**Test Data:** ${test.test_data}\n\n`
      }
      markdown += formatDataShape(test)
      markdown += formatSurface(test)
      markdown += formatExpectedVerification(test)
      markdown += formatCaseEvidence(test)
      markdown += formatCoversAcs(test)
      markdown += formatGroundedIn(test, hasAcs)
    })
  }

  const integrationTests = uncovered(plan.integration_tests)
  if (integrationTests.length > 0) {
    markdown += '## 🔗 Integration & Backend Tests\n\n'
    integrationTests.forEach((test, index) => {
      const titlePrefix = test.cross_project ? '[Cross-project] ' : ''
      markdown += `### ${index + 1}. \`${caseId('integration_tests', index)}\` ${titlePrefix}${test.title}`
      if (test.priority) {
        const emoji = test.priority === 'critical' ? '🔴' : test.priority === 'high' ? '🟡' : '🟢'
        markdown += ` ${emoji} *${test.priority}*`
      }
      markdown += '\n\n'
      markdown += formatNeedsVerification(test)
      markdown += formatUnmergedGrounding(test)
      if (test.cross_project && test.seam) {
        const producer = test.seam.producer_repo || '?'
        const consumer = test.seam.consumer_repo || '?'
        const ident = test.seam.identifier ? ` — \`${test.seam.identifier}\`` : ''
        const verified = test.seam.verified === false ? ' (suspected)' : ''
        markdown += `**Seam:** ${producer} → ${consumer}${ident}${verified}\n\n`
      }
      if (test.preconditions) {
        markdown += `**Preconditions:** ${test.preconditions}\n\n`
      }
      if (test.steps && test.steps.length > 0) {
        markdown += '**Steps:**\n'
        test.steps.forEach((step, stepIndex) => {
          markdown += `${stepIndex + 1}. ${step}\n`
        })
        markdown += '\n'
      }
      if (test.expected) {
        markdown += `**Expected Result:** ${test.expected}\n\n`
      }
      if (test.test_data) {
        markdown += `**Test Data:** ${test.test_data}\n\n`
      }
      markdown += formatDataShape(test)
      markdown += formatSurface(test)
      markdown += formatExpectedVerification(test)
      markdown += formatCaseEvidence(test)
      markdown += formatCoversAcs(test)
      markdown += formatGroundedIn(test, hasAcs)
    })
  }

  const securityTests = uncovered(plan.security_negative_tests)
  if (securityTests.length > 0) {
    markdown += '## 🔐 Security Negative Tests\n\n'
    markdown += '_API-level. Run these with curl, Postman or a Playwright request context — not through the app UI, which cannot send an absent token or another sender\u2019s record id. One case is one principal on one protocol; they are deliberately not merged._\n\n'
    securityTests.forEach((test, index) => {
      markdown += `### ${index + 1}. \`${caseId('security_negative_tests', index)}\` ${test.title}`
      if (test.priority) {
        const emoji = test.priority === 'critical' ? '🔴' : test.priority === 'high' ? '🟡' : '🟢'
        markdown += ` ${emoji} *${test.priority}*`
      }
      // The raw enum key, trailing — exactly how `edge_cases` prints its
      // category. A pretty label here would not survive adoption: the parser
      // strips one trailing bracket token and stores it, and mapping a label
      // back to its key would mean a second copy of this table on the server.
      if (test.security_category) {
        markdown += ` [${test.security_category}]`
      }
      markdown += '\n\n'
      markdown += formatNeedsVerification(test)
      markdown += formatUnmergedGrounding(test)
      markdown += formatPersona(test)
      markdown += formatRequest(test)
      if (test.preconditions) {
        markdown += `**Preconditions:** ${test.preconditions}\n\n`
      }
      if (test.steps && test.steps.length > 0) {
        markdown += '**Steps:**\n'
        test.steps.forEach((step, stepIndex) => {
          markdown += `${stepIndex + 1}. ${step}\n`
        })
        markdown += '\n'
      }
      if (test.expected) {
        markdown += `**Expected Result:** ${test.expected}\n\n`
      }
      if (test.test_data) {
        markdown += `**Test Data:** ${test.test_data}\n\n`
      }
      markdown += formatDataShape(test)
      markdown += formatSurface(test)
      markdown += formatExpectedVerification(test)
      markdown += formatCaseEvidence(test)
      markdown += formatCoversAcs(test)
      markdown += formatGroundedIn(test, hasAcs)
    })
  }

  if (plan.regression_checklist && plan.regression_checklist.length > 0) {
    markdown += '## 🔄 Regression Checklist\n\n'
    plan.regression_checklist.forEach((item, index) => {
      markdown += `- \`${caseId('regression_checklist', index)}\` ${item}\n`
    })
    markdown += '\n'
  }

  markdown += formatRisksAndGaps(plan)

  markdown += formatNeedsSpecMarkdown(plan)
  markdown += formatOutOfUatMarkdown(plan)

  const coveredCases = collectCoveredCasesWithOrigin(plan)
  if (coveredCases.length > 0) {
    markdown += `## 🧪 Already Covered by Unit Tests (${coveredCases.length})\n\n`
    markdown += '_Exercised by existing automated tests, so they are optional — they do not count towards the checklist. They are still addressable: a tester who verifies one live can record it under the id below._\n\n'
    coveredCases.forEach(({ test, section }, index) => {
      markdown += `${index + 1}. \`${caseId(COVERED_SECTION_KEY, index)}\` **${typeof test.title === 'string' ? test.title : JSON.stringify(test.title)}**`
      markdown += ` _(from ${section})_`
      if (test.unit_test_ref) markdown += ` — \`${test.unit_test_ref}\``
      markdown += '\n'
    })
    markdown += '\n'
  }

  return markdown
}

export const formatBugAnalysisAsMarkdown = (analysis) => {
  const isMulti = Array.isArray(analysis.ticket_keys)
  const ticketLabel = isMulti ? analysis.ticket_keys.join(', ') : analysis.ticket_key

  let md = `# Bug Lens Analysis: ${ticketLabel}\n\n`
  const fixStatus = analysis.fix_status || (analysis.is_fixed ? 'fixed' : 'not_fixed')
  const statusLabel = {
    fixed: '✅ Fixed',
    in_testing: '🧪 In testing — fix awaiting QA',
    not_fixed: '⚠️ Not yet fixed',
  }[fixStatus] || '⚠️ Not yet fixed'
  md += `**Status:** ${statusLabel}\n\n`

  if (analysis.is_regression != null) {
    md += `**Regression:** ${analysis.is_regression ? '🔁 Yes — this was previously working' : '🆕 No — feature was never functional'}\n`
    if (analysis.is_regression && analysis.regression_introduced_by) {
      md += `**Introduced by:** ${analysis.regression_introduced_by}\n`
    }
    md += '\n'
  }

  md += `## Bug Summary\n\n${analysis.bug_summary}\n\n`

  md += `## Root Cause\n\n`
  md += analysis.root_cause
    ? `${analysis.root_cause}\n\n`
    : `*No code diff available — root cause derived from ticket description only.*\n\n`

  if (analysis.affected_flow && analysis.affected_flow.length > 0) {
    md += `## Affected Flow\n\n`
    analysis.affected_flow.forEach((step, i) => {
      const clean = step.replace(/^\s*\d+[.)]\s+/, '')
      md += `${i + 1}. ${clean}\n`
    })
    md += '\n'
  }

  if (analysis.scope_of_impact && analysis.scope_of_impact.length > 0) {
    md += `## Scope of Impact\n\n`
    analysis.scope_of_impact.forEach(item => { md += `- ${item}\n` })
    md += '\n'
  }

  if (analysis.code_evidence && analysis.code_evidence.length > 0) {
    const withHits = analysis.code_evidence.filter(e => e.usages && e.usages.length > 0)
    md += `## Code Evidence\n\n`
    if (withHits.length === 0) {
      md += `_Searched for the suspected symbols but none were found in the candidate repos — the bug may live in a different repo, or the suspects were off. Verify the repo mapping and the symbol names before acting._\n\n`
    } else {
      md += `Places the suspected symbols actually appear in the repo — verify before acting.\n\n`
      withHits.forEach(entry => {
        md += `### \`${entry.suspect}\` in \`${entry.repo}\`\n\n`
        entry.usages.forEach(u => {
          const url = encodeURI(`https://github.com/${entry.repo}/blob/${u.ref}/${u.path}`) + `#L${u.line}`
          md += `- [\`${u.path}:${u.line}\`](${url})`
          if (u.snippet) {
            const safeSnippet = u.snippet.replace(/`/g, "'")
            md += ` — \`${safeSnippet}\``
          }
          md += '\n'
        })
        md += '\n'
      })
    }
  }

  if (analysis.blame_evidence && analysis.blame_evidence.length > 0) {
    md += `## Blame Trail\n\n`
    md += `\`git blame\` on the suspected defect site — the commit that introduced the current line and the PR it landed in. Verify before acting.\n\n`
    analysis.blame_evidence.forEach(b => {
      const fileUrl = b.repo
        ? encodeURI(`https://github.com/${b.repo}/blob/${b.commit_sha || 'HEAD'}/${b.path}`) + `#L${b.line}`
        : null
      const anchor = b.symbol ? `\`${b.symbol}\` — ` : ''
      const loc = fileUrl ? `[\`${b.path}:${b.line}\`](${fileUrl})` : `\`${b.path}:${b.line}\``
      md += `- ${anchor}${loc} in \`${b.repo || 'unknown-repo'}\`\n`
      if (b.commit_sha) {
        const short = b.commit_short || b.commit_sha.slice(0, 8)
        const commitUrl = `https://github.com/${b.repo}/commit/${b.commit_sha}`
        md += `  - Introduced by [\`${short}\`](${commitUrl})`
        if (b.commit_message) md += ` — ${b.commit_message}`
        md += '\n'
        if (b.pr_url) {
          md += `  - [PR #${b.pr_number}${b.pr_title ? ` — ${b.pr_title}` : ''}](${b.pr_url})\n`
        }
        const meta = [b.author_name, b.commit_date ? String(b.commit_date).slice(0, 10) : null].filter(Boolean).join(' · ')
        if (meta) md += `  - ${meta}\n`
      } else if (b.notes) {
        md += `  - _${b.notes}_\n`
      }
    })
    md += '\n'
  }

  if (analysis.why_tests_miss) {
    md += `## Why Tests Don't Catch This\n\n${analysis.why_tests_miss}\n\n`
  }

  if (fixStatus === 'fixed' || fixStatus === 'in_testing') {
    md += `## Fix Explanation\n\n`
    md += analysis.fix_explanation ? `${analysis.fix_explanation}\n\n` : `*No fix details available.*\n\n`
    if (fixStatus === 'in_testing') {
      md += `_The code change is in but QA hasn't validated it yet — confirm the fix behaves correctly before closing the ticket._\n\n`
    }
  }

  if (analysis.open_questions && analysis.open_questions.length > 0) {
    md += `## Open Questions\n\n`
    analysis.open_questions.forEach(q => { md += `- ${q}\n` })
    md += '\n'
  }

  if (analysis.assumptions && analysis.assumptions.length > 0) {
    md += `## Assumptions\n\n`
    analysis.assumptions.forEach(a => { md += `- ${a}\n` })
    md += '\n'
  }

  if (fixStatus === 'not_fixed' && analysis.fix_complexity) {
    md += `## Fix Complexity\n\n`
    md += `**Complexity:** ${analysis.fix_complexity.charAt(0).toUpperCase() + analysis.fix_complexity.slice(1)}`
    if (analysis.fix_effort_estimate) {
      md += ` — **Estimated effort:** ${analysis.fix_effort_estimate}`
    }
    md += '\n\n'
    if (analysis.fix_complexity_reasoning) {
      md += `${analysis.fix_complexity_reasoning}\n\n`
    }
  }

  if (analysis.regression_tests && analysis.regression_tests.length > 0) {
    md += `## Regression Tests\n\n`
    analysis.regression_tests.forEach(test => { md += `- ${test}\n` })
    md += '\n'
  }

  if (analysis.similar_patterns && analysis.similar_patterns.length > 0) {
    md += `## Similar Bug Patterns to Watch\n\n`
    analysis.similar_patterns.forEach(pattern => { md += `- ${pattern}\n` })
    md += '\n'
  }

  return md
}

const formatSurfaceJira = (test) => {
  const bits = []
  if (typeof test.surface === 'string' && test.surface.trim()) {
    bits.push(SURFACE_LABELS[test.surface] || test.surface)
  }
  if (typeof test.credentials === 'string' && test.credentials.trim()) {
    bits.push(`credentials: ${test.credentials.trim()}`)
  }
  if (typeof test.environment === 'string' && test.environment.trim()) {
    bits.push(`environment: ${test.environment.trim()}`)
  }
  return (bits.length > 0 ? `Runs on: ${bits.join(' · ')}\n\n` : '') + formatClientTokenJira(test)
}

const formatExpectedVerificationJira = (test) =>
  (howToVerify(test) ? `How to verify: ${howToVerify(test)}\n\n` : '') +
  (mechanismNote(test) ? `${MECHANISM_LABEL}: ${mechanismNote(test)}\n\n` : '') +
  formatLogicClaims(test, true) + formatRejectionTraces(test, true) + formatExpectedVerificationJiraOnly(test)

const formatExpectedVerificationJiraOnly = (test) => {
  if (test.expected_verified === true) {
    const src = typeof test.expected_source === 'string' && test.expected_source.trim()
      ? test.expected_source.trim()
      : 'source not cited'
    return `Expected verified against: ${src}\n\n`
  }
  if (test.expected_verified === false && test.expected_verification_downgraded) {
    const src = typeof test.expected_source === 'string' && test.expected_source.trim()
      ? ` against ${test.expected_source.trim()}` : ''
    return `⚠️ Unverified — downgraded on re-read. The plan claimed this was verified${src}, but it ${test.expected_verification_downgraded}. Confirm against the code before treating a failure as a defect.\n\n`
  }
  if (test.expected_verified === false) {
    return '⚠️ Unverified — assumption. This expected result was not read from the implementation; confirm against the code before treating a failure as a defect.\n\n'
  }
  return ''
}

export const formatTestPlanAsJira = (plan, walkthrough = null) => {
  if (plan?.no_source) return formatNoSourceJira(plan)

  let jira = ''

  jira += formatDisagreementsJira(plan)
  jira += formatPrStateRefreshJira(plan)
  jira += formatEvidenceJira(plan)
  jira += formatUatGuideJira(plan, walkthrough)
  jira += formatProvenanceJira(plan)
  jira += formatGroundingWarningsJira(plan)

  const happyPathCases = uncovered(plan.happy_path)
  if (happyPathCases.length > 0) {
    jira += '✅ HAPPY PATH TEST CASES\n\n'
    happyPathCases.forEach((test, index) => {
      let title = `**${index + 1}. [${caseId('happy_path', index)}] ${test.title}`
      if (test.priority) {
        const emoji = test.priority === 'critical' ? '🔴' : test.priority === 'high' ? '🟡' : '🟢'
        title += ` ${emoji} ${test.priority.toUpperCase()}`
      }
      title += '**'
      jira += `${title}\n\n`
      if (test.needs_manual_verification) {
        jira += '⚠️ Needs manual verification — AC element not found in PR diff/testID reference. See UI Grounding Warnings.\n\n'
      }
      jira += formatUnmergedGroundingJira(test)
      if (test.preconditions) {
        jira += `Preconditions: ${test.preconditions}\n\n`
      }
      if (test.steps && test.steps.length > 0) {
        jira += 'Steps:\n'
        test.steps.forEach((step, stepIndex) => {
          jira += `${stepIndex + 1}. ${step}\n`
        })
        jira += '\n'
      }
      if (test.expected) {
        jira += `Expected Result: ${test.expected}\n\n`
      }
      if (test.test_data) {
        jira += `Test Data: ${test.test_data}\n\n`
      }
      jira += formatDataShapeJira(test)
      jira += formatSurfaceJira(test)
      jira += formatExpectedVerificationJira(test)
      jira += formatCaseEvidenceJira(test)
      jira += '────────────────────────────────────────────\n\n'
    })
  }

  const edgeCases = uncovered(plan.edge_cases)
  if (edgeCases.length > 0) {
    jira += '🔍 EDGE CASES & ERROR SCENARIOS\n\n'
    edgeCases.forEach((test, index) => {
      let title = `**${index + 1}. [${caseId('edge_cases', index)}] ${test.title}`
      if (test.priority) {
        const emoji = test.priority === 'critical' ? '🔴' : test.priority === 'high' ? '🟡' : '🟢'
        title += ` ${emoji} ${test.priority.toUpperCase()}`
      }
      if (test.category) {
        title += ` [${test.category}]`
      }
      title += '**'
      jira += `${title}\n\n`
      if (test.needs_manual_verification) {
        jira += '⚠️ Needs manual verification — AC element not found in PR diff/testID reference. See UI Grounding Warnings.\n\n'
      }
      jira += formatUnmergedGroundingJira(test)
      if (test.preconditions) {
        jira += `Preconditions: ${test.preconditions}\n\n`
      }
      if (test.steps && test.steps.length > 0) {
        jira += 'Steps:\n'
        test.steps.forEach((step, stepIndex) => {
          jira += `${stepIndex + 1}. ${step}\n`
        })
        jira += '\n'
      }
      if (test.expected) {
        jira += `Expected Result: ${test.expected}\n\n`
      }
      if (test.test_data) {
        jira += `Test Data: ${test.test_data}\n\n`
      }
      jira += formatDataShapeJira(test)
      jira += formatSurfaceJira(test)
      jira += formatExpectedVerificationJira(test)
      jira += formatCaseEvidenceJira(test)
      jira += '────────────────────────────────────────────\n\n'
    })
  }

  const integrationTests = uncovered(plan.integration_tests)
  if (integrationTests.length > 0) {
    jira += '🔗 INTEGRATION & BACKEND TESTS\n\n'
    integrationTests.forEach((test, index) => {
      let title = `**${index + 1}. [${caseId('integration_tests', index)}] ${test.title}`
      if (test.priority) {
        const emoji = test.priority === 'critical' ? '🔴' : test.priority === 'high' ? '🟡' : '🟢'
        title += ` ${emoji} ${test.priority.toUpperCase()}`
      }
      title += '**'
      jira += `${title}\n\n`
      if (test.needs_manual_verification) {
        jira += '⚠️ Needs manual verification — AC element not found in PR diff/testID reference. See UI Grounding Warnings.\n\n'
      }
      jira += formatUnmergedGroundingJira(test)
      if (test.preconditions) {
        jira += `Preconditions: ${test.preconditions}\n\n`
      }
      if (test.steps && test.steps.length > 0) {
        jira += 'Steps:\n'
        test.steps.forEach((step, stepIndex) => {
          jira += `${stepIndex + 1}. ${step}\n`
        })
        jira += '\n'
      }
      if (test.expected) {
        jira += `Expected Result: ${test.expected}\n\n`
      }
      if (test.test_data) {
        jira += `Test Data: ${test.test_data}\n\n`
      }
      jira += formatDataShapeJira(test)
      jira += formatSurfaceJira(test)
      jira += formatExpectedVerificationJira(test)
      jira += formatCaseEvidenceJira(test)
      jira += '────────────────────────────────────────────\n\n'
    })
  }

  const securityTests = uncovered(plan.security_negative_tests)
  if (securityTests.length > 0) {
    jira += '🔐 SECURITY NEGATIVE TESTS\n\n'
    jira += 'API-level — run with curl/Postman/a Playwright request context, not the app UI. One principal and one protocol per case, on purpose.\n\n'
    securityTests.forEach((test, index) => {
      let title = `**${index + 1}. [${caseId('security_negative_tests', index)}] ${test.title}`
      if (test.priority) {
        const emoji = test.priority === 'critical' ? '🔴' : test.priority === 'high' ? '🟡' : '🟢'
        title += ` ${emoji} ${test.priority.toUpperCase()}`
      }
      if (test.security_category) {
        title += ` [${test.security_category}]`
      }
      title += '**'
      jira += `${title}\n\n`
      if (test.needs_manual_verification) {
        jira += '⚠️ Needs manual verification — element not found in PR diff/testID reference. See UI Grounding Warnings.\n\n'
      }
      jira += formatUnmergedGroundingJira(test)
      if (typeof test.persona === 'string' && test.persona.trim()) {
        jira += `Runs as: ${PERSONA_LABELS[test.persona] || test.persona}\n\n`
      }
      const req = test.request
      if (req && typeof req === 'object') {
        const method = typeof req.method === 'string' ? req.method.trim() : ''
        const route = typeof req.route === 'string' ? req.route.trim() : ''
        if (method || route) {
          // Backticked for the same reason the regression ids are: Jira turns a
          // lone underscore in plain paragraph text into an emphasis delimiter
          // and eats it, and routes are full of them.
          jira += `Request: \`${[method, route].filter(Boolean).join(' ')}\``
          if (typeof req.protocol === 'string' && req.protocol.trim()) {
            jira += ` (${req.protocol.trim()})`
          }
          jira += '\n\n'
        }
        if (typeof req.params === 'string' && req.params.trim()) {
          jira += `Params: \`${req.params.trim()}\`\n\n`
        }
        if (typeof req.auth === 'string' && req.auth.trim()) {
          jira += `Auth: ${req.auth.trim()}\n\n`
        }
      }
      if (test.preconditions) {
        jira += `Preconditions: ${test.preconditions}\n\n`
      }
      if (test.steps && test.steps.length > 0) {
        jira += 'Steps:\n'
        test.steps.forEach((step, stepIndex) => {
          jira += `${stepIndex + 1}. ${step}\n`
        })
        jira += '\n'
      }
      if (test.expected) {
        jira += `Expected Result: ${test.expected}\n\n`
      }
      if (test.test_data) {
        jira += `Test Data: ${test.test_data}\n\n`
      }
      jira += formatDataShapeJira(test)
      jira += formatSurfaceJira(test)
      jira += formatExpectedVerificationJira(test)
      jira += formatCaseEvidenceJira(test)
      jira += '────────────────────────────────────────────\n\n'
    })
  }

  if (plan.regression_checklist && plan.regression_checklist.length > 0) {
    jira += '🔄 REGRESSION CHECKLIST\n\n'
    // The id is backticked, not bare. Jira's markdown-to-ADF conversion treats a
    // lone underscore in plain paragraph text as an emphasis delimiter and drops
    // it, so `regression_checklist:0` posts as `regressionchecklist:0` — an id
    // that names nothing, printed for a reader to copy. Inline code is exempt.
    // Case titles escape this only because they are rendered bold.
    plan.regression_checklist.forEach((item, index) => {
      jira += `  • [\`${caseId('regression_checklist', index)}\`] ${item}\n`
    })
    jira += '\n'
  }

  const jiraGaps = Array.isArray(plan.risks_and_gaps) ? plan.risks_and_gaps.filter(Boolean) : []
  if (jiraGaps.length > 0) {
    jira += '⚠️ RISKS / GAPS OBSERVED\n\n'
    jira += 'Not test cases and not counted toward pass/fail — gaps in the ticket itself, and follow-ups this change cannot fix.\n\n'
    jiraGaps.forEach((g) => {
      if (typeof g === 'string') {
        jira += `  • ${g}\n`
        return
      }
      jira += `  • ${g.follow_up ? 'Follow-up, not counted: ' : ''}${RISK_KIND[g.kind] ? `${RISK_KIND[g.kind]}: ` : ''}${g.gap || 'Unnamed gap'}\n`
      if (g.impact) jira += `    Impact: ${g.impact}\n`
      if (g.evidence) jira += `    Evidence: ${g.evidence}\n`
      if (g.owner) jira += `    Owner: ${g.owner}\n`
      if (g.suggested_ticket) jira += `    Suggested ticket: ${g.suggested_ticket}\n`
      if (g.left_behind) jira += `    Left behind: ${g.left_behind}\n`
      if (g.matters_for_goal) jira += `    Matters for the goal: ${g.matters_for_goal}\n`
      if (g.how_to_see) jira += `    How to see it: ${g.how_to_see}\n`
    })
    jira += '\n'
  }

  jira += formatNeedsSpecJira(plan)
  jira += formatOutOfUatJira(plan)

  // Always listed, never hidden behind a toggle any more. A covered case is
  // optional, not absent: it has an id (`covered_by_unit_test:<n>`) that a
  // tester or the UAT runner can mark against, and a comment that omitted it
  // gave the runner nothing to write to. SK-2325's plan 536 had all four of its
  // integration cases flagged covered; the section rendered as zero, two of
  // them were verified live anyway, and mark-passed.sh answered
  // "'integration_tests:0' is out of range — integration_tests has 0 case(s)".
  // The list stays last and is labelled optional, which is what the toggle was
  // really for.
  const coveredCases = collectCoveredCasesWithOrigin(plan)
  if (coveredCases.length > 0) {
    jira += `🧪 ALREADY COVERED BY UNIT TESTS (${coveredCases.length})\n\n`
    jira += 'Exercised by existing automated tests, so they are optional — they do not count towards the checklist. If you verify one live anyway, it is recordable under the id in brackets.\n\n'
    // One bullet per case, on one line. A leading "1." would be re-numbered by
    // the markdown-to-ADF conversion into an ordered list, and the numbers are
    // load-bearing here — `plan_adoption` reads this section back out of the
    // posted comment, and a renumber would move every id.
    coveredCases.forEach(({ test, section }, index) => {
      const title = typeof test.title === 'string' ? test.title : JSON.stringify(test.title)
      const ref = test.unit_test_ref ? `; covered by \`${test.unit_test_ref}\`` : ''
      jira += `  • [\`${caseId(COVERED_SECTION_KEY, index)}\`] ${title} (from \`${section}\`${ref})\n`
    })
    jira += '\n'
  }

  return jira
}
