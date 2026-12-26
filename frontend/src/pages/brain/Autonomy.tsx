import type { JSX } from 'react'

import { getBrainAutonomy, type BrainAutonomy } from '@/api/brain'
import { Td, Th, Tr } from '@/components/DataTable'
import { useLoad } from '@/hooks/useLoad'
import { messageOf, Section, Table } from './parts'

// WHAT LEARNING MAY FIX BY ITSELF, on the Setup and audit tab: how many of its recent fixes stopped their problem, the level
// that earns, and what each level allows (`apps/brain/autonomy.py`, where the rule and every number of it live).

type Level = BrainAutonomy['levels'][number]
const percent = (n: number) => `${Math.round(n * 100)}%`

/** What a level lets an agent start with nobody asked. */
function allows(l: Level): string {
  if (!l.per_day) return 'Nothing'
  const seen = l.sessions > 1 ? `seen in ${l.sessions} or more sessions` : `at least ${percent(l.sure)} sure`
  return `Up to ${l.per_day} a day, from the last ${l.days} days, ${seen}`
}

function earnedBy(l: Level): string {
  if (!l.per_day) return `More fail than hold, over ${l.judged} or more fixes`
  return l.judged ? `${percent(l.held)} or more hold, over ${l.judged} or more fixes` : 'Where it starts'
}

export function Autonomy({ ws }: { ws: string }): JSX.Element {
  const { data, error } = useLoad(() => getBrainAutonomy(ws), [ws])
  return (
    <Section
      title="What learning may fix by itself"
      note={<>A fix held if its problem has not come back two weeks later. The more that hold, the more an agent may fix without
        being asked, and the fewer, the less. The share is read cautiously while there are few. Anything high stakes, or that
        needs a choice, always waits for a person.</>}
    >
      {error && <p className="text-xs text-destructive">{messageOf(error, 'Could not load')}</p>}
      {data && (
        <>
          <p className="text-[13px] text-foreground">
            {data.judged ? `${data.held} of the last ${data.judged} fixes held. ` : 'No fix is old enough to judge yet. '}
            {data.early_judged > data.judged &&
              `Counting every fix at least ${data.early_days} days old, ${data.early_held} of ${data.early_judged} have held so far. `}
            {(data.may_fix ?? []).length} open {(data.may_fix ?? []).length === 1 ? 'finding qualifies' : 'findings qualify'} now, and {data.left_today} more may start today.
          </p>
          <Table>
            <thead><Tr head="label"><Th>Level</Th><Th>Earned when</Th><Th>May fix, low stakes only</Th></Tr></thead>
            <tbody>
              {data.levels.map((l) => (
                <Tr key={l.name} rule="bottom-last">
                  <Td>{l.name}{l.now && <span className="text-muted-foreground"> (now)</span>}</Td>
                  <Td>{earnedBy(l)}</Td>
                  <Td>{allows(l)}</Td>
                </Tr>
              ))}
            </tbody>
          </Table>
        </>
      )}
    </Section>
  )
}
