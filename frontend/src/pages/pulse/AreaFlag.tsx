import type { JSX } from 'react'
import { toneText, type StatusTone } from 'canopy-ui/lib'

import type { PulseAreaOut } from '@/api/pulse'
import { weekLabel } from './pulseMath'

type Flag = PulseAreaOut['flags'][number]

const FLAG: Record<Flag['kind'], { word: string; tone: StatusTone; unit?: string }> = {
  spike: { word: 'Spike', tone: 'warning' },
  growth: { word: 'Growing', tone: 'warning' },
  drop: { word: 'Drop', tone: 'neutral' },
  failing: { word: 'Failing more', tone: 'destructive', unit: 'errors per 100 uses' },
}

/** What the busy-areas rule flagged, the week it happened, and the two numbers it was judged by. */
export function AreaFlag({ flag }: { flag: Flag }): JSX.Element {
  const { word, tone, unit } = FLAG[flag.kind]
  return (
    <span className={toneText(tone)}>
      <span className="whitespace-nowrap">{word}, {weekLabel({ start: flag.week, end: flag.week, partial: false })}</span>{' '}
      <span className="whitespace-nowrap tabular-nums text-muted-foreground">
        {flag.value.toLocaleString()} vs {flag.baseline.toLocaleString()}{unit && ` ${unit}`}</span>
    </span>
  )
}
