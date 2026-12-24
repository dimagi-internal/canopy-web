import type { JSX } from 'react'
import { Loading } from 'canopy-ui/ui'

import { getBrainScorecard, type BrainScorecard } from '@/api/brain'
import { Td, Th, Tr } from '@/components/DataTable'
import { useLoad } from '@/hooks/useLoad'
import { RunDots, ScoreLegend, WeekBars } from '../BrainFindingViz'
import { messageOf, Section, Table } from './parts'

const pct = (p: number | null | undefined) => (p == null ? '—' : `${Math.round(p * 100)}%`)

type Score = BrainScorecard['targets'][number]
const decided = (t: Score) => (t.accepted ?? 0) + (t.done ?? 0) + (t.dismissed ?? 0)

/** How each target's findings land: made per week by where each stands now, the share taken up, open and faded now,
 *  and how many came back after they were done. Counts of findings the viewer may read, from the server. A new
 *  `version` reads it again. */
export function Scorecard({ ws, version }: { ws: string; version: number }): JSX.Element {
  const { data: card, error } = useLoad(() => getBrainScorecard(ws), [ws, version], { keepData: true })
  return (
    <Section
      title="Learner scorecard"
      note={<>The last eight weeks of each target&apos;s findings that you may see. Taken up is the share of the decided
        ones that were accepted or done; it says learning was right only as far as somebody other than the agent running
        it decided. Useful is what people said for themselves. Came back: a finding seen again
        after it was done. Right when sure: of the predictions made at each confidence and checked since, how many
        held. Runs: its latest runs, one dot each, by whether it read all it was served (hover for what a run
        reported).</>}
    >
      {error && <p className="text-xs text-destructive">{messageOf(error, 'Could not load')}</p>}
      {!card ? !error && <Loading /> : (
        <>
          <Table>
            <thead>
              <Tr head="label">
                <Th>Target</Th>
                <Th>Weekly findings</Th>
                <Th align="right">Taken up</Th>
                <Th align="right">Useful</Th>
                <Th align="right">Open</Th>
                <Th align="right">Faded</Th>
                <Th align="right">Came back</Th>
                <Th>Right when sure</Th>
                <Th>Runs</Th>
              </Tr>
            </thead>
            <tbody>
              {card.targets.map((t) => (
                <Tr key={t.target} rule="bottom-last">
                  <Td>
                    {t.learner} <span className="text-muted-foreground">{t.label}</span>
                    {t.quiet && <span className="block text-xs text-muted-foreground">Never ran. {t.quiet}.</span>}
                  </Td>
                  <Td><WeekBars score={t} /></Td>
                  <Td numeric align="right">
                    <span title={`${(t.accepted ?? 0) + (t.done ?? 0)} taken up of ${decided(t)} decided`}>
                      {pct(t.precision)}
                    </span>
                    {decided(t) > 0 && (
                      <span className="block text-xs text-muted-foreground">{t.by_people ?? 0} of {decided(t)} by a person</span>
                    )}
                  </Td>
                  <Td numeric align="right">
                    {(t.useful ?? 0) + (t.not_useful ?? 0) === 0 ? <span className="text-muted-foreground">Nobody said</span>
                      : `${t.useful ?? 0} yes, ${t.not_useful ?? 0} no`}
                  </Td>
                  <Td numeric align="right">{t.open_now ?? 0}</Td>
                  <Td numeric align="right">{t.faded_now ?? 0}</Td>
                  <Td numeric align="right">{t.came_back ?? 0}</Td>
                  <Td><Bands bands={t.bands ?? []} /></Td>
                  <Td><RunDots runs={t.runs ?? []} /></Td>
                </Tr>
              ))}
            </tbody>
          </Table>
          <ScoreLegend />
        </>
      )}
    </Section>
  )
}

/** Per band of confidence, how many checked predictions held; bands with none checked are only counted as waiting. */
function Bands({ bands }: { bands: NonNullable<BrainScorecard['targets'][number]['bands']> }): JSX.Element {
  const checked = bands.filter((b) => (b.held ?? 0) + (b.missed ?? 0) > 0)
  const waiting = bands.reduce((n, b) => n + (b.pending ?? 0), 0)
  return (
    <span className="block text-xs tabular-nums text-muted-foreground">
      {checked.map((b) => (
        <span key={b.low} className="block">
          {Math.round(b.low * 100)} to {Math.round(b.high * 100)}%: {b.held ?? 0} of {(b.held ?? 0) + (b.missed ?? 0)} held
        </span>
      ))}
      {waiting > 0 ? `${waiting} to check` : checked.length === 0 && 'None yet'}
    </span>
  )
}
