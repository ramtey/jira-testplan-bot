/**
 * UAT review: the one human checkpoint of a runner's results.
 *
 * Shows the ticket's latest UAT run. While it awaits review the reviewer can
 * override any case (recorded with them as actor), pick the next step and
 * Approve & post. Filing a bug is a separate action. The comment preview is
 * the same formatter the backend posts with.
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { API_BASE_URL, useJiraTicketUrl } from '../config'
import HumanTestedCheckbox from './HumanTestedCheckbox'
import { useHumanTested } from '../hooks/useHumanTested'
import { Alert, Btn, Chip, Coll, ErrNote, SectLbl } from './ui'
import Icon from './Icon'
import { DeployCheckAlert, DeployCheckPill } from './DeployCheck'
import { needsConfirmation } from '../utils/deployCheck'
import { announceSignoff } from '../utils/resultsSlack'
import {
  NEXT_STEP_LABELS,
  NOT_RUN_LABELS,
  formatUatResultsAsJira,
  groupCases,
  nextStepLabel,
} from '../utils/uatResults'

const STEP_OPTIONS = [null, 'pass-to-uat', 'fail-to-in-progress', 'fail-to-todo']

const OUTCOME_TEXT = {
  attachments_failed: 'Attaching the video or failure frames failed',
  comment_failed: 'Writing the results comment failed',
  transition_failed: 'The comment landed, but moving the ticket failed',
  human_tested_label_failed: 'Posting finished, but adding the hand-tested label failed',
  pending: 'Posting did not finish',
}

const errorText = async (res) => {
  try {
    const body = await res.json()
    const d = body?.detail
    if (d && typeof d === 'object') return d.message || d.error || JSON.stringify(d)
    return d || `HTTP ${res.status}`
  } catch {
    return `HTTP ${res.status}`
  }
}

const fmtDuration = (s) => {
  if (s == null) return null
  const m = Math.floor(s / 60)
  return m ? `${m}m ${s % 60}s` : `${s}s`
}

const fileName = (ref) => String(ref || '').split('/').pop()

function Evidence({ result }) {
  const ev = result?.evidence || []
  if (!ev.length) return null
  return (
    <ul className="uat-evidence">
      {ev.map((e, i) => (
        <li key={i}>
          <span className="uat-ev-kind">{e.kind}</span>
          <span>
            {e.text}
            {e.ref && <> <code title={e.ref}>{fileName(e.ref)}</code></>}
            {e.at_s != null && <span className="uat-muted"> at {e.at_s}s</span>}
          </span>
        </li>
      ))}
    </ul>
  )
}

function CaseRow({ c, open, onOverride, busy }) {
  const [failing, setFailing] = useState(false)
  const [note, setNote] = useState('')
  const r = c.result
  const actor = r?.actor?.kind === 'human' ? (r.actor.name || r.actor.email || 'you') : r?.actor?.kind === 'agent' ? 'runner' : null
  return (
    <div className="uat-case">
      <div className="uat-case-head">
        <span className="uat-case-title">{c.title || c.id}</span>
        <span className="uat-muted uat-mono">{c.id}</span>
        {r?.flaky && <Chip size="sm" dot dotColor="var(--warning)">flaky</Chip>}
        {actor && <span className="uat-muted">by {actor}{r?.source === 'review' ? ' (override)' : ''}</span>}
      </div>
      {c.skipped && !r && (
        <div className="uat-detail">Not rerun: passed by {c.skipped.by}{c.skipped.at ? ` at ${c.skipped.at}` : ''}.</div>
      )}
      {c.skip_withdrawn && (
        <div className="uat-detail">Skipped as already passed, but that pass was withdrawn afterwards; nothing ran it.</div>
      )}
      {r?.not_run?.detail && <div className="uat-detail">{r.not_run.detail}</div>}
      {r?.build_proof && (
        <div className="uat-detail">
          Cleared {r.build_proof.cleared_code} on a proven build: tested{' '}
          {(r.build_proof.tested || []).map((t) => `${t.commit.slice(0, 9)}${t.source ? ` (${t.source})` : ''}`).join(', ')}
          , which contains {(r.build_proof.fix_commits || []).map((f) => `${f.repo} ${f.commit.slice(0, 9)}`).join(', ')}.
        </div>
      )}
      <Evidence result={r} />
      {r?.draft_note && <div className="uat-detail">{r.draft_note}</div>}
      {open && (
        <div className="uat-case-actions">
          {!failing ? (
            <>
              {r?.status !== 'passed' && !(c.skipped && !r) && (
                <Btn size="sm" variant="success-soft" icon="check" disabled={busy}
                  onClick={() => onOverride(c.id, 'passed', null)}>Mark passed</Btn>
              )}
              <Btn size="sm" variant="danger-soft" icon="x" disabled={busy}
                onClick={() => setFailing(true)}>Mark failed…</Btn>
            </>
          ) : (
            <>
              <input className="uat-input" autoFocus placeholder="What failed?" value={note}
                onChange={(e) => setNote(e.target.value)} />
              <Btn size="sm" variant="danger" disabled={busy || !note.trim()}
                onClick={() => onOverride(c.id, 'failed', note.trim()).then(() => setFailing(false))}>Record failure</Btn>
              <Btn size="sm" variant="ghost" onClick={() => setFailing(false)}>Cancel</Btn>
            </>
          )}
        </div>
      )}
    </div>
  )
}

function JiraLink({ issueKey }) {
  const url = useJiraTicketUrl(issueKey)
  return url ? <a href={url} target="_blank" rel="noreferrer">{issueKey}</a> : issueKey
}

function BugDraft({ draft, busy, onFile }) {
  const [confirming, setConfirming] = useState(false)
  const candidates = draft.candidates || []
  const strongestCandidate = candidates.find((candidate) => candidate.strength === 'strong')
  if (draft.state === 'duplicate_check_unavailable') {
    return <Alert tone="warning" title={draft.title}>Jira duplicate check unavailable. Reload to retry.</Alert>
  }
  return (
    <div className="uat-draft">
      <strong className="uat-case-title">{draft.title}</strong>
      <div className="uat-detail"><strong>Where</strong> {draft.where}</div>
      <div className="uat-detail"><strong>Goal</strong> {draft.expected}</div>
      <div className="uat-detail"><strong>Steps to reproduce</strong></div>
      <ol className="uat-draft-steps">{draft.steps.map((step, i) => <li key={i}>{step}</li>)}</ol>
      <div className="uat-detail"><strong>Expected</strong> {draft.expected}</div>
      <div className="uat-detail"><strong>Actual</strong> {draft.actual}</div>
      <div className="uat-detail"><strong>Related ticket</strong> <JiraLink issueKey={draft.linked_ticket} /></div>
      {draft.cases?.length > 0 && (
        <div className="uat-detail">
          <strong>Failed cases</strong>
          <ul className="uat-draft-steps">{draft.cases.map((c) => (
            <li key={c.id}>{c.title} <span className="uat-muted uat-mono">{c.id}</span></li>
          ))}</ul>
        </div>
      )}
      {draft.likely_cause && <div className="uat-detail"><strong>Possible cause from Bug Lens</strong> {draft.likely_cause}</div>}
      {draft.evidence?.some((item) => item.url) && (
        <div className="uat-detail uat-draft-links">
          <strong>Evidence</strong>
          {draft.evidence.map((item, i) => item.url && (
            <a key={i} href={item.url.startsWith('/') ? `${API_BASE_URL}${item.url}` : item.url}
              target="_blank" rel="noreferrer">{item.label}</a>
          ))}
        </div>
      )}
      {candidates.length > 0 && (
        <div className="uat-detail">
          <strong>{draft.known_duplicate ? 'Already reported' : 'Possible duplicates'}</strong>
          <ul className="uat-draft-steps">{candidates.map((candidate) => (
            <li key={candidate.key}>
              <JiraLink issueKey={candidate.key} /> {candidate.summary}
              {candidate.strength === 'strong' && <strong> · Strong match</strong>}
            </li>
          ))}</ul>
        </div>
      )}
      {draft.jira_key && <div className="uat-detail">Filed as <JiraLink issueKey={draft.jira_key} />.</div>}
      {['filing', 'filing_unknown'].includes(draft.state) && (
        <div className="uat-detail">Filing started. Check Jira to confirm whether the bug was created.</div>
      )}
      {draft.filing_disabled_reason && <div className="uat-detail">{draft.filing_disabled_reason}</div>}
      {draft.can_file && (
        <div className="uat-case-actions">
          {confirming ? (
            <>
              {strongestCandidate && (
                <strong className="uat-detail">
                  Possible duplicate of <JiraLink issueKey={strongestCandidate.key} />, file anyway?
                </strong>
              )}
              <span className="uat-muted">
                Confirm you have approval to file{candidates.length ? ' and reviewed the possible duplicates' : ''}.
              </span>
              <Btn variant="primary" size="sm" loading={busy} onClick={() => {
                setConfirming(false)
                onFile(draft.result_id, candidates.map((candidate) => candidate.key))
              }}>Confirm filing</Btn>
              <Btn variant="secondary" size="sm" disabled={busy} onClick={() => setConfirming(false)}>Cancel</Btn>
            </>
          ) : (
            <Btn variant="secondary" size="sm" disabled={busy} onClick={() => setConfirming(true)}>File bug</Btn>
          )}
        </div>
      )}
    </div>
  )
}

function Group({ title, tone, cases, open, onOverride, busy, defaultOpen }) {
  if (!cases.length) return null
  return (
    <Coll
      icon={tone === 'danger' ? 'x-circle' : tone === 'success' ? 'check-circle' : 'info'}
      title={`${title} (${cases.length})`}
      defaultOpen={defaultOpen}
    >
      {cases.map((c) => <CaseRow key={c.id} c={c} open={open} onOverride={onOverride} busy={busy} />)}
    </Coll>
  )
}

export default function UatReviewPanel({ ticketKey }) {
  const [runs, setRuns] = useState(null)
  const [view, setView] = useState(null)
  const [error, setError] = useState(null)
  const [actionError, setActionError] = useState(null)
  const [busy, setBusy] = useState(false)
  const [nextStep, setNextStep] = useState(undefined)
  const [notes, setNotes] = useState('')
  const [rejecting, setRejecting] = useState(false)
  const humanTested = useHumanTested()
  const humanTestedLabel = humanTested.label
  const humanTestedChoice = useMemo(
    () => (humanTested.checked ? { by: humanTested.by } : null),
    [humanTested.checked, humanTested.by],
  )
  // The sign-off deploy check (step uat): is each repo's fix on integ?
  const [deploy, setDeploy] = useState(null)
  const [deployLoading, setDeployLoading] = useState(false)
  const [confirmingDeploy, setConfirmingDeploy] = useState(false)
  const [proceedReason, setProceedReason] = useState('')
  // Responses for a ticket the panel has since left are dropped.
  const keyRef = useRef(ticketKey)
  keyRef.current = ticketKey

  const load = useCallback(async () => {
    const key = ticketKey
    setError(null)
    try {
      const res = await fetch(`${API_BASE_URL}/tickets/${key}/uat-runs`)
      if (!res.ok) throw new Error(await errorText(res))
      const data = await res.json()
      if (keyRef.current !== key) return
      setRuns(data.runs || [])
      const latest = (data.runs || [])[0]
      if (!latest) { setView(null); return }
      const r2 = await fetch(`${API_BASE_URL}/uat-runs/${latest.run_id}/review`)
      if (!r2.ok) throw new Error(await errorText(r2))
      const v = await r2.json()
      if (keyRef.current !== key) return
      setView(v)
    } catch (e) {
      if (keyRef.current === key) setError(`Could not load UAT runs: ${e.message}`)
    }
  }, [ticketKey])

  useEffect(() => { load() }, [load])

  const awaitingReview = view?.status === 'awaiting_review'
  const loadDeploy = useCallback(async () => {
    const key = ticketKey
    setDeployLoading(true)
    try {
      const res = await fetch(`${API_BASE_URL}/tickets/${key}/deploy-check?step=uat`)
      const data = res.ok ? await res.json() : {
        status: 'unconfirmed', needs_confirmation: true, step: 'uat', step_label: 'Pass to UAT',
        families: [], notes: [], lines: [`couldn't confirm deploy: the check answered HTTP ${res.status}`],
      }
      if (keyRef.current === key) setDeploy(data)
    } catch (e) {
      if (keyRef.current === key) {
        setDeploy({
          status: 'unconfirmed', needs_confirmation: true, step: 'uat', step_label: 'Pass to UAT',
          families: [], notes: [], lines: [`couldn't confirm deploy: ${e.message}`],
        })
      }
    } finally {
      if (keyRef.current === key) setDeployLoading(false)
    }
  }, [ticketKey])

  useEffect(() => {
    setDeploy(null)
    setConfirmingDeploy(false)
    setProceedReason('')
    if (awaitingReview) loadDeploy()
  }, [awaitingReview, loadDeploy])

  const jiraUrl = useJiraTicketUrl(view?.ticket_key)
  const groups = useMemo(() => (view ? groupCases(view) : null), [view])
  const step = nextStep === undefined ? view?.derived_next_step ?? null : nextStep
  const deployWarns = needsConfirmation(deploy)
  const preview = useMemo(
    () => (view ? formatUatResultsAsJira(view, {
      nextStep: step,
      notes,
      ...(view.status === 'awaiting_review' ? {
        humanTested: humanTestedChoice,
        deployCheck: deploy,
        deployOverride: deployWarns && step === 'pass-to-uat'
          ? { actor: { name: 'You' }, reason: proceedReason.trim() || null }
          : null,
      } : {}),
    }) : ''),
    [view, step, notes, deploy, deployWarns, proceedReason, humanTestedChoice],
  )

  if (error) return <ErrNote error={error} style={{ padding: 0, marginTop: 'var(--s-5)' }} />
  if (!runs || !view) return null

  const post = async (path, body) => {
    setBusy(true)
    setActionError(null)
    try {
      const res = await fetch(`${API_BASE_URL}/uat-runs/${view.run_id}/${path}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      })
      if (res.status === 409 && path === 'approve') {
        // The server's own deploy check warned: show it and ask, never post.
        const body = await res.clone().json().catch(() => null)
        if (body?.detail?.error === 'deploy_unconfirmed') {
          if (body.detail.deploy_check) setDeploy(body.detail.deploy_check)
          setConfirmingDeploy(true)
          return
        }
      }
      if (!res.ok) throw new Error(await errorText(res))
      const v = await res.json()
      if (path === 'approve' && v?.tracker?.outcome === 'posted') announceSignoff(ticketKey)
      if (keyRef.current === ticketKey) {
        setView(v)
        setConfirmingDeploy(false)
      }
    } catch (e) {
      setActionError(e.message)
    } finally {
      setBusy(false)
    }
  }

  const onOverride = (caseId, status, note) => post('review/results', { case_id: caseId, status, note })

  const onFile = (resultId, candidates) => post(`bug-drafts/${resultId}/file`, {
    confirmed: true,
    reviewed_candidates: candidates,
  })

  const awaiting = view.status === 'awaiting_review'
  const tracker = view.tracker || {}
  const pendingHumanTested = view.review?.human_tested && !tracker.human_tested_label_added
  const approveBody = { next_step: step, notes, ...humanTested.payload }
  const stale = !view.plan?.live
  const agentPasses = groups.passed.filter((c) => c.result?.actor?.kind === 'agent')
  const otherPasses = groups.passed.filter((c) => c.result?.actor?.kind !== 'agent')
  const flatten = (byCode) => Object.entries(byCode)
  const commentUrl = jiraUrl && tracker.comment_id ? `${jiraUrl}?focusedCommentId=${tracker.comment_id}` : null
  const denials = Object.values(view.permission_denials || {}).reduce((n, d) => n + d.length, 0)

  let statusChip
  if (view.status === 'running') statusChip = <Chip size="sm" dot dotColor="var(--accent)" pulse>Running</Chip>
  else if (awaiting) statusChip = <Chip size="sm" dot dotColor="var(--warning)" pulse>Awaiting your review</Chip>
  else if (view.status === 'approved' && tracker.outcome === 'signed_off') statusChip = <Chip size="sm" dot dotColor="var(--success)">Reviewed · signed off via {view.review?.signoff?.source || 'sign-off'}</Chip>
  else if (view.status === 'approved' && tracker.outcome === 'posted') statusChip = <Chip size="sm" dot dotColor="var(--success)">Approved · posted</Chip>
  else if (view.status === 'approved') statusChip = <Chip size="sm" dot dotColor="var(--danger)">Approved · post incomplete</Chip>
  else if (view.status === 'signing_off') statusChip = <Chip size="sm" dot dotColor="var(--warning)">Sign-off unfinished</Chip>
  else if (view.status === 'queued') statusChip = <Chip size="sm" dot dotColor="var(--accent)">Queued</Chip>
  else if (view.status === 'waiting_for_build') statusChip = <Chip size="sm" dot dotColor="var(--warning)">Waiting for a deploy</Chip>
  else if (view.status === 'nothing_to_run') statusChip = <Chip size="sm" dot dotColor="var(--success)">Nothing to run</Chip>
  else statusChip = <Chip size="sm" dot dotColor="var(--fg-faint)">{view.status}</Chip>

  return (
    <div className="card uat-review" style={{ marginTop: 'var(--s-5)' }}>
      <div className="uat-head">
        <Icon name="beaker" size={14} style={{ color: 'var(--accent)' }} />
        <span className="uat-title">UAT run {view.run_id}</span>
        {statusChip}
        <span className="uat-muted">
          plan v{view.plan_version} · {view.counts.passed} passed · {view.counts.failed} failed · {view.counts.not_run} not run
          {view.counts.skipped ? ` · ${view.counts.skipped} already passed` : ''}
        </span>
        <span style={{ flex: 1 }} />
        <span className="uat-muted">
          {[view.cost_usd != null && `$${Number(view.cost_usd).toFixed(2)}`, fmtDuration(view.duration_s),
            denials ? `${denials} permission denial${denials === 1 ? '' : 's'}` : null].filter(Boolean).join(' · ')}
        </span>
        <Btn variant="ghost" size="sm" icon="refresh" onClick={load} title="Reload this run">Reload</Btn>
      </div>

      <div className="uat-body">
        {stale && (
          <Alert tone="warning" title="This run tested a plan that is no longer live">
            {view.plan?.live_plan_id
              ? `The live plan is v${view.plan.live_plan_version}. Posting is blocked; start a new run on the live plan.`
              : 'No plan of this ticket is live in Jira. Posting is blocked.'}
          </Alert>
        )}
        {view.status === 'running' && (
          <Alert tone="info" title="Still running">The review opens when every runner has finished. Reload to check.</Alert>
        )}
        {(view.status === 'queued' || view.status === 'waiting_for_build') && (
          <Alert tone="info" title={view.status === 'queued' ? 'Queued for the dispatcher' : 'Waiting for a deploy'}>
            {view.status_reason || 'The dispatcher picks it up on its next tick.'}
            {' '}The review opens when nothing is left to run.
          </Alert>
        )}
        {view.status === 'nothing_to_run' && (
          <Alert tone="muted" title="Nothing to run">
            {view.status_reason || 'Every case already had a pass.'} No review and no Jira comment.
          </Alert>
        )}
        {(view.status === 'superseded' || view.status === 'cancelled') && view.status_reason && (
          <Alert tone="muted" title={view.status === 'superseded' ? 'Superseded' : 'Cancelled'}>{view.status_reason}</Alert>
        )}

        {(view.builds || []).some((b) => (b.wrong_build || []).length) && (
          <Alert tone="warning" title="Integ is not on a dev build">
            {[...new Set(view.builds.flatMap((b) => b.wrong_build || []))].join('; ')}
          </Alert>
        )}

        {(view.builds || []).length > 0 && (
          <div className="uat-builds">
            {view.builds.map((b) => (
              <span key={b.repo} className="uat-build" data-status={b.status} title={b.detail || ''}>
                {b.repo}: {b.status}{b.env ? ` (${b.env})` : ''}
              </span>
            ))}
          </div>
        )}

        <Group title="Failed" tone="danger" cases={groups.failed} open={awaiting} onOverride={onOverride} busy={busy} defaultOpen />
        <Group title="Runner passes, pending your review" tone="success" cases={agentPasses} open={awaiting} onOverride={onOverride} busy={busy} defaultOpen />
        <Group title="Passed by a person" tone="success" cases={otherPasses} open={awaiting} onOverride={onOverride} busy={busy} />
        {flatten(groups.needsPerson).map(([code, cases]) => (
          <Group key={code} title={`Still needs a person: ${NOT_RUN_LABELS[code] || code}`} cases={cases} open={awaiting} onOverride={onOverride} busy={busy} />
        ))}
        {flatten(groups.blocked).map(([code, cases]) => (
          <Group key={code} title={`Not run: ${NOT_RUN_LABELS[code] || code}`} cases={cases} open={awaiting} onOverride={onOverride} busy={busy} />
        ))}
        <Group title="No result recorded" cases={groups.noResult} open={awaiting} onOverride={onOverride} busy={busy} />
        <Group title="Already passed, not rerun" tone="success" cases={groups.skipped} open={awaiting} onOverride={onOverride} busy={busy} />

        <div className="uat-media uat-muted">
          <Icon name="paperclip" size={12} />{' '}
          {view.media?.published?.link || view.media?.video?.url
            ? <a href={view.media.published?.link || `${API_BASE_URL}${view.media.video.url}`}
                target="_blank" rel="noreferrer">Watch walkthrough video</a>
            : view.media?.published?.attachment_id && jiraUrl
              ? <a href={`${new URL(jiraUrl).origin}/secure/attachment/${view.media.published.attachment_id}/${encodeURIComponent(view.media.published.name)}`}
                  target="_blank" rel="noreferrer">Watch walkthrough video</a>
              : 'No walkthrough recording for this run'}
          {(view.media?.fail_frames || []).length > 0 && ` · ${view.media.fail_frames.length} failure frame(s)`}
        </div>

        {view.bug_drafts?.length > 0 && (
          <div className="uat-decision">
            <SectLbl>Bug drafts</SectLbl>
            {view.bug_drafts.map((draft) => (
              <BugDraft key={draft.result_id} draft={draft} busy={busy} onFile={onFile} />
            ))}
          </div>
        )}
        {actionError && <Alert tone="danger" title="Action failed">{actionError}</Alert>}

        {awaiting && (
          <div className="uat-decision">
            <SectLbl>Next step</SectLbl>
            <div className="uat-steps" role="radiogroup">
              {STEP_OPTIONS.map((s) => (
                <label key={String(s)} className="uat-step" data-active={step === s ? 'true' : 'false'}>
                  <input type="radio" name="uat-next-step" checked={step === s} onChange={() => setNextStep(s)} />
                  {s ? NEXT_STEP_LABELS[s] : 'Stay in testing'}
                  {s === view.derived_next_step && <span className="uat-muted"> (suggested)</span>}
                </label>
              ))}
            </div>
            <textarea className="uat-input" rows={2} placeholder="Notes for the developer (optional)"
              value={notes} onChange={(e) => setNotes(e.target.value)} />
            <DeployCheckAlert id="uat-deploy-check" check={deploy}
              action={<Btn variant="ghost" size="sm" icon="refresh" loading={deployLoading}
                onClick={loadDeploy} title="Read the deploy state again">Recheck</Btn>} />
            <Coll icon="message" title="Comment preview" preview="exactly what will be posted">
              <pre className="uat-preview">{preview}</pre>
            </Coll>
            {!rejecting && <HumanTestedCheckbox state={humanTested} />}
            {confirmingDeploy && step === 'pass-to-uat' ? (
              <div className="uat-actions deploy-confirm">
                <DeployCheckPill check={deploy} targetId="uat-deploy-check" />
                <input className="uat-input" placeholder="Why pass anyway? (optional, recorded)"
                  value={proceedReason} onChange={(e) => setProceedReason(e.target.value)} />
                <Btn variant="primary" icon="send" loading={busy} disabled={stale}
                  onClick={() => post('approve', {
                    ...approveBody, proceed_anyway: true,
                    proceed_reason: proceedReason.trim() || null,
                  })}>
                  Proceed anyway & post
                </Btn>
                <Btn variant="ghost" disabled={busy} onClick={() => setConfirmingDeploy(false)}>Cancel</Btn>
              </div>
            ) : !rejecting ? (
              <div className="uat-actions">
                <Btn variant="primary" icon="send" loading={busy} disabled={stale}
                  onClick={() => (deployWarns && step === 'pass-to-uat'
                    ? setConfirmingDeploy(true)
                    : post('approve', approveBody))}>
                  Approve & post{step ? ` · ${nextStepLabel(step)}` : ''}{deployWarns && step === 'pass-to-uat' ? '…' : ''}
                </Btn>
                <DeployCheckPill check={deploy} loading={deployLoading} targetId="uat-deploy-check" />
                <Btn variant="danger-soft" icon="x" disabled={busy} onClick={() => setRejecting(true)}>Reject…</Btn>
              </div>
            ) : (
              <div className="uat-actions">
                <span className="uat-muted">Run results stay out of Jira and won’t count.</span>
                <Btn variant="danger" loading={busy} onClick={() => post('reject', { notes })}>Reject run</Btn>
                <Btn variant="ghost" onClick={() => setRejecting(false)}>Cancel</Btn>
              </div>
            )}
          </div>
        )}

        {view.status === 'approved' && tracker.outcome === 'signed_off' && (
          <Alert tone="success" title={`Reviewed through ${view.review?.signoff?.source || 'sign-off'}`}>
            The ticket was {view.review?.signoff?.outcome === 'fail' ? 'failed' : 'passed'} there, and that sign-off
            wrote the QA note and moved the ticket, so this run posts nothing. Its agent results count.
          </Alert>
        )}
        {view.status === 'approved' && tracker.outcome !== 'signed_off' && (
          tracker.outcome === 'posted' ? (
            <Alert tone="success" title="Posted to Jira">
              Results comment {tracker.comment_updated ? 'updated' : 'written'}
              {commentUrl && <> (<a href={commentUrl} target="_blank" rel="noreferrer">open</a>)</>}
              {(tracker.attachments || []).length > 0 && `; attached ${tracker.attachments.map((a) => a.name).join(', ')}`}
              {tracker.transition?.target_status
                ? `; moved to ${tracker.transition.target_status}, assigned to ${tracker.transition.assigned_to}.`
                : '; ticket left where it was.'}
              {tracker.human_tested_label_added && ` Added the ${humanTestedLabel} label.`}
            </Alert>
          ) : (
            <Alert tone="danger" title={OUTCOME_TEXT[tracker.outcome] || 'Posting did not finish'}
              action={<Btn variant="secondary" size="sm" icon="refresh" loading={busy}
                onClick={() => post('approve', pendingHumanTested ? { human_tested: true } : {})}>
                {pendingHumanTested ? 'Retry hand-tested sign-off' : 'Retry post'}
              </Btn>}>
              {tracker.error || 'The approval is recorded. Retry resumes from the step that failed.'}
            </Alert>
          )
        )}
        {view.status === 'rejected' && (
          <Alert tone="muted" title="Rejected">
            Run results were rejected.{view.review?.notes ? ` Notes: ${view.review.notes}` : ''}
          </Alert>
        )}
      </div>
    </div>
  )
}
