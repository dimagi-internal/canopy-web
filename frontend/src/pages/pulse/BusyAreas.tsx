import type { JSX } from 'react'
import { Link } from 'react-router-dom'

import type { PulseAreaOut, PulseAreasOut, PulseWeekOut } from '@/api/pulse'
import { Td, Th } from '@/components/DataTable'
import { Sparkline } from './PulseLens'
import { headlineIndex, weekLabel } from './pulseMath'

// BUSY AREAS: agents, MCP tool families, projects and product areas whose week was far above (or below) the weeks before it.
// The server flags them (`apps/pulse/areas.py`) and sends the rule's numbers, so this card only says them.

const KIND: Record<PulseAreaOut['kind'], string> = { agent: 'Agent', tool: 'Tools', project: 'Project', area: 'Area' }
const FLAG: Record<PulseAreaOut['flags'][number]['kind'], { word: string; tone: string }> = {
  spike: { word: 'Spike', tone: 'text-warning' },
  growth: { word: 'Growing', tone: 'text-warning' },
  drop: { word: 'Drop', tone: 'text-muted-foreground' },
  failing: { word: 'Failing more, errors per 100 uses', tone: 'text-destructive' },
}

/** One line on what the card flags, from the numbers the server judged by. */
export function areasRule(a: PulseAreasOut): string {
  return `A spike is a week at least ${a.spike_ratio}× the mean of the ${a.baseline_weeks} before it and ` +
    `${a.min_change}+ more${a.min_people > 1 ? `, from ${a.min_people}+ people` : ''}; growing is ${a.growth_weeks} rises in a row adding up to ` +
    `${a.min_change}+; a drop is a whole week at most half its baseline and ${a.min_change}+ fewer.`
}

function learnerText(learners: PulseAreaOut['learners']): { text: string; tone: string } {
  if (learners === null || learners === undefined) return { text: '—', tone: 'text-muted-foreground' }
  if (learners.length === 0) return { text: 'No learner aimed', tone: 'text-warning' }
  return { text: learners.join(', '), tone: 'text-foreground-secondary' }
}

export function BusyAreas({ areas, weeks }: { areas: PulseAreasOut; weeks: readonly PulseWeekOut[] }): JSX.Element {
  return (
    <section aria-label="Busy areas" className="space-y-3 rounded-lg border border-border bg-card p-4"
             data-testid="pulse-areas">
      <header>
        <h2 className="text-[14px] font-semibold text-foreground">Busy areas</h2>
        <p className="text-[12px] text-muted-foreground">{areasRule(areas)}</p>
      </header>
      {areas.areas.length === 0
        ? <p className="text-[12px] text-muted-foreground">Nothing spiked, grew or dropped in these weeks.</p>
        : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[640px] text-[12px] [&_td]:pr-3 [&_th]:pr-3">
              <thead className="text-left text-muted-foreground">
                <tr><Th>Area</Th><Th density="none">Flagged</Th><Th density="none" align="right">Runs or calls</Th>
                  <Th density="none" align="right">People</Th><Th density="none" align="right">Failed</Th>
                  <Th density="none" hideBelow="sm">Weeks</Th><Th density="none">Learner</Th></tr>
              </thead>
              <tbody className="divide-y divide-border">
                {areas.areas.map((a) => <AreaRow key={`${a.kind}:${a.key}`} a={a} weeks={weeks} />)}
              </tbody>
            </table>
          </div>
        )}
    </section>
  )
}

function AreaRow({ a, weeks }: { a: PulseAreaOut; weeks: readonly PulseWeekOut[] }): JSX.Element {
  const last = a.flags[a.flags.length - 1]
  const at = Math.max(0, weeks.findIndex((w) => w.start === last?.week))
  const learner = learnerText(a.learners)
  const flag = last ? FLAG[last.kind] : null
  return (
    <tr data-testid={`pulse-area-${a.kind}-${a.key}`}>
      <Td density="cozy" tone="foreground">
        <span className="mr-1.5 text-[11px] text-muted-foreground">{KIND[a.kind]}</span>
        {a.href ? <Link to={a.href} className="hover:underline">{a.label}</Link> : a.label}
      </Td>
      <Td density="none">
        {flag && last && (
          <span className={flag.tone} title={`Against a baseline of ${last.baseline}`}>
            {flag.word}, {weekLabel({ start: last.week, end: last.week, partial: false })}
            <span className="ml-1 tabular-nums text-muted-foreground">{last.value} vs {last.baseline}</span>
          </span>
        )}
      </Td>
      <Td density="none" numeric align="right">{a.work[at] ?? '—'}</Td>
      <Td density="none" numeric align="right">{a.people[at] ?? '—'}</Td>
      <Td density="none" numeric align="right">{a.failed[at] ?? '—'}</Td>
      <Td density="none" hideBelow="sm"><Sparkline values={a.work.slice(0, headlineIndex(weeks) + 1)} label={a.label} /></Td>
      <Td density="none" className={learner.tone}>{learner.text}</Td>
    </tr>
  )
}
