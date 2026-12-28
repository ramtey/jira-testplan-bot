import test from 'node:test'
import assert from 'node:assert/strict'

import { badgeStatusNames } from './statusBadges.js'

test('Kanban board 1622: the Backlog column comes first but gets no badge', () => {
  const statuses = [
    { name: 'Backlog', status_category: 'new' },
    { name: 'To Do', status_category: 'new' },
    { name: 'In Progress', status_category: 'indeterminate' },
    { name: 'Ready To Test', status_category: 'indeterminate' },
    { name: 'In Testing', status_category: 'indeterminate' },
    { name: 'Done', status_category: 'done' },
  ]
  assert.deepEqual(badgeStatusNames(statuses), ['In Progress', 'Ready To Test', 'In Testing', 'Done'])
})

test('no statuses means no badges', () => {
  assert.deepEqual(badgeStatusNames(null), [])
  assert.deepEqual(badgeStatusNames([]), [])
})
