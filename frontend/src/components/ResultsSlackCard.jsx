/**
 * Results for the team channel (goal N3).
 *
 * After a sign-off's Jira post (UAT Approve & post, Pass to UAT, Fail back,
 * the pass-ticket script) the bot builds one short Slack message. In draft
 * mode (the default) it waits here: Copy message, post it in the channel by
 * hand, then Mark posted by hand. In post mode the bot posts it once; a
 * failed post shows why and keeps the draft. Never a DM.
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import { API_BASE_URL } from '../config'
import { Alert, Btn, Chip } from './ui'
import Icon from './Icon'
import { RESULTS_SLACK_EVENT, SOURCE_WORDS, STATE_WORDS, modeHint } from '../utils/resultsSlack'

const errorText = async (res) => {
  try {
    const d = (await res.json())?.detail
    return (d && typeof d === 'object') ? (d.message || d.error) : (d || `HTTP ${res.status}`)
  } catch {
    return `HTTP ${res.status}`
  }
}

const when = (iso) => (iso ? `${String(iso).slice(0, 16).replace('T', ' ')} UTC` : '')

export default function ResultsSlackCard({ ticketKey }) {
  const [view, setView] = useState(null)
  const [error, setError] = useState(null)
  const [busy, setBusy] = useState(false)
  const [confirming, setConfirming] = useState(null) // 'mark-posted' | 'post'
  const [permalink, setPermalink] = useState('')
  const [copied, setCopied] = useState(false)
  const keyRef = useRef(ticketKey)
  keyRef.current = ticketKey

  const load = useCallback(async () => {
    const key = ticketKey
    try {
      const res = await fetch(`${API_BASE_URL}/tickets/${key}/results-slack`)
      if (!res.ok) throw new Error(await errorText(res))
      const data = await res.json()
      if (keyRef.current === key) { setView(data); setError(null) }
    } catch (e) {
      if (keyRef.current === key) setError(`Could not load the results message: ${e.message}`)
    }
  }, [ticketKey])

  useEffect(() => { load() }, [load])

  // A sign-off on this page: the Workflow message is stored after the
  // response, so look again shortly after too.
  useEffect(() => {
    const timers = []
    const onSignoff = (e) => {
      if (e?.detail?.ticketKey && e.detail.ticketKey !== keyRef.current) return
      load()
      timers.push(setTimeout(load, 2500))
    }
    window.addEventListener(RESULTS_SLACK_EVENT, onSignoff)
    return () => { window.removeEventListener(RESULTS_SLACK_EVENT, onSignoff); timers.forEach(clearTimeout) }
  }, [load])

  if (error) return <Alert tone="warning" title="Results message">{error}</Alert>
  const cur = view?.current
  if (!view || view.mode === 'off' || !cur) return null

  const act = async (action, body) => {
    setBusy(true)
    try {
      const res = await fetch(
        `${API_BASE_URL}/tickets/${ticketKey}/results-slack/${encodeURIComponent(cur.id)}/${action}`,
        { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) },
      )
      if (!res.ok) throw new Error(await errorText(res))
      const data = await res.json()
      if (keyRef.current === ticketKey) { setView(data); setConfirming(null); setPermalink('') }
    } catch (e) {
      setView((v) => ({ ...v, actionError: e.message }))
    } finally {
      setBusy(false)
    }
  }

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(cur.text)
      setCopied(true)
      setTimeout(() => setCopied(false), 1500)
    } catch { /* clipboard blocked: the text is selectable */ }
  }

  const [chipText, chipColor] = STATE_WORDS[cur.state] || [cur.state, 'var(--fg-faint)']
  const open = cur.state === 'draft' || cur.state === 'post_failed'
  const canPost = view.mode === 'post' && view.channel_set && cur.state === 'post_failed'

  return (
    <div className="card results-slack" style={{ marginTop: 'var(--s-5)' }} data-testid="results-slack-card">
      <div className="results-slack-head">
        <Icon name="message" size={14} style={{ color: 'var(--accent)' }} />
        <span className="uat-title">Results for {view.channel_label}</span>
        <Chip size="sm" dot dotColor={chipColor} pulse={cur.state === 'posting'}>{chipText}</Chip>
        {cur.update && <Chip size="sm">update line</Chip>}
        <span style={{ flex: 1 }} />
        <span className="uat-muted">
          from the {SOURCE_WORDS[cur.source] || cur.source} sign-off{cur.created_at ? ` · ${when(cur.created_at)}` : ''}
        </span>
      </div>
      <div className="results-slack-body">
        <div className="uat-muted">{modeHint(view)}</div>
        {cur.state === 'post_failed' && cur.error && (
          <Alert tone="danger" title="Not posted to Slack">{cur.error} The draft is kept; nothing is retried by itself.</Alert>
        )}
        <pre className="results-slack-text">{cur.text}</pre>
        {cur.posted && (
          <div className="uat-muted">
            {cur.posted.by_hand ? 'Marked posted by hand' : `Posted to ${view.channel_label}`} at {when(cur.posted.at)}
            {cur.posted.by?.name ? ` by ${cur.posted.by.name}` : ''}
            {cur.posted.permalink ? <> · <a href={cur.posted.permalink} target="_blank" rel="noreferrer">message</a></> : ''}
          </div>
        )}
        {view.actionError && <Alert tone="danger" title="Action failed">{view.actionError}</Alert>}

        {confirming === 'mark-posted' ? (
          <div className="uat-actions results-slack-confirm">
            <input className="uat-input" placeholder="Slack message link (optional, threads later updates)"
              value={permalink} onChange={(e) => setPermalink(e.target.value)} />
            <Btn variant="primary" icon="check" loading={busy}
              onClick={() => act('mark-posted', { confirm: true, permalink: permalink.trim() || null })}>
              Confirm posted by hand
            </Btn>
            <Btn variant="ghost" disabled={busy} onClick={() => setConfirming(null)}>Cancel</Btn>
          </div>
        ) : confirming === 'post' ? (
          <div className="uat-actions results-slack-confirm">
            <span>Post this message to {view.channel_label} once? Nothing changes in Jira.</span>
            <Btn variant="primary" icon="send" loading={busy} onClick={() => act('post', { confirm: true })}>Confirm post</Btn>
            <Btn variant="ghost" disabled={busy} onClick={() => setConfirming(null)}>Cancel</Btn>
          </div>
        ) : (
          <div className="uat-actions">
            <Btn variant="secondary" icon="copy" disabled={busy} onClick={copy}>{copied ? 'Copied' : 'Copy message'}</Btn>
            {open && (
              <Btn variant="secondary" icon="check" disabled={busy} onClick={() => setConfirming('mark-posted')}>
                Mark posted by hand…
              </Btn>
            )}
            {canPost && (
              <Btn variant="secondary" icon="send" disabled={busy} onClick={() => setConfirming('post')}>Retry post…</Btn>
            )}
          </div>
        )}
        {view.history?.length > 0 && (
          <ul className="results-slack-history">
            {view.history.slice(0, 5).map((h) => (
              <li key={h.id}>
                {when(h.created_at)} · {SOURCE_WORDS[h.source] || h.source} · {(STATE_WORDS[h.state] || [h.state])[0]}
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  )
}
