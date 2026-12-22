import { useState, type JSX } from 'react'

import { getBrainLevels, type BrainLevel, type BrainLevelRow } from '@/api/brain'
import { Td, Th, Tr } from '@/components/DataTable'
import { useLoad } from '@/hooks/useLoad'

// BRAIN BY LEVEL (/w/:workspace/brain?tab=levels): for each level Brain learns at (system, workspace, project, agent,
// app/repo, person, team), whether anything is learning there and how well, for the workspace's owners and admins.
// It renders; it never decides: every figure, every hidden small count and every "not learning" sentence is the
// server's (`apps/brain/levels.py`). A row with nothing learning shows its reason in words, never a row of zeros.

const WINDOWS = [28, 91, 365] as const

/** A count of people the server hid (fewer than `small`): shown as "<small", never as a number. */
const people = (n: number | null | undefined, small: number) => (n == null ? `<${small}` : String(n))

export function BrainLevels({ ws }: { ws: string }): JSX.Element {
  const [days, setDays] = useState<number>(WINDOWS[0])
  const { data, error } = useLoad(() => getBrainLevels(ws, days), [ws, days], { keepData: true })
  const failed = error && <p className="text-[13px] text-destructive">{error.message}</p>
  if (!data) return failed || <p className="text-[13px] text-muted-foreground">Loading…</p>
  return (
    <div className="space-y-4" data-testid="brain-levels">
      {failed}
      <header className="flex flex-wrap items-baseline justify-between gap-2">
        <p className="text-[12px] text-muted-foreground">
          Is Brain learning at each level, across {data.workspaces.length} workspace
          {data.workspaces.length === 1 ? '' : 's'} you manage? Sessions and decisions are counted over the last{' '}
          {data.days} days; open findings are counted now. A count of people under {data.small} is hidden.
        </p>
        <label className="flex items-center gap-2 text-[12px] text-muted-foreground">
          Window
          <select aria-label="Window" className="text-[13px]"
                  value={days} onChange={(e) => setDays(Number(e.target.value))}>
            {WINDOWS.map((d) => <option key={d} value={d}>{d} days</option>)}
          </select>
        </label>
      </header>
      {data.levels.map((lv) => <Level key={lv.level} lv={lv} small={data.small} staleDays={data.stale_days} />)}
    </div>
  )
}

function Level({ lv, small, staleDays }: { lv: BrainLevel; small: number; staleDays: number }): JSX.Element {
  return (
    <section className="space-y-2 rounded-xl border border-border bg-card p-4" aria-label={lv.title}>
      <header className="flex flex-wrap items-baseline gap-2">
        <h2 className="text-sm font-semibold text-foreground">{lv.title}</h2>
        <span className={lv.learning ? 'text-xs text-muted-foreground' : 'text-xs font-medium text-destructive'}>
          {lv.learning ? 'learning' : 'not learning'}
        </span>
        <span className="text-xs text-muted-foreground">{lv.question}</span>
      </header>
      <div className="overflow-x-auto">
        <table className="w-full min-w-[820px] table-fixed text-[13px] [&_td]:pr-3 [&_th]:pr-3">
          <thead>
            <Tr head="label">
              <Th className="w-[20%]">{lv.level === 'app' ? 'Repo' : 'Row'}</Th>
              <Th className="w-[18%]">Learners</Th>
              <Th className="w-[20%]">Coverage</Th>
              <Th className="w-[14%]">Output</Th>
              <Th className="w-[15%]">Loop</Th>
              <Th>Quality</Th>
            </Tr>
          </thead>
          <tbody>
            {lv.rows.map((r) => <Row key={r.key} r={r} small={small} staleDays={staleDays} />)}
          </tbody>
        </table>
      </div>
    </section>
  )
}

function Row({ r, small, staleDays }: { r: BrainLevelRow; small: number; staleDays: number }): JSX.Element {
  const c = r.coverage
  const learners = r.learners.map((l) => `${l.name}${l.enabled ? '' : ' (off)'}`
    + `${l.targets ? `, ${l.targets} target${l.targets === 1 ? '' : 's'}` : ''}`
    + `${l.target_operators.length ? `, run by ${l.target_operators.join(', ')}` : ''}`).join('; ')
  // Nothing is learning and there is nothing old to show: the reason, in words, takes the figures' place.
  const spanned = !r.learning && !r.output && !r.loop
  const agreed = c ? `${people(c.consented, small)} agreed to ${c.consent_class}` : ''
  return (
    <Tr top data-testid={`level-row-${r.key}`}>
      <Td tone="foreground">
        <span className="font-medium">{r.label}</span>
        {!spanned && (r.gap || r.note) && (
          <span className={`block text-xs ${r.gap ? 'text-destructive' : 'text-muted-foreground'}`}>
            {[r.gap, r.note].filter(Boolean).join(' · ')}
          </span>
        )}
      </Td>
      <Td tone="muted">{learners || '—'}</Td>
      {spanned ? (
        <Td colSpan={4}>
          <span className="font-medium text-destructive">{r.gap}</span>
          {agreed && <span className="text-muted-foreground"> · {agreed}</span>}
          {r.note && <span className="block text-xs text-muted-foreground">{r.note}</span>}
        </Td>
      ) : (
        <>
          <Td numeric>
            {c && c.sessions_read != null ? (
              <>
                {c.sessions_read} sessions read · {people(c.people, small)} people
                {c.effective_people != null && ` (effective ${c.effective_people})`}
                <span className="block text-xs text-muted-foreground">{agreed}</span>
              </>
            ) : <span className="text-muted-foreground">{agreed || '—'}</span>}
          </Td>
          <Td numeric>
            {r.output ? (
              <>
                {r.output.raised} raised
                <span className="block text-xs text-muted-foreground">
                  {Object.entries(r.output.by_kind).map(([k, n]) => `${k.replace(/_/g, ' ')} ${n}`).join(', ') || 'none yet'}
                </span>
              </>
            ) : '—'}
          </Td>
          <Td numeric>
            {r.loop ? (
              <>
                {r.loop.open} open
                {r.loop.open_stale > 0 && <span className="text-destructive"> ({r.loop.open_stale} over {staleDays}d)</span>}
                {' '}· {r.loop.decided} decided · {r.loop.done} done
                <span className="block text-xs text-muted-foreground">
                  {r.loop.median_days_to_decide != null ? `${r.loop.median_days_to_decide}d to decide` : 'none decided in window'}
                  {r.loop.median_days_to_fix != null && ` · ${r.loop.median_days_to_fix}d to fix`}
                  {!r.loop.ever_decided && r.loop.total > 0 && ' · never decided'}
                </span>
              </>
            ) : '—'}
          </Td>
          <Td numeric>
            {r.quality ? (
              <>
                {r.quality.predictions_checked ? `${r.quality.predictions_held}/${r.quality.predictions_checked} predictions held`
                  : 'no predictions checked'}
                <span className="block text-xs text-muted-foreground">
                  {r.quality.audit_precision != null
                    ? `audit precision ${Math.round(r.quality.audit_precision * 100)}% (${r.quality.audits_labelled} labelled)`
                    : 'no audits labelled yet'}
                </span>
              </>
            ) : '—'}
          </Td>
        </>
      )}
    </Tr>
  )
}
