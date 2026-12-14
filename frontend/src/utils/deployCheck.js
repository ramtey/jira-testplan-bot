// The sign-off deploy check (GET /tickets/{key}/deploy-check), as the UI and
// the UAT results comment say it. The backend decides the status; this file
// only words it. Plain JS so the comment formatter can run it under node.
//
// status: 'ok' (nothing to confirm), 'warning' (a read shows a fix missing,
// or integ on another branch's build: `wrong_build` lists those, n30),
// 'unconfirmed' (a read failed: "couldn't confirm deploy", never "deployed").

export const needsConfirmation = (check) => Boolean(check && check.needs_confirmation)

// Short title for the warning pill and alert.
export const deployCheckTitle = (check) => {
  if (!check) return null
  if (check.status === 'warning') {
    const missing = (check.repos || []).some((r) => r.state === 'not_deployed')
    if ((check.wrong_build || []).length && !missing) return 'Integ is not on a dev build'
    const fams = check.step === 'release' ? 'staging or prod' : (check.families || []).join(' / ')
    return `Fix not on ${fams || 'the test environment'}`
  }
  if (check.status === 'unconfirmed') return "Couldn't confirm deploy"
  return null
}

const fmtAt = (at) => (at ? `${String(at).slice(0, 16).replace('T', ' ')} UTC` : null)

// One plain line for a Jira comment posted while the warning was active, or
// null when there was nothing to warn about. `override` is the recorded
// "proceed anyway" ({actor: {name, email}, at, reason}), when there was one.
export const deployCheckLine = (check, override) => {
  if (!check || check.status === 'ok' || !(check.lines || []).length) return null
  const head = check.status === 'warning' ? 'Deploy check' : "Deploy check (couldn't confirm)"
  let line = `**${head}:** ${check.lines.join('; ')}.`
  if (override) {
    const who = override.actor?.name || override.actor?.email || 'the reviewer'
    const at = fmtAt(override.at)
    line += ` ${who} chose to proceed anyway${at ? ` at ${at}` : ''}.`
    if (override.reason) line += ` Reason: ${override.reason}`
  }
  return line
}

// The `envs` query value for the Pass to UAT form's "Tested in" chips.
export const envsParam = (environments) =>
  (environments || []).map((e) => String(e).trim()).filter(Boolean).join(',')
