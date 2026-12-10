import { useCallback, useState } from 'react'
import { useHumanTestedConfig } from '../config'

// State for one sign-off form. The "Tested by" name starts as the configured
// operator (empty when none is set) until the person changes it, so a name is
// only ever sent once someone has checked the box and left it in the field.
export function useHumanTested() {
  const { by: configuredBy, label } = useHumanTestedConfig()
  const [checked, setChecked] = useState(false)
  const [edit, setEdit] = useState(null)
  const by = edit ? edit.by : configuredBy
  const accountId = edit ? edit.accountId : null
  const reset = useCallback(() => {
    setChecked(false)
    setEdit(null)
  }, [])
  return {
    checked,
    setChecked,
    by,
    accountId,
    label,
    setBy: (name, id = null) => setEdit({ by: name, accountId: id }),
    reset,
    // What the sign-off request carries; nothing at all while unchecked.
    payload: checked
      ? {
          human_tested: true,
          human_tested_by: by.trim() || null,
          human_tested_by_account_id: accountId,
        }
      : {},
  }
}
