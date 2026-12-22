import { useId, useMemo, useState, type JSX } from 'react'
import { ChevronDown } from 'lucide-react'

import { useComboboxNav } from '@/components/useComboboxNav'
import { KIND_WORD, RecipientIcon, type RecipientKind } from './recipients'

/** Who a thing can be shared with. `id` is the caller's own key (an agent's pk, a team's slug, …). */
export interface ShareRecipient {
  readonly kind: RecipientKind
  readonly id: string
  readonly name: string
  /** A heading the list is grouped under ("Teams", "Agents"); the order of first appearance is kept. */
  readonly group?: string
  /** A short line beside the name, such as a team's agents. */
  readonly detail?: string
}

/** THE "add someone to share with" control, for connections, projects and apps alike: a dropdown. Clicking it
 *  lists every choice, grouped by `group` and marked with its kind's icon, so one can be picked without typing;
 *  typing only narrows a long list. `choices` is what is not shared yet (the caller leaves out what already is),
 *  and `onAdd` is called for each one picked, so several can be added one after another. With no choices it
 *  says `empty` instead of an empty list, as `AgentPicker` does. */
export function ShareWithPicker({
  choices,
  onAdd,
  empty,
  label = 'Add',
  placeholder = 'Choose or type a name',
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
  const uid = useId()
  const [query, setQuery] = useState('')
  const q = query.trim().toLowerCase()
  const shown = useMemo(
    () => choices.filter((c) => !q || `${c.name} ${c.detail ?? ''}`.toLowerCase().includes(q)),
    [choices, q],
  )
  const pick = (c: ShareRecipient) => {
    onAdd(c)
    setQuery('')
    nav.setOpen(false)
  }
  const nav = useComboboxNav(shown, pick)
  const groups = useMemo(() => {
    const out: { group: string; items: { c: ShareRecipient; i: number }[] }[] = []
    shown.forEach((c, i) => {
      const g = c.group ?? ''
      const at = out.find((x) => x.group === g)
      if (at) at.items.push({ c, i })
      else out.push({ group: g, items: [{ c, i }] })
    })
    return out
  }, [shown])

  if (choices.length === 0) {
    return <p className="text-[12px] text-muted-foreground" data-testid={`${testId}-empty`}>{empty}</p>
  }
  const listId = `${uid}-list`
  const optId = (i: number) => `${uid}-opt-${i}`
  const open = nav.open && !disabled
  return (
    <div className="space-y-1" data-testid={testId}>
      <label htmlFor={`${uid}-q`} className="block text-sm font-medium text-foreground">{label}</label>
      <div className="relative max-w-sm">
        <input
          id={`${uid}-q`}
          data-share-with=""
          role="combobox"
          aria-expanded={open}
          aria-controls={listId}
          aria-autocomplete="list"
          aria-activedescendant={open && shown.length ? optId(nav.active) : undefined}
          autoComplete="off"
          placeholder={placeholder}
          value={query}
          disabled={disabled}
          onChange={(e) => {
            setQuery(e.target.value)
            nav.setOpen(true)
            nav.setActive(0)
          }}
          onFocus={() => nav.setOpen(true)}
          onClick={() => nav.setOpen(true)}
          onBlur={() => nav.setOpen(false)}
          onKeyDown={nav.onKeyDown}
          className="block w-full cursor-pointer rounded-md border border-input bg-background py-1 pr-8 pl-2 text-sm text-foreground focus:cursor-text"
        />
        <ChevronDown aria-hidden="true" className="pointer-events-none absolute top-1/2 right-2 size-4 -translate-y-1/2 text-muted-foreground" />
        {open && (
          <div
            id={listId}
            role="listbox"
            aria-label={label}
            className="absolute z-20 mt-1 max-h-72 w-full overflow-y-auto rounded-md border border-border bg-popover py-1 text-popover-foreground shadow-md"
          >
            {groups.map(({ group, items }) => (
              <div key={group} role="group" aria-label={group || undefined}>
                {group && (
                  <p className="px-2 pt-1.5 pb-0.5 text-[11px] font-semibold tracking-wide text-muted-foreground uppercase">{group}</p>
                )}
                {items.map(({ c, i }) => (
                  <button
                    key={`${c.kind}:${c.id}`}
                    id={optId(i)}
                    type="button"
                    role="option"
                    tabIndex={-1}
                    aria-selected={i === nav.active}
                    aria-label={`Add ${KIND_WORD[c.kind].toLowerCase()} ${c.name}`}
                    disabled={disabled}
                    ref={i === nav.active ? (el) => el?.scrollIntoView?.({ block: 'nearest' }) : undefined}
                    // Keep the focus in the input, or its blur closes the list before the click lands.
                    onMouseDown={(e) => e.preventDefault()}
                    onClick={() => pick(c)}
                    onMouseEnter={() => nav.setActive(i)}
                    className={`flex w-full items-center gap-2 px-2 py-1.5 text-left text-sm ${i === nav.active ? 'bg-accent text-accent-foreground' : ''}`}
                  >
                    <RecipientIcon kind={c.kind} />
                    <span className="shrink-0 text-foreground">{c.name}</span>
                    {c.detail && <span className="min-w-0 truncate text-[12px] text-muted-foreground">{c.detail}</span>}
                  </button>
                ))}
              </div>
            ))}
            {shown.length === 0 && <p className="px-2 py-1.5 text-[12px] text-muted-foreground">Nothing matches.</p>}
          </div>
        )}
      </div>
    </div>
  )
}
