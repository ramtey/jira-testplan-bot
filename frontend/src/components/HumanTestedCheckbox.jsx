import { useId } from 'react'
import { handTestedLine } from '../utils/uatResults'
import UserSearchInput from './UserSearchInput'

export default function HumanTestedCheckbox({ state }) {
  const { checked, setChecked, by, setBy, label } = state
  const inputId = useId()
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--s-3)' }}>
      <label className="cbx-label">
        <input type="checkbox" checked={checked} onChange={(event) => setChecked(event.target.checked)} />
        <span>I tested this by hand (adds the {label} label)</span>
      </label>
      {checked && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 'var(--s-3)', maxWidth: 420 }}>
          <label className="lbl" htmlFor={inputId}>Tested by</label>
          <input
            id={inputId}
            type="text"
            className="inp"
            maxLength={100}
            placeholder="Name, or leave empty for no name"
            value={by}
            onChange={(event) => setBy(event.target.value)}
          />
          <UserSearchInput
            placeholder="Or pick the person from Jira…"
            onPick={(person) => setBy(person.name, person.accountId)}
          />
          <div className="uat-muted" role="status">
            Jira will record “{handTestedLine(by)}” when you sign off.
          </div>
        </div>
      )}
    </div>
  )
}
