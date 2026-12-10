export default function HumanTestedCheckbox({ checked, onChange, label }) {
  return (
    <div>
      <label className="cbx-label">
        <input type="checkbox" checked={checked} onChange={(event) => onChange(event.target.checked)} />
        <span>I tested this by hand (adds the {label} label)</span>
      </label>
      {checked && (
        <div className="uat-muted" role="status">
          Jira will record your hand-testing when you sign off.
        </div>
      )}
    </div>
  )
}
