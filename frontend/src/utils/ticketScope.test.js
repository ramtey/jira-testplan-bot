// SK-3325 plan 892: SK-3355's unmerged PRs, linked to SK-3325 because they
// mention its key, became cases and a deploy warning. They are now set aside
// (source_grounding.scope_to_ticket) and the posted comment must say so
// instead of calling them closed-unmerged.
import { test } from 'node:test'
import assert from 'node:assert/strict'

import { formatTestPlanAsMarkdown, formatTestPlanAsJira } from './markdown.js'

const plan = (provenance) => ({
  ticket_key: 'SK-3325',
  happy_path: [{ title: 'Allowlisted target opens', steps: ['Open it'], expected: 'It opens' }],
  source_provenance: provenance,
})

const SCOPED = {
  pull_requests: [
    { number: 572, repository: 'skyslope/files-ui', url: 'https://github.com/skyslope/files-ui/pull/572',
      state: 'merged', used_as_grounding: true },
    { number: 573, repository: 'skyslope/files-ui', url: 'https://github.com/skyslope/files-ui/pull/573',
      state: 'open', used_as_grounding: false, set_aside: true, ticket_match: 'other',
      set_aside_reason: "another ticket's PR (branch starts with SK-3355 and title starts with SK-3355, not SK-3325)" },
  ],
  grounded_on_unmerged: false,
}

for (const [name, fmt] of [['markdown', formatTestPlanAsMarkdown], ['jira', formatTestPlanAsJira]]) {
  test(`${name}: a set-aside PR says whose it is, not closed-unmerged`, () => {
    const out = fmt(plan(SCOPED), { key: 'SK-3325' })
    assert.match(out, /files-ui#573[^\n]*not this ticket's change, not used[^\n]*SK-3355/)
    assert.doesNotMatch(out, /Closed-unmerged/)
    assert.match(out, /tagged with another ticket/)
    assert.doesNotMatch(out, /rests on code that has not merged/)
  })

  test(`${name}: a closed-unmerged PR keeps its own note beside a set-aside one`, () => {
    const prov = { ...SCOPED, pull_requests: [...SCOPED.pull_requests,
      { number: 9, repository: 'skyslope/files-ui', state: 'closed_unmerged', used_as_grounding: false }] }
    const out = fmt(plan(prov), { key: 'SK-3325' })
    assert.match(out, /Closed-unmerged pull requests were deliberately not used/)
    assert.match(out, /tagged with another ticket/)
  })

  test(`${name}: a ticket grounded only on other keys' PRs carries the scope note`, () => {
    const prov = {
      pull_requests: [{ number: 27, repository: 'skyslope/offer-management', state: 'merged', used_as_grounding: true }],
      ticket_scope: { own_pr_count: 0, note: 'No linked PR is tagged with SK-2756; the plan is grounded on PRs tagged with SK-2758. Confirm they are this ticket\'s change.' },
    }
    const out = fmt(plan(prov), { key: 'SK-2756' })
    assert.match(out, /No linked PR is tagged with SK-2756/)
  })
}
