import type { JSX } from 'react'
import { useSearchParams } from 'react-router-dom'
import { Button, Segmented } from 'canopy-ui/ui'

import type { MachineRange } from '@/api/machines'
import { momentLabel } from '@/components/timeChart/timeScale'
import type { TimeSelection } from '@/components/timeChart/timeRangeSelection'
import { RANGES, rangeOf } from './machineWords'

/** The range both machine pages read, kept in the address so a view can be sent to someone. */
export function useMachineRange(): { range: MachineRange; key: string; zoom: (s: TimeSelection) => void; search: string } {
  const [params, setParams] = useSearchParams()
  const range = rangeOf(params)
  return {
    range, key: `${range.hours}:${range.until ?? ''}`, search: params.size ? `?${params}` : '',
    zoom: ({ startMs, endMs }) => {
      // Never closer than ten minutes: a sample is a minute.
      const hours = Math.max(1 / 6, (endMs - startMs) / 3_600_000)
      setParams((p) => {
        p.set('hours', String(Math.round(hours * 1000) / 1000))
        p.set('until', new Date(endMs).toISOString())
        return p
      })
    },
  }
}

export function MachineRangeBar(): JSX.Element {
  const [params, setParams] = useSearchParams()
  const { hours, until } = rangeOf(params)
  const pick = (h: string) => setParams((p) => { p.set('hours', h); p.delete('until'); return p })
  return (
    <div className="mb-4 flex flex-wrap items-center gap-3 text-[12px] text-muted-foreground">
      <Segmented label="Range" value={until ? '' : String(hours)} options={RANGES as unknown as { value: string; label: string }[]} onChange={pick} />
      {until ? (
        <>
          <span className="tabular-nums">{momentLabel(Date.parse(until) - hours * 3_600_000)} to {momentLabel(Date.parse(until))}</span>
          <Button size="sm" variant="outline" onClick={() => pick('24')}>Back to now</Button>
        </>
      ) : <span>Drag across a chart to look closer.</span>}
    </div>
  )
}
