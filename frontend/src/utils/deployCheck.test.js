import test from 'node:test'
import assert from 'node:assert/strict'

import { deployCheckLine, deployCheckTitle, envsParam, needsConfirmation } from './deployCheck.js'
import { formatUatResultsAsJira } from './uatResults.js'

// SK-2435 on 2026-12-09 09:05-16:16 UTC: integ ran a feature build without the fix.
const reskin = {
  step: 'uat', step_label: 'Pass to UAT', families: ['integ'], status: 'warning',
  needs_confirmation: true, notes: [], checked_at: '2026-12-09T10:00:00+00:00',
  lines: ['files-ui fix e5817ee is not on integ (integ runs featureforms-reskin-climb-c78477f)'],
}
const ok = { step: 'uat', families: ['integ'], status: 'ok', needs_confirmation: false, lines: [], notes: [] }

test('a warning names the repo, env, commit and what is deployed', () => {
  assert.equal(needsConfirmation(reskin), true)
  assert.equal(deployCheckTitle(reskin), 'Fix not on integ')
  assert.equal(
    deployCheckLine(reskin),
    '**Deploy check:** files-ui fix e5817ee is not on integ (integ runs featureforms-reskin-climb-c78477f).',
  )
})

test('integ on a feature build with the fix in it is titled as a wrong build (n30)', () => {
  const line = 'integ files-ui is on featureforms-reskin-climb-c78477f from featureforms-reskin-climb, not a dev build; results may not reflect the fix'
  const wrong = { ...reskin, lines: [line], wrong_build: [line], repos: [{ repo: 'example-org/files-ui', state: 'wrong_build' }] }
  assert.equal(deployCheckTitle(wrong), 'Integ is not on a dev build')
  assert.equal(deployCheckLine(wrong), `**Deploy check:** ${line}.`)
  // The fix missing as well: the missing fix is the title.
  const both = { ...wrong, repos: [{ repo: 'example-org/files-ui', state: 'not_deployed' }] }
  assert.equal(deployCheckTitle(both), 'Fix not on integ')
})

test('a proceed-anyway says who and when', () => {
  const line = deployCheckLine(reskin, { actor: { name: 'Ram' }, at: '2026-12-09T17:02:11+00:00', reason: 'checked on staging' })
  assert.match(line, /Ram chose to proceed anyway at 2026-12-09 17:02 UTC\. Reason: checked on staging$/)
})

test("an unreadable state says couldn't confirm, never deployed", () => {
  const u = { ...reskin, status: 'unconfirmed', lines: ["couldn't confirm deploy: the deploy state could not be read (ConnectError)"] }
  assert.equal(deployCheckTitle(u), "Couldn't confirm deploy")
  assert.match(deployCheckLine(u), /^\*\*Deploy check \(couldn't confirm\):\*\*/)
  assert.doesNotMatch(deployCheckLine(u), /\bdeployed\b/)
})

test('nothing to say when everything is deployed', () => {
  assert.equal(needsConfirmation(ok), false)
  assert.equal(deployCheckTitle(ok), null)
  assert.equal(deployCheckLine(ok), null)
  assert.equal(deployCheckLine(null), null)
})

test('release names staging or prod', () => {
  assert.equal(deployCheckTitle({ ...reskin, step: 'release', families: ['staging', 'prod'] }), 'Fix not on staging or prod')
})

test('envs param joins the chips', () => {
  assert.equal(envsParam(['Integ', ' Staging ', '']), 'Integ,Staging')
  assert.equal(envsParam(null), '')
})

const view = (review = {}) => ({
  run_id: 197, plan_version: 1, counts: { passed: 1, failed: 0, not_run: 0 }, needs_person_codes: [],
  builds: [], cases: [{ id: 'happy_path:0', title: 'Tabs scroll', result: { status: 'passed', actor: { kind: 'agent' } } }],
  review,
})

test('the results comment carries one line when posted under a warning', () => {
  const posted = formatUatResultsAsJira(view({
    next_step: 'pass-to-uat', actor: { name: 'Ram' },
    deploy_check: { ...reskin, override: { actor: { name: 'Ram' }, at: '2026-12-09T17:02:11' } },
  }))
  const lines = posted.split('\n').filter((l) => l.includes('Deploy check'))
  assert.equal(lines.length, 1)
  assert.match(lines[0], /not on integ \(integ runs featureforms-reskin-climb-c78477f\)\. Ram chose to proceed anyway/)
})

test('no deploy line when the check was clean, or absent on old runs', () => {
  assert.doesNotMatch(formatUatResultsAsJira(view({ next_step: 'pass-to-uat', deploy_check: { ...ok, override: null } })), /Deploy check/)
  assert.doesNotMatch(formatUatResultsAsJira(view({ next_step: 'pass-to-uat' })), /Deploy check/)
})

test('the preview uses the live check and the pending override', () => {
  const text = formatUatResultsAsJira(view(), { nextStep: 'pass-to-uat', notes: '', deployCheck: reskin,
    deployOverride: { actor: { name: 'You' } } })
  assert.match(text, /You chose to proceed anyway\./)
})
