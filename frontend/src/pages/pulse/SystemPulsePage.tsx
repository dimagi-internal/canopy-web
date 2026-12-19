import { useState, type JSX } from 'react'
import { Segmented } from 'canopy-ui/ui'

import { getSystemPulse, type SystemPulseOut } from '@/api/pulse'
import { ApiError } from '@/api/problem'
import { useLoad } from '@/hooks/useLoad'
import { PulseLens } from './PulseLens'

// EVERY ORGANISATION'S PULSE (`/pulse`, superusers): each organisation's adoption and platform lenses,
// totals only. A superuser holds no workspace access, so nothing here names a person or what is inside
// a workspace (`apps/pulse/service.py::system`).

const RANGES = [
  { value: '4', label: '4 weeks' },
  { value: '8', label: '8 weeks' },
  { value: '13', label: 'Quarter' },
] as const

export function SystemPulsePage(): JSX.Element {
  const [weeks, setWeeks] = useState<string>('8')
  const { data, error } = useLoad(() => getSystemPulse(Number(weeks)), [weeks])
  const forbidden = error instanceof ApiError && error.status === 403
  return (
    <div className="space-y-6">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-lg font-semibold text-foreground">Every organisation’s pulse</h1>
          <p className="text-[12px] text-muted-foreground">Adoption and the platform for each organisation on Canopy, totals only.</p>
        </div>
        <Segmented label="Weeks shown" value={weeks} onChange={setWeeks} options={RANGES} />
      </header>
      {forbidden ? <p className="text-[13px] text-muted-foreground" data-testid="pulse-forbidden">Only a Canopy superuser can see every organisation.</p>
        : error ? <p className="text-[13px] text-destructive">{error.message}</p>
          : !data ? <p className="text-[13px] text-muted-foreground">Loading…</p>
            : <Organisations s={data} />}
    </div>
  )
}

function Organisations({ s }: { s: SystemPulseOut }): JSX.Element {
  if (s.organisations.length === 0) return <p className="text-[13px] text-muted-foreground">No organisations yet.</p>
  return (
    <>
      {s.organisations.map((o) => (
        <article key={o.workspace} className="space-y-4 rounded-lg border border-border p-4" data-testid={`pulse-org-${o.workspace}`}>
          <h2 className="text-[15px] font-semibold text-foreground">
            {o.name} <span className="text-[12px] font-normal text-muted-foreground">· {o.workspaces} workspace{o.workspaces === 1 ? '' : 's'}</span>
          </h2>
          {o.lenses.map((lens) => <PulseLens key={lens.key} lens={lens} weeks={s.weeks} />)}
        </article>
      ))}
    </>
  )
}
