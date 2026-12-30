import { type JSX } from 'react'

import { getBrainProgress, type BrainProgress } from '@/api/brain'
import { Td, Th, Tr } from '@/components/DataTable'
import { useLoad } from '@/hooks/useLoad'
import { messageOf, Section, Table } from './parts'

// IS BRAIN GETTING BETTER, first on the Setup and audit tab: each part of its work as a share now and before, and whether
// the difference is more than chance (`apps/brain/progress.py`, where every count and verdict is made).

type Part = BrainProgress['parts'][number]
type Share = Part['now']

const PARTS: Record<Part['key'], [string, string]> = {
  problems: ['Sessions with a problem', 'What Brain is for: fewer is better'],
  read: ['Sessions Brain read', 'Of all the sessions it may read'],
  caught: ['Problems it caught', 'Of the problems in sessions it read'],
  real: ['Findings that are real', 'Something really went wrong'],
  cause: ['Causes that are right', 'Of the real ones'],
  fix: ['Fixes that would stop it', 'What it suggested, for the real ones'],
  held: ['Fixes that held', 'Not back two weeks after they were made'],
  runs: ['Runs that went well', 'Read all they were given, with no trouble'],
}
const VERDICTS: Record<Part['verdict'], string> = {
  improved: 'Better', worse: 'Worse', no_change: 'No clear change', too_few: 'Too few to say',
}
const percent = (s: Share) => `${Math.round((100 * s.count) / s.of)}%`

const Cell = ({ share }: { share: Share }): JSX.Element => (share.of
  ? <>{percent(share)} <span className="whitespace-nowrap text-muted-foreground">({share.count} of {share.of})</span></>
  : <span className="text-muted-foreground">None yet</span>)

export function Progress({ ws }: { ws: string }): JSX.Element {
  const { data, error } = useLoad(() => getBrainProgress(ws), [ws])
  const week = data?.week && new Date(`${data.week}T00:00:00Z`)
    .toLocaleDateString(undefined, { day: 'numeric', month: 'short', timeZone: 'UTC' })
  return (
    <Section
      title="Is Brain getting better?"
      note={<>Each week an agent checks sessions and findings picked at random, without knowing which week they are from or what
        Brain said. Better or worse means the difference is more than chance.</>}
    >
      {error && <p className="text-xs text-destructive">{messageOf(error, 'Could not load')}</p>}
      {data && (
        <>
          <p className="text-[13px] text-foreground">
            {week ? `Now is the week of ${week}. Before is the four weeks before it.` : 'The first weekly check has not finished yet.'}
            {data.waiting > 0 && ` ${data.waiting} ${data.waiting === 1 ? 'is' : 'are'} still being checked.`}
          </p>
          <Table>
            <thead><Tr head="label"><Th>Part</Th><Th>Now</Th><Th>Before</Th><Th>Verdict</Th></Tr></thead>
            <tbody>
              {data.parts.map((p) => {
                const earlier = p.earlier.filter((e) => e.of).map(percent)
                return (
                  <Tr key={p.key} rule="bottom-last">
                    <Td>{PARTS[p.key][0]}<span className="block text-xs text-muted-foreground">{PARTS[p.key][1]}</span></Td>
                    <Td><Cell share={p.now} />
                      {(p.less_often ?? 0) > 0 && <span className="block text-xs text-muted-foreground">{p.less_often} more happen
                        less often than before</span>}</Td>
                    <Td><Cell share={p.before} />
                      {earlier.length > 0 && <span className="block text-xs text-muted-foreground">Rounds before: {earlier.join(', ')}</span>}</Td>
                    <Td>{VERDICTS[p.verdict]}</Td>
                  </Tr>
                )
              })}
            </tbody>
          </Table>
        </>
      )}
    </Section>
  )
}
