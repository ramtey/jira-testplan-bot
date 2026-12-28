// Which rail statuses get a count badge. Backlog-category statuses ('new':
// Backlog, and To Do on boards that put it there) are left out: a backlog can
// be huge and its number isn't actionable the way active/done counts are.
// Skunks' Kanban board 1622 puts a Backlog column (334 tickets) first (n64).
export function badgeStatusNames(statuses) {
  return (statuses || [])
    .filter((s) => s.status_category !== 'new')
    .map((s) => s.name)
}
