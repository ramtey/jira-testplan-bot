/**
 * The sign-off deploy check, shown where a ticket is signed off: a bordered
 * warning pill on the action row (next to Approve & post / Pass to UAT) and
 * an alert that names each repo, environment, commit and what is deployed.
 *
 * "Couldn't confirm deploy" is its own state, never shown as deployed.
 */

import Icon from './Icon'
import { Alert } from './ui'
import { deployCheckTitle, needsConfirmation } from '../utils/deployCheck'

const fmtTime = (iso) => {
  if (!iso) return null
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? null : d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
}

// On the action row: visible, bordered, clickable (scrolls to the alert).
export function DeployCheckPill({ check, loading, targetId }) {
  if (loading) {
    return (
      <span className="deploy-pill" data-status="loading" title="Reading what is deployed">
        <Icon name="clock" size={13} /> Checking deploy…
      </span>
    )
  }
  if (!needsConfirmation(check)) return null
  return (
    <button
      type="button"
      className="deploy-pill"
      data-status={check.status}
      title={(check.lines || []).join('\n')}
      onClick={() => {
        const el = targetId && document.getElementById(targetId)
        if (el) el.scrollIntoView({ behavior: 'smooth', block: 'center' })
      }}
    >
      <Icon name="alert" size={13} />
      {deployCheckTitle(check)}
    </button>
  )
}

// The full warning: one line per repo and environment, plus notes.
export function DeployCheckAlert({ check, id, action }) {
  if (!check) return null
  const warn = needsConfirmation(check)
  const notes = check.notes || []
  if (!warn && !notes.length) return null
  const when = fmtTime(check.checked_at)
  return (
    <div id={id} className="deploy-check">
      <Alert
        tone={warn ? 'warning' : 'muted'}
        title={warn ? `${deployCheckTitle(check)} · ${check.step_label || 'sign-off'}` : 'Deploy check'}
        action={action}
      >
        {warn && (
          <ul className="deploy-lines">
            {(check.lines || []).map((l) => <li key={l}>{l}</li>)}
          </ul>
        )}
        {notes.length > 0 && (
          <ul className="deploy-lines deploy-notes">
            {notes.map((l) => <li key={l}>{l}</li>)}
          </ul>
        )}
        {/* Which PR the check treated as the fix, and why. */}
        {(check.match || []).length > 0 && (
          <ul className="deploy-lines deploy-notes deploy-match">
            {check.match.map((l) => <li key={l}>{l}</li>)}
          </ul>
        )}
        <div className="deploy-meta">
          {warn ? 'You can still proceed, after confirming. ' : ''}
          {when ? `Read from the deployment config at ${when}.` : ''}
        </div>
      </Alert>
    </div>
  )
}
