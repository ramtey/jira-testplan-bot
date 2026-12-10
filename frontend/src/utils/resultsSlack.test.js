import { test } from 'node:test'
import assert from 'node:assert/strict'
import { modeHint, STATE_WORDS } from './resultsSlack.js'

test('the card says what the mode does', () => {
  assert.match(modeHint({ mode: 'draft', channel_label: '#qa' }), /Draft mode: nothing goes to Slack\. Copy it into #qa/)
  assert.match(modeHint({ mode: 'post', channel_set: true, channel_label: '#qa' }), /Posted once to #qa after the Jira post/)
  assert.match(modeHint({ mode: 'post', channel_set: false, channel_label: '#qa' }), /not a channel id/)
  assert.equal(modeHint(null), '')
})

test('every stored state has words', () => {
  for (const s of ['draft', 'posting', 'posted', 'posted_by_hand', 'post_failed', 'superseded']) {
    assert.ok(STATE_WORDS[s])
  }
})
