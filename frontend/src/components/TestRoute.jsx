/**
 * Who tests this ticket (goal N1) and, for a Swarm route, its handoff.
 *
 * The route line says where the plan's open cases went (local runner, Swarm,
 * or both), by which rule and why. A Swarm handoff is built automatically and
 * waits here for a person: nothing is sent until "Send to Swarm" is pressed
 * and confirmed, or it is posted by hand and marked sent. With
 * SWARM_AUTOSEND_ENABLED the watcher sends one that passes every gate, and
 * after any send it follows Swarm's thread (n16): ack, promised window,
 * questions (shown here, never answered for you), results.json, one nudge.
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import { API_BASE_URL } from '../config'
import { Alert, Btn, Chip, Coll, SectLbl } from './ui'
import Icon from './Icon'

const STATE_CHIP = {
  pending_approval: ['Waiting for your approval', 'var(--warning)', true],
  blocked: ['Blocked', 'var(--danger)', false],
  build_failed: ['Could not build', 'var(--danger)', false],
  sending: ['Sending…', 'var(--accent)', true],
  needs_check: ['Send not confirmed · check the DM', 'var(--danger)', false],
  sent: ['Sent to Swarm · awaiting results', 'var(--accent)', false],
  results_received: ['Results received', 'var(--success)', false],
  withdrawn: ['Withdrawn · run locally', 'var(--fg-faint)', false],
}

const errorText = async (res) => {
  try {
    const d = (await res.json())?.detail
    return (d && typeof d === 'object') ? (d.message || d.error) : (d || `HTTP ${res.status}`)
  } catch {
    return `HTTP ${res.status}`
  }
}

export default function TestRoute({ ticketKey }) {
  const [view, setView] = useState(null)
  const [error, setError] = useState(null)
  const [busy, setBusy] = useState(false)
  const [confirming, setConfirming] = useState(null) // 'send' | 'mark-sent'
  const [note, setNote] = useState('')
  const [copied, setCopied] = useState(false)
  const keyRef = useRef(ticketKey)
  keyRef.current = ticketKey

  const load = useCallback(async () => {
    const key = ticketKey
    try {
      const res = await fetch(`${API_BASE_URL}/tickets/${key}/test-route`)
      if (!res.ok) throw new Error(await errorText(res))
      const data = await res.json()
      if (keyRef.current === key) setView(data)
    } catch (e) {
      if (keyRef.current === key) setError(`Could not load the test route: ${e.message}`)
    }
  }, [ticketKey])

  useEffect(() => { load() }, [load])

  if (error) return <Alert tone="warning" title="Test route">{error}</Alert>
  if (!view?.route) return null

  const act = async (action, body = {}) => {
    setBusy(true)
    setError(null)
    try {
      const res = await fetch(`${API_BASE_URL}/tickets/${ticketKey}/test-route/handoff/${action}`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
      })
      if (!res.ok) throw new Error(await errorText(res))
      const data = await res.json()
      if (keyRef.current === ticketKey) { setView(data); setConfirming(null); setNote('') }
    } catch (e) {
      setView((v) => ({ ...v, actionError: e.message }))
    } finally {
      setBusy(false)
    }
  }

  const h = view.handoff
  const cases = view.cases || {}
  const nSwarm = (cases.swarm || []).length
  const nLocal = (cases.local || []).length
  const [chipText, chipColor, pulse] = (h && STATE_CHIP[h.state]) || [h?.state, 'var(--fg-faint)', false]
  const unsent = h && ['pending_approval', 'blocked', 'build_failed'].includes(h.state)
  const fu = h?.followup || {}
  const when = (iso) => (iso ? String(iso).slice(0, 16).replace('T', ' ') + ' UTC' : '')
  const copyDm = async () => {
    try { await navigator.clipboard.writeText(h.dm_text); setCopied(true); setTimeout(() => setCopied(false), 1500) } catch { /* ignore */ }
  }

  return (
    <div className="card test-route" style={{ marginTop: 'var(--s-5)' }}>
      <div className="test-route-line">
        <Icon name="split" size={14} style={{ color: 'var(--accent)' }} />
        <span className="uat-title">Test route: {view.route_label}</span>
        <Chip size="sm">{view.rule}</Chip>
        <span className="test-route-reason">{view.reason}</span>
        <span style={{ flex: 1 }} />
        <span className="uat-muted">
          {view.decided_by}{view.stale ? ' · plan changed since' : ''}
        </span>
      </div>
      {view.local?.deferred && (
        <div className="test-route-sub uat-muted">Local run deferred until the Mac's load drops.</div>
      )}
      {h && (
        <div className="test-route-body">
          <div className="uat-head" style={{ padding: 0 }}>
            <SectLbl>Swarm handoff</SectLbl>
            <Chip size="sm" dot dotColor={chipColor} pulse={pulse}>{chipText}</Chip>
            <span className="uat-muted">
              {(h.json?.cases || []).length} case(s) to Swarm{nLocal ? ` · ${nLocal} to the local runner` : ''}
              {h.json?.out_of_scope?.length ? ` · ${h.json.out_of_scope.length} out of scope` : ''}
            </span>
          </div>
          {(h.blocked_reasons || []).length > 0 && (
            <Alert tone="danger" title="Not sendable">
              <ul className="test-route-list">{h.blocked_reasons.map((r, i) => <li key={i}>{r}</li>)}</ul>
            </Alert>
          )}
          {h.error && <Alert tone="danger" title="The handoff could not be built">{h.error}</Alert>}
          {h.last_send_error && h.state === 'needs_check' && (
            <Alert tone="danger" title="Check the DM before anything else">{h.last_send_error}</Alert>
          )}
          {fu.needs_human && h.state === 'sent' && (
            <Alert tone="danger" title="Swarm follow-up needs you">{fu.needs_human}</Alert>
          )}
          {(fu.questions || []).length > 0 && h.state === 'sent' && (
            <Alert tone="warning" title="Swarm asked (answer in the thread)">
              <ul className="test-route-list">{fu.questions.map((q) => <li key={q.ts}>{q.text}</li>)}</ul>
            </Alert>
          )}
          {h.last_send_error && h.state === 'pending_approval' && (
            <Alert tone="warning" title="Last send failed">{h.last_send_error}</Alert>
          )}
          {h.gate?.text && (
            <div className="test-route-gate" data-status={h.gate.status}>
              <strong>Build gate:</strong> {h.gate.text}
            </div>
          )}
          {h.sent && (
            <div className="uat-muted">
              Sent {h.sent.by_hand ? 'by hand' : 'to Slack'} at {String(h.sent.at).slice(0, 16).replace('T', ' ')} UTC
              {h.sent.by?.name ? ` by ${h.sent.by.name}` : ''}{h.sent.note ? ` (${h.sent.note})` : ''}.
            </div>
          )}
          {h.sent && (fu.checked_at || fu.ack) && (
            <div className="uat-muted">
              Follow-up: {fu.ack ? `acked ${when(fu.ack.at)}` : 'no reply yet'}
              {fu.window ? ` · window ${when(fu.window.start)} to ${when(fu.window.end)}` : ''}
              {fu.results && !fu.results.final ? ' · interim results in' : ''}
              {(fu.nudges || []).length ? ` · nudged ${fu.nudges.length}×` : ''}
              {fu.read_error ? ` · last read failed (${fu.read_error})` : ''}
              {fu.checked_at ? ` · checked ${when(fu.checked_at)}` : ''}.
            </div>
          )}
          {h.dm_text && (
            <Coll icon="message" title="DM draft" preview="the message posted with the JSON" defaultOpen={unsent}>
              <pre className="uat-preview">{h.dm_text}</pre>
            </Coll>
          )}
          {h.json && (
            <Coll icon="code" title={`Handoff JSON · ${h.file_name}`} preview={`${(h.json.cases || []).length} cases`}>
              <pre className="uat-preview">{JSON.stringify(h.json, null, 2)}</pre>
            </Coll>
          )}
          {view.actionError && <Alert tone="danger" title="Action failed">{view.actionError}</Alert>}

          {confirming === 'send' ? (
            <div className="uat-actions test-route-confirm">
              <span>Post one DM to Swarm with {h.file_name} attached? Nothing goes to Jira.</span>
              <Btn variant="primary" icon="send" loading={busy} onClick={() => act('send', { confirm: true })}>
                Confirm send
              </Btn>
              <Btn variant="ghost" disabled={busy} onClick={() => setConfirming(null)}>Cancel</Btn>
            </div>
          ) : confirming === 'mark-sent' ? (
            <div className="uat-actions test-route-confirm">
              <input className="uat-input" placeholder="Where you posted it (optional)" value={note}
                onChange={(e) => setNote(e.target.value)} />
              <Btn variant="primary" icon="check" loading={busy}
                onClick={() => act('mark-sent', { confirm: true, note: note.trim() || null })}>Confirm sent by hand</Btn>
              <Btn variant="ghost" disabled={busy} onClick={() => setConfirming(null)}>Cancel</Btn>
            </div>
          ) : (
            <div className="uat-actions">
              {h.state === 'pending_approval' && (
                <Btn variant="primary" icon="send" disabled={busy || !h.can_send_by_slack}
                  title={h.can_send_by_slack ? 'Asks you to confirm first' : 'SWARM_SLACK_CHANNEL is not set: copy the DM, attach the JSON, then mark it sent'}
                  onClick={() => setConfirming('send')}>Send to Swarm…</Btn>
              )}
              {['pending_approval', 'sending', 'needs_check'].includes(h.state) && (
                <Btn variant="secondary" icon="check" disabled={busy || h.send_in_progress}
                  title={h.send_in_progress ? 'Being sent right now' : undefined}
                  onClick={() => setConfirming('mark-sent')}>
                  Mark sent by hand…
                </Btn>
              )}
              {h.dm_text && (
                <Btn variant="secondary" icon="copy" disabled={busy} onClick={copyDm}>{copied ? 'Copied' : 'Copy DM'}</Btn>
              )}
              {h.json && (
                <a className="btn" data-variant="secondary"
                  href={`${API_BASE_URL}/tickets/${ticketKey}/test-route/handoff.json`} download={h.file_name}>
                  <Icon name="download" className="ic" />Download JSON
                </a>
              )}
              {unsent && (
                <Btn variant="secondary" icon="refresh" loading={busy} onClick={() => act('recheck')}>Recheck build</Btn>
              )}
              {h.state === 'sent' && (
                <Btn variant="secondary" icon="check-circle" loading={busy} onClick={() => act('results-received')}>
                  Results received
                </Btn>
              )}
              {(unsent || h.state === 'needs_check') && !view.local?.run_id && (
                <Btn variant="danger-soft" icon="x" disabled={busy} onClick={() => act('run-locally')}>Run locally instead</Btn>
              )}
            </div>
          )}
          {nSwarm > 0 && (
            <div className="uat-muted test-route-sub">
              {h.autosend_enabled
                ? 'Auto-send is on: a handoff that passes every gate is posted by the watcher. Nothing moves in Jira.'
                : 'Nothing is sent, and nothing moves in Jira, until you confirm.'}
            </div>
          )}
        </div>
      )}
    </div>
  )
}
