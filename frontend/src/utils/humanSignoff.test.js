import assert from 'node:assert/strict'
import test from 'node:test'
import { formatUatResultsAsJira } from './uatResults.js'

const view = {
  run_id: 1,
  plan_version: 1,
  counts: { passed: 1 },
  cases: [{ id: 'happy_path:0', title: 'Save', result: { status: 'passed', actor: { kind: 'agent' } } }],
}

test('only explicit hand-testing appears in the review preview and Jira comment', () => {
  const approved = { ...view, review: { actor: { name: 'Ram' }, decision: 'approved' } }
  assert.doesNotMatch(formatUatResultsAsJira(approved), /Hand-tested by/)
  const attested = { ...approved, review: { ...approved.review, human_tested: { by: 'Ram' } } }
  assert.doesNotMatch(formatUatResultsAsJira(attested, { humanTestedBy: null }), /Hand-tested by/)
  for (const text of [
    formatUatResultsAsJira(view, { humanTestedBy: 'Ram' }),
    formatUatResultsAsJira(attested),
  ]) {
    assert.deepEqual(text.split('\n').filter((line) => line.includes('Hand-tested by')), [
      'Hand-tested by Ram',
    ])
  }
})
