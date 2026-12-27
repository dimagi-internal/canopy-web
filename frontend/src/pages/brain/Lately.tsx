import { useState, type JSX } from 'react'

import { getBrainLately, type BrainLately } from '@/api/brain'
import { useLoad } from '@/hooks/useLoad'
import { messageOf, Section } from './parts'

// HOW LEARNING WENT over the last hours, on the Setup and audit tab: what it read, what it fixed, which fixes did not hold,
// and what that took (`apps/brain/lately.py`, where every count is made).

const WINDOWS = [[24, 'the last 24 hours'], [72, 'the last 3 days'], [168, 'the last week']] as const
const many = (n: number, one: string, more = `${one}s`) => `${n.toLocaleString()} ${n === 1 ? one : more}`
const time = (minutes: number) => (minutes < 90 ? many(minutes, 'minute') : `${Math.round(minutes / 60)} hours`)

function readingLine(r: BrainLately['reading']): string {
  if (!r.runs) return 'No learning run started.'
  const parts = [`${many(r.runs, 'run')} read ${many(r.read, 'session')} and raised ${many(r.findings, 'finding')}, in ${time(r.minutes)} (${time(r.minutes_after_reading)} of it after reading).`]
  if (r.running) parts.push(`${r.running} still running.`)
  parts.push(r.unwell ? `${many(r.unwell, 'run')} failed, missed sessions or reported a problem.` : 'None had trouble.')
  return parts.join(' ')
}

function tokensLine(r: BrainLately['reading']): string {
  if (!r.runs) return ''
  if (!r.tokens && r.runs_without_tokens) return 'No machine has reported what these runs used yet.'
  const unknown = r.runs_without_tokens ? `, not counting ${many(r.runs_without_tokens, 'run')} no machine has reported` : ''
  return `They used ${r.tokens.toLocaleString()} tokens${unknown}.`
}

function fixingLine(f: BrainLately['fixing']): string {
  if (!f.done) return `Nothing was marked fixed. ${many(f.unfinished, 'finding')} taken up and not finished.`
  return `${many(f.done, 'finding')} marked fixed: ${f.done_with_test} with a test, ${f.done_without_link} with no link to a fix, `
    + `${f.done_high_stakes} high stakes. ${f.done_raised_since} of them were also found in this time. `
    + `${many(f.unfinished, 'finding')} taken up and not finished.`
}

export function Lately({ ws, version }: { ws: string; version: number }): JSX.Element {
  const [hours, setHours] = useState<number>(24)
  const { data, error } = useLoad(() => getBrainLately(ws, hours), [ws, hours, version])
  return (
    <Section
      title="How it went lately"
      note={<label className="flex items-center gap-1.5">In
        <select aria-label="Over how long" value={hours} onChange={(e) => setHours(Number(e.target.value))}>
          {WINDOWS.map(([n, label]) => <option key={n} value={n}>{label}</option>)}
        </select>
      </label>}
    >
      {error && <p className="text-xs text-destructive">{messageOf(error, 'Could not load')}</p>}
      {data && (
        <div className="space-y-1 text-[13px] text-foreground">
          <p>{readingLine(data.reading)} {tokensLine(data.reading)}</p>
          <p>{fixingLine(data.fixing)}</p>
          {data.fixing.reopened > 0 && (
            <>
              <p>{many(data.fixing.reopened, 'earlier fix', 'earlier fixes')} did not hold:</p>
              <ul className="list-disc space-y-1 pl-5">
                {data.fixing.reopened_named.map((f) => (
                  <li key={f.id}>{f.title}{f.status === 'done' && ' (fixed again)'}
                    {f.why && <span className="block text-muted-foreground">{f.why}</span>}
                  </li>
                ))}
              </ul>
            </>
          )}
        </div>
      )}
    </Section>
  )
}
