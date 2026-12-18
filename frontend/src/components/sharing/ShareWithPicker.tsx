import { useId, useMemo, useState, type JSX } from 'react'

/** Who a thing can be shared with. `id` is the caller's own key (an agent's pk, a team's slug, …). */
export interface ShareRecipient {
  readonly kind: 'team' | 'agent' | 'person' | 'workspace'
  readonly id: string
  readonly name: string
  /** A heading the list is grouped under ("Teams", "Agents"); the order of first appearance is kept. */
  readonly group?: string
  /** A short line beside the name, such as a team's agents. */
  readonly detail?: string
}

/** More choices than this and the list waits for a few letters before showing anything. */
export const SHOW_ALL_UP_TO = 8

const KIND_WORD: Record<ShareRecipient['kind'], string> = { team: 'Team', agent: 'Agent', person: 'Person', workspace: 'Workspace' }

/** THE "add someone to share with" control, for connections, projects and apps alike. It offers `choices`
 *  (what is not shared yet; the caller leaves out what already is) grouped by `group`, filters them as the
 *  person types, and calls `onAdd` for each one picked, so several can be added one after another. With no
 *  choices it says `empty` instead of an empty list, as `AgentPicker` does. */
export function ShareWithPicker({
  choices,
  onAdd,
  empty,
  label = 'Add',
  placeholder = 'Type a name',
  disabled,
  testId = 'share-with-picker',
}: {
  choices: readonly ShareRecipient[]
  onAdd: (choice: ShareRecipient) => void
  empty: string
  label?: string
  placeholder?: string
  disabled?: boolean
  testId?: string
}): JSX.Element {
  const [query, setQuery] = useState('')
  const inputId = useId()
  const q = query.trim().toLowerCase()
  const shown = useMemo(() => {
    if (!q && choices.length > SHOW_ALL_UP_TO) return []
    return choices.filter((c) => !q || `${c.name} ${c.detail ?? ''}`.toLowerCase().includes(q))
  }, [choices, q])
  const groups = useMemo(() => {
    const out: { group: string; items: ShareRecipient[] }[] = []
    for (const c of shown) {
      const g = c.group ?? ''
      const at = out.find((x) => x.group === g)
      if (at) at.items.push(c)
      else out.push({ group: g, items: [c] })
    }
    return out
  }, [shown])

  if (choices.length === 0) {
    return <p className="text-[12px] text-muted-foreground" data-testid={`${testId}-empty`}>{empty}</p>
  }
  return (
    <div className="space-y-1" data-testid={testId}>
      <label htmlFor={inputId} className="text-sm font-medium text-foreground">{label}</label>
      <input
        id={inputId}
        type="search"
        placeholder={placeholder}
        value={query}
        disabled={disabled}
        onChange={(e) => setQuery(e.target.value)}
        className="block w-full max-w-sm rounded-md border border-input bg-input px-2 py-1 text-sm text-foreground"
      />
      {groups.map(({ group, items }) => (
        <div key={group} className="space-y-0.5 pt-1">
          {group && <p className="text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">{group}</p>}
          {items.map((c) => (
            <button
              key={`${c.kind}:${c.id}`}
              type="button"
              disabled={disabled}
              aria-label={`Add ${KIND_WORD[c.kind].toLowerCase()} ${c.name}`}
              className="block text-left text-sm text-primary hover:underline disabled:opacity-50"
              onClick={() => { onAdd(c); setQuery('') }}
            >
              + {c.name}
              {c.detail && <span className="ml-1 text-[12px] text-muted-foreground">{c.detail}</span>}
            </button>
          ))}
        </div>
      ))}
      {q && shown.length === 0 && <p className="text-[12px] text-muted-foreground">Nothing matches.</p>}
      {!q && choices.length > SHOW_ALL_UP_TO && (
        <p className="text-[12px] text-muted-foreground">Type a name to see the {choices.length} choices.</p>
      )}
    </div>
  )
}
