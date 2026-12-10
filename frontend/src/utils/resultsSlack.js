// The team-channel results message (goal N3). A sign-off on this page (UAT
// Approve & post, Pass to UAT, Fail back) announces itself so the card
// refetches; the message is built server-side after the Jira post.
export const RESULTS_SLACK_EVENT = 'results-slack:refresh'

export const announceSignoff = (ticketKey) => {
  try {
    window.dispatchEvent(new CustomEvent(RESULTS_SLACK_EVENT, { detail: { ticketKey } }))
  } catch { /* no window (tests) */ }
}

export const STATE_WORDS = {
  draft: ['Draft · not posted', 'var(--warning)'],
  posting: ['Posting…', 'var(--accent)'],
  posted: ['Posted', 'var(--success)'],
  posted_by_hand: ['Posted by hand', 'var(--success)'],
  post_failed: ['Post failed · draft kept', 'var(--danger)'],
  superseded: ['Replaced by a later sign-off', 'var(--fg-faint)'],
}

export const SOURCE_WORDS = {
  uat_review: 'UAT review',
  workflow: 'ticket page',
  pass_ticket: 'pass-ticket script',
}

export const modeHint = (view) => {
  if (!view) return ''
  if (view.mode === 'post') {
    return view.channel_set
      ? `Posted once to ${view.channel_label} after the Jira post.`
      : 'RESULTS_SLACK_MODE is post but RESULTS_SLACK_CHANNEL is not a channel id: copy it and mark it posted by hand.'
  }
  return `Draft mode: nothing goes to Slack. Copy it into ${view.channel_label}, then mark it posted.`
}
