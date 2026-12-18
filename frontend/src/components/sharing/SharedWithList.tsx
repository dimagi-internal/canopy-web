import type { JSX, ReactNode } from 'react'
import { Button } from 'canopy-ui/ui'

import type { ShareRecipient } from './ShareWithPicker'

/** One row of who a thing is shared with. */
export interface SharedWithRow {
  readonly key: string
  readonly kind: ShareRecipient['kind']
  readonly name: string
  /** A short note beside the name: "its owner", "joins when you save", "left the team". */
  readonly note?: string
  /** The note is a warning (something changes or waits). */
  readonly warn?: boolean
  /** Cannot be removed here (the thing's owner). */
  readonly fixed?: boolean
  /** A control at the end of the row, such as what it may do. */
  readonly control?: ReactNode
  /** Rows under this one (a team's agents). */
  readonly members?: readonly SharedWithRow[]
}

const KIND_WORD: Record<ShareRecipient['kind'], string> = { team: 'Team', agent: 'Agent', person: 'Person', workspace: 'Workspace' }

/** THE "Shared with" list: who has it, what each may do, and a Remove on each row that can be removed, for
 *  connections, projects and apps alike. What Remove means (at once, or on save) is the caller's to say. */
export function SharedWithList({
  rows,
  onRemove,
  empty = 'Not shared with anyone yet.',
  disabled,
  testId = 'shared-with',
}: {
  rows: readonly SharedWithRow[]
  onRemove: (row: SharedWithRow) => void
  empty?: string
  disabled?: boolean
  testId?: string
}): JSX.Element {
  if (rows.length === 0) return <p className="text-[13px] text-muted-foreground" data-testid={`${testId}-empty`}>{empty}</p>
  return (
    <ul className="divide-y divide-border rounded border border-border" data-testid={testId}>
      {rows.map((r) => (
        <li key={r.key} className="space-y-1 px-3 py-2" data-testid={`${testId}-${r.kind}-${r.key}`}>
          <Row row={r} onRemove={onRemove} disabled={disabled} />
          {(r.members ?? []).length > 0 && (
            <ul className="space-y-0.5 pl-5">
              {(r.members ?? []).map((m) => (
                <li key={m.key} className="text-[13px] text-foreground">
                  {m.name}
                  {m.note && <span className={`ml-2 text-[12px] ${m.warn ? 'text-warning' : 'text-muted-foreground'}`}>{m.note}</span>}
                </li>
              ))}
            </ul>
          )}
        </li>
      ))}
    </ul>
  )
}

function Row({ row, onRemove, disabled }: { row: SharedWithRow; onRemove: (row: SharedWithRow) => void; disabled?: boolean }) {
  return (
    <div className="flex flex-wrap items-center gap-2 text-sm">
      <span className="rounded bg-muted px-1.5 py-0.5 text-[11px] text-muted-foreground">{KIND_WORD[row.kind]}</span>
      <span className="font-medium text-foreground">{row.name}</span>
      {row.note && <span className={`text-[12px] ${row.warn ? 'text-warning' : 'text-muted-foreground'}`}>{row.note}</span>}
      <span className="ml-auto flex items-center gap-2">
        {row.control}
        {!row.fixed && (
          <Button size="sm" variant="outline" disabled={disabled} aria-label={`Remove ${row.name}`} onClick={() => onRemove(row)}>
            Remove
          </Button>
        )}
      </span>
    </div>
  )
}
