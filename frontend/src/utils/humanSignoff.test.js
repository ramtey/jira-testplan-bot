import assert from 'node:assert/strict'
import test from 'node:test'
import { formatUatResultsAsJira, handTestedLine } from './uatResults.js'

const view = {
  run_id: 1,
  plan_version: 1,
  counts: { passed: 1 },
  cases: [{ id: 'happy_path:0', title: 'Save', result: { status: 'passed', actor: { kind: 'agent' } } }],
}
const handTestedLines = (text) => text.split('\n').filter((line) => line.startsWith('Hand-tested'))

test('only explicit hand-testing appears in the review preview and Jira comment', () => {
  const approved = { ...view, review: { actor: { name: 'Sam' }, decision: 'approved' } }
  assert.deepEqual(handTestedLines(formatUatResultsAsJira(approved)), [])
  const attested = { ...approved, review: { ...approved.review, human_tested: { by: 'Dana Tester' } } }
  assert.deepEqual(handTestedLines(formatUatResultsAsJira(attested, { humanTested: null })), [])
  for (const text of [
    formatUatResultsAsJira(view, { humanTested: { by: 'Dana Tester' } }),
    formatUatResultsAsJira(attested),
  ]) {
    assert.deepEqual(handTestedLines(text), ['Hand-tested by Dana Tester'])
  }
})

test('no name reads as plain Hand-tested, never a default person', () => {
  assert.equal(handTestedLine(''), 'Hand-tested')
  assert.equal(handTestedLine('   '), 'Hand-tested')
  assert.equal(handTestedLine(null), 'Hand-tested')
  assert.equal(handTestedLine(' Sam \n Lee '), 'Hand-tested by Sam Lee')
  assert.deepEqual(handTestedLines(formatUatResultsAsJira(view, { humanTested: { by: '' } })), ['Hand-tested'])
  const recorded = { ...view, review: { human_tested: { by: null } } }
  assert.deepEqual(handTestedLines(formatUatResultsAsJira(recorded)), ['Hand-tested'])
})
