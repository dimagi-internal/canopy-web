import { useState, type JSX } from 'react'
import { Button } from 'canopy-ui/ui'

import { getBrainAutonomy, setBrainLevel, type BrainAutonomy, type BrainLevelName } from '@/api/brain'
import { Td, Th, Tr } from '@/components/DataTable'
import { useLoad } from '@/hooks/useLoad'
import { messageOf, Section, Table } from './parts'

// WHAT LEARNING MAY FIX BY ITSELF, on the Setup and audit tab: how many of its recent fixes stopped their problem, the level
// that earns or its owners chose until a date, and what each level works (`apps/brain/autonomy.py` and `pace.py`, where the
// rule and every number of it live).

type Level = BrainAutonomy['levels'][number]
const percent = (n: number) => `${Math.round(n * 100)}%`

/** Which findings an agent works at a level with nobody asked: all of them, never a number a day. */
function works(l: Level): string {
  if (l.name === 'Stopped') return 'Nothing'
  const when = l.days ? `From the last ${l.days} days` : 'Any that has not faded'
  const once = l.sure_once == null ? 'never one seen in a single session'
    : l.sure_once === l.sure ? 'even if seen in a single session'
      : `or ${percent(l.sure_once)} if seen in a single session`
  return `${when}, at least ${percent(l.sure)} sure, ${once}`
}

function earnedBy(l: Level): string {
  if (l.name === 'Stopped') return `More fail than hold, over ${l.judged} or more fixes`
  if (!l.earned) return 'Only when chosen. Also reads sessions without a daily limit'
  return l.judged ? `${percent(l.held)} or more hold, over ${l.judged} or more fixes` : 'Where it starts'
}

const REASONS: Record<string, string> = {
  weak_fix: 'the fix was too weak', less_often: 'it still happens, but less often', wrong_cause: 'the cause was wrong', no_fix: 'nothing was live to stop it',
  not_a_problem: 'it was never a problem', bad_claim: 'the check tested something else', other_problem: 'the check saw a different problem',
  before_fix: 'the check saw something from before the fix', seen_working: 'seen working', code_only: 'read in the code only',
  not_met: 'the situation did not come up', not_said: 'the check gave no reason',
}

/** Why the judged fixes held or did not, most common first: "10 the fix was too weak, 1 the cause was wrong". */
function reasonsFor(data: BrainAutonomy, held: boolean): string {
  return data.reasons.filter((r) => r.held === held).map((r) => `${r.fixes} ${r.because === 'unchecked'
    ? held ? 'not seen again, never checked' : 'seen again or reopened' : REASONS[r.because] ?? r.because}`).join(', ')
}

const day = (at: string) => new Date(at).toLocaleDateString(undefined, { day: 'numeric', month: 'short', year: 'numeric' })

export function Autonomy({ ws }: { ws: string }): JSX.Element {
  const [saved, setSaved] = useState<{ ws: string; data: BrainAutonomy } | null>(null)
  const loaded = useLoad(() => getBrainAutonomy(ws), [ws])
  const data = saved?.ws === ws ? saved.data : loaded.data
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [days, setDays] = useState(7)
  const choose = async (level: BrainLevelName) => {
    setBusy(true)
    setError('')
    try {
      setSaved({ ws, data: await setBrainLevel(ws, level, days) })
    } catch (e) {
      setError(messageOf(e, 'Could not change it'))
    } finally {
      setBusy(false)
    }
  }
  return (
    <Section
      title="What learning may fix by itself"
      note={<>A fix held if its problem has not come back two weeks later. The more that hold, the more an agent may fix without
        being asked, and the fewer, the less. The share is read cautiously while there are few. A level says which findings are
        worked, not how many. Its owners can choose one for a while. Anything that needs a choice waits for a person, and so does
        anything high stakes unless the fix only makes something stricter, like hiding a secret. Learning stops fixing when more fixes fail than hold.</>}
    >
      {(error || loaded.error) && <p className="text-xs text-destructive">{error || messageOf(loaded.error, 'Could not load')}</p>}
      {data && (
        <>
          <p className="text-[13px] text-foreground">
            {data.judged ? `${data.held} of the last ${data.judged} fixes held. ` : 'No fix is old enough to judge yet. '}
            {data.early_judged > data.judged &&
              `Counting every fix at least ${data.early_days} days old, ${data.early_held} of ${data.early_judged} have held so far. `}
            {(data.may_fix ?? []).length} open {(data.may_fix ?? []).length === 1 ? 'finding qualifies' : 'findings qualify'} now, and {data.started_today} {data.started_today === 1 ? 'was' : 'were'} started today.
          </p>
          {([[false, 'Did not hold'], [true, 'Held']] as const).map(([held, label]) => reasonsFor(data, held) && (
            <p key={label} className="text-[13px] text-foreground">{label}: {reasonsFor(data, held)}.</p>
          ))}
          {data.chosen && data.chosen_until && (
            <p className="text-[13px] text-foreground">
              {data.chosen} was chosen{data.chosen_by ? ` by ${data.chosen_by}` : ''} until {day(data.chosen_until)}. After that it is
              back to {data.earned}, which its fixes earn.
              {data.level !== data.chosen && ' It is stopped all the same, because more fixes fail than hold.'}
            </p>
          )}
          {data.can_choose && (
            <div className="flex flex-wrap items-center gap-2 text-[13px]">
              <label className="flex items-center gap-1.5">Level
                <select aria-label="Level" value={data.chosen} disabled={busy}
                  onChange={(e) => void choose(e.target.value as BrainLevelName)}>
                  <option value="">What its fixes earn ({data.earned})</option>
                  {data.levels.filter((l) => l.name !== 'Stopped').map((l) => <option key={l.name}>{l.name}</option>)}
                </select>
              </label>
              <label className="flex items-center gap-1.5">for
                <select aria-label="For how long" value={days} disabled={busy} onChange={(e) => setDays(Number(e.target.value))}>
                  {[1, 7, 14, 31].map((n) => <option key={n} value={n}>{n === 1 ? '1 day' : `${n} days`}</option>)}
                </select>
              </label>
              {data.chosen && <Button size="sm" variant="ghost" disabled={busy}
                onClick={() => void choose(data.chosen as BrainLevelName)}>Start it again from today</Button>}
            </div>
          )}
          <Table>
            <thead><Tr head="label"><Th>Level</Th><Th>Earned when</Th><Th>Works, low stakes only</Th></Tr></thead>
            <tbody>
              {data.levels.map((l) => (
                <Tr key={l.name} rule="bottom-last">
                  <Td>{l.name}{l.now && <span className="text-muted-foreground"> (now)</span>}</Td>
                  <Td>{earnedBy(l)}</Td>
                  <Td>{works(l)}</Td>
                </Tr>
              ))}
            </tbody>
          </Table>
        </>
      )}
    </Section>
  )
}
