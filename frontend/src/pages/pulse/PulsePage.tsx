import { useState, type JSX, type ReactNode } from 'react'
import { useParams } from 'react-router-dom'
import { Segmented } from 'canopy-ui/ui'

import { getWorkspacePulse, type WorkspacePulseOut } from '@/api/pulse'
import { Td, Th } from '@/components/DataTable'
import { useLoad } from '@/hooks/useLoad'
import { PulseLens } from './PulseLens'
import { weekLabel } from './pulseMath'

// PULSE: this workspace week by week — what Canopy is doing for it, and whether that is getting better.
// The server decides which lenses come back (`apps/pulse/service.py`): every member gets adoption and
// their own numbers, whoever runs the workspace the platform lens and its tables too. This page draws
// whatever lenses it is sent, in order, and never names a measure itself (`apps/pulse/measures.py`).

const RANGES = [
  { value: '4', label: '4 weeks' },
  { value: '8', label: '8 weeks' },
  { value: '13', label: 'Quarter' },
  { value: '26', label: 'Half year' },
] as const

export function PulsePage(): JSX.Element {
  const { workspace: slug = '' } = useParams()
  const [weeks, setWeeks] = useState<string>('8')
  const { data, error } = useLoad(() => getWorkspacePulse(slug, Number(weeks)), [slug, weeks])

  return (
    <div className="space-y-6">
      <header className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-lg font-semibold text-foreground">
            Pulse{data ? <span className="text-muted-foreground"> · {data.name}</span> : null}
          </h1>
          <p className="text-[12px] text-muted-foreground">
            What Canopy is doing here, week by week. Weeks run Monday to Sunday (UTC); the current one is still growing.
          </p>
        </div>
        <Segmented label="Weeks shown" value={weeks} onChange={setWeeks} options={RANGES} />
      </header>
      {error ? <p className="text-[13px] text-destructive">{error.message}</p>
        : !data ? <p className="text-[13px] text-muted-foreground">Loading…</p>
          : <Pulse p={data} />}
    </div>
  )
}

function Pulse({ p }: { p: WorkspacePulseOut }): JSX.Element {
  return (
    <>
      <p className="text-[12px] text-muted-foreground" data-testid="pulse-scope">
        Counting {p.scope.workspaces === 1 ? 'this workspace' : `${p.scope.workspaces} workspaces in this tree`}
        {p.scope.admin_workspaces > 0 ? ` (you run ${p.scope.admin_workspaces})` : ''}.
      </p>
      {p.lenses.map((lens) => <PulseLens key={lens.key} lens={lens} weeks={p.weeks} />)}
      {p.tables && <Tables t={p.tables} />}
    </>
  )
}

function Tables({ t }: { t: NonNullable<WorkspacePulseOut['tables']> }): JSX.Element {
  const week = weekLabel({ start: t.week, end: t.week, partial: false })
  return (
    <section aria-label="Agents and people" className="space-y-4">
      <header>
        <h2 className="text-[14px] font-semibold text-foreground">Who did the work, {week}</h2>
        <p className="text-[12px] text-muted-foreground">The newest week that is over, heaviest first.</p>
      </header>
      <div className="overflow-x-auto">
        <table className="w-full min-w-[640px] text-[12px] [&_td]:pr-3 [&_th]:pr-3" data-testid="pulse-agents">
          <thead className="text-left text-muted-foreground">
            <tr><Th>Agent</Th><NumHead>Runs</NumHead><NumHead>Failed or lost</NumHead>
              <NumHead>Tasks done</NumHead><NumHead>People</NumHead><NumHead>Active days</NumHead></tr>
          </thead>
          <tbody className="divide-y divide-border">
            {t.agents.map((a) => (
              <tr key={a.agent}>
                <Td density="cozy" tone="foreground" mono>{a.agent}</Td>
                <Num>{a.turns}</Num><Num>{a.failed}</Num><Num>{a.tasks_done}</Num><Num>{a.people}</Num>
                <Num>{a.active_days}</Num>
              </tr>
            ))}
          </tbody>
        </table>
        {t.agents.length === 0 && <p className="py-3 text-[12px] text-muted-foreground">No agent ran that week.</p>}
      </div>
      <div className="overflow-x-auto">
        <table className="w-full min-w-[640px] text-[12px] [&_td]:pr-3 [&_th]:pr-3" data-testid="pulse-people">
          <thead className="text-left text-muted-foreground">
            <tr><Th>Person</Th><NumHead>Active days</NumHead><NumHead>Messages</NumHead><NumHead>Runs</NumHead>
              <NumHead>Tasks done</NumHead><Th density="none">Works with most</Th></tr>
          </thead>
          <tbody className="divide-y divide-border">
            {t.people.map((u) => (
              <tr key={u.user_id}>
                <Td density="cozy" tone="foreground">{u.email}</Td>
                <Num>{u.active_days}</Num><Num>{u.messages}</Num><Num>{u.turns}</Num><Num>{u.tasks_done}</Num>
                <Td density="none" tone="secondary" mono>{u.top.join(', ') || '—'}</Td>
              </tr>
            ))}
          </tbody>
        </table>
        {t.people.length === 0 && <p className="py-3 text-[12px] text-muted-foreground">Nobody did anything that week.</p>}
      </div>
    </section>
  )
}

function Num({ children }: { children: ReactNode }): JSX.Element {
  return <Td density="none" numeric align="right">{children}</Td>
}

function NumHead({ children }: { children: ReactNode }): JSX.Element {
  return <Th density="none" align="right">{children}</Th>
}
