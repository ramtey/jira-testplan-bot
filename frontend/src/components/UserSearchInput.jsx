import { useEffect, useRef, useState } from 'react'
import { API_BASE_URL } from '../config'
import Icon from './Icon'

// Typeahead for people who never touched the ticket. Debounces onto the
// server-side Jira user-search endpoint so keystrokes don't hammer it, and
// filters out anyone already in the picker (picking them again would be a
// no-op and just clutters the dropdown). Silent on network failure — the
// dropdown stays empty rather than showing an error, matching how the
// pr-looms / pr-contributor fetches behave elsewhere in this form.
export default function UserSearchInput({
  excludeAccountIds, currentUserAccountId, onPick, disabled,
  placeholder = 'Search anyone in Jira by name or email…',
}) {
  const [query, setQuery] = useState('')
  const [results, setResults] = useState([])
  const [isFocused, setIsFocused] = useState(false)
  const [isLoading, setIsLoading] = useState(false)
  const blurTimerRef = useRef(null)

  useEffect(() => {
    const trimmed = query.trim()
    if (trimmed.length < 2) {
      setResults([])
      setIsLoading(false)
      return
    }
    const controller = new AbortController()
    setIsLoading(true)
    const timer = setTimeout(async () => {
      try {
        const response = await fetch(
          `${API_BASE_URL}/issue/users/search?q=${encodeURIComponent(trimmed)}&limit=8`,
          { signal: controller.signal }
        )
        if (!response.ok) {
          setResults([])
          return
        }
        const data = await response.json().catch(() => ({}))
        setResults(Array.isArray(data?.results) ? data.results : [])
      } catch (err) {
        if (err?.name !== 'AbortError') setResults([])
      } finally {
        setIsLoading(false)
      }
    }, 200)
    return () => {
      controller.abort()
      clearTimeout(timer)
    }
  }, [query])

  useEffect(() => () => {
    if (blurTimerRef.current) clearTimeout(blurTimerRef.current)
  }, [])

  // Exclude anyone already in the picker AND the current user — nobody
  // needs to @-mention or assign to themselves from this form.
  const excluded = new Set(excludeAccountIds || [])
  if (currentUserAccountId) excluded.add(currentUserAccountId)
  const visibleResults = results.filter((r) => !excluded.has(r.account_id))
  const showDropdown = isFocused && query.trim().length >= 2

  return (
    <div style={{ position: 'relative' }}>
      <input
        type="text"
        className="inp"
        placeholder={placeholder}
        value={query}
        onChange={(e) => setQuery(e.target.value)}
        onFocus={() => {
          if (blurTimerRef.current) clearTimeout(blurTimerRef.current)
          setIsFocused(true)
        }}
        onBlur={() => {
          // Delay so a click on a result registers before we tear the
          // dropdown down (mousedown → blur → click order).
          blurTimerRef.current = setTimeout(() => setIsFocused(false), 120)
        }}
        disabled={disabled}
      />
      {showDropdown && (
        <div
          role="listbox"
          style={{
            position: 'absolute',
            top: 'calc(100% + 6px)',
            left: 0,
            right: 0,
            background: 'var(--bg-overlay)',
            border: '1px solid var(--line-strong)',
            borderRadius: 'var(--r-md)',
            boxShadow: '0 12px 32px rgba(0,0,0,.45), 0 2px 6px rgba(0,0,0,.35)',
            zIndex: 20,
            maxHeight: 260,
            overflowY: 'auto',
            padding: 4,
          }}
        >
          {isLoading && visibleResults.length === 0 && (
            <div style={{ padding: '10px 12px', fontSize: 'var(--t-xs)', color: 'var(--fg-subtle)' }}>
              Searching…
            </div>
          )}
          {!isLoading && visibleResults.length === 0 && (
            <div style={{ padding: '10px 12px', fontSize: 'var(--t-xs)', color: 'var(--fg-subtle)' }}>
              {query.trim().length < 2 ? 'Type at least 2 characters.' : 'No matches.'}
            </div>
          )}
          {visibleResults.map((r) => (
            <button
              key={r.account_id}
              type="button"
              role="option"
              onMouseDown={(e) => {
                // Fire on mousedown so the input's onBlur (which hides the
                // dropdown) doesn't win the race and swallow the click.
                e.preventDefault()
                onPick({ accountId: r.account_id, name: r.display_name })
                setQuery('')
                setResults([])
              }}
              style={{
                display: 'flex',
                alignItems: 'center',
                gap: 8,
                width: '100%',
                textAlign: 'left',
                padding: '8px 10px',
                background: 'transparent',
                border: 'none',
                borderRadius: 'var(--r-sm)',
                cursor: 'pointer',
                fontSize: 'var(--t-sm)',
                color: 'var(--fg)',
                transition: 'background 80ms',
              }}
              onMouseEnter={(e) => (e.currentTarget.style.background = 'rgba(255,255,255,.06)')}
              onMouseLeave={(e) => (e.currentTarget.style.background = 'transparent')}
            >
              <Icon name="plus" size={12} style={{ color: 'var(--fg-subtle)' }} />
              {r.display_name}
            </button>
          ))}
        </div>
      )}
    </div>
  )
}
