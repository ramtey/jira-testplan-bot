/**
 * Rule AV: "Where Code & Ticket Disagree" opens the plan when it has rows,
 * and leaves no heading at all when it has none. Python's
 * src/app/code_ticket_disagreements.py writes the same bytes
 * (tests/test_code_ticket_disagreements.py checks the Jira side through node).
 */

import { test } from 'node:test'
import assert from 'node:assert/strict'

import { codeTicketDisagreements, formatTestPlanAsJira, formatTestPlanAsMarkdown } from './markdown.js'

const TICKET = { key: 'SK-1', summary: 'Coach tab' }
const ROW = {
  jira_says: 'Agents see the new Coach tab',
  code_shows: 'The tab renders only when coachTab is on, and it defaults to off',
  code_source: 'src/flags/defaults.ts:42',
  qa_impact: 'Turn coachTab on for the test account first',
}
const plan = (extra = {}) => ({
  happy_path: [{ title: 'Open the Coach tab', steps: ['Tap Coach'], expected: 'Tab opens' }],
  edge_cases: [],
  regression_checklist: [],
  ...extra,
})

test('markdown opens with the table when there are rows', () => {
  const md = formatTestPlanAsMarkdown(plan({ code_ticket_disagreements: [ROW, { ...ROW, jira_says: 'PDF | DOCX' }] }), TICKET)
  const table = '## ⚖️ Where Code & Ticket Disagree (2)\n\n| Jira says | Code shows | QA impact |\n|---|---|---|\n'
    + '| Agents see the new Coach tab | The tab renders only when coachTab is on, and it defaults to off (`src/flags/defaults.ts:42`) | Turn coachTab on for the test account first |\n'
  assert.ok(md.includes(table))
  assert.ok(md.includes('| PDF \\| DOCX |'))
  assert.ok(md.indexOf('Where Code & Ticket Disagree') < md.indexOf('Happy Path'))
})

test('Jira text opens with the table', () => {
  const jira = formatTestPlanAsJira(plan({ code_ticket_disagreements: [ROW] }))
  assert.ok(jira.startsWith('⚖️ WHERE CODE & TICKET DISAGREE (1)\n\n| Jira says | Code shows | QA impact |\n|---|---|---|\n'))
})

test('no rows, no heading: missing, empty, incomplete or malformed', () => {
  for (const extra of [{}, { code_ticket_disagreements: [] }, { code_ticket_disagreements: [{ jira_says: 'x' }] },
    { code_ticket_disagreements: 'nope' }]) {
    const p = plan(extra)
    assert.ok(!formatTestPlanAsMarkdown(p, TICKET).includes('Disagree'))
    assert.ok(!formatTestPlanAsJira(p).includes('DISAGREE'))
  }
})

test('at most four rows render', () => {
  const rows = Array.from({ length: 6 }, (_, i) => ({ ...ROW, jira_says: `AC${i}` }))
  assert.equal(codeTicketDisagreements({ code_ticket_disagreements: rows }).length, 4)
})
