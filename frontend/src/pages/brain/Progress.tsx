import { Fragment, type JSX } from 'react'

import { getBrainProgress, type BrainProgress } from '@/api/brain'
import { Td, Th, Tr } from '@/components/DataTable'
import { useLoad } from '@/hooks/useLoad'
import { messageOf, Section, Table } from './parts'

// IS BRAIN GETTING BETTER, first on the Setup and audit tab: each part of its work as a share now and before, and whether
// the difference is more than chance, then what became of what it raised (`apps/brain/progress.py`, where every count and
// verdict is made). Problems, improvements and project ideas are told apart.

type Part = BrainProgress['parts'][number]
type Share = Part['now']

const PARTS: Record<Part['key'], [string, string]> = {
  problems: ['Sessions with a problem', 'What Brain is for: fewer is better'],
  read: ['Sessions Brain read', 'Of all the sessions it may read'],
  place: ['Findings that name the right place to fix', 'Of the real ones'],
  caught: ['Problems it caught', 'Of the problems in sessions it read'],
  real: ['Findings that are real', 'Something really went wrong'],
  cause: ['Causes that are right', 'Of the real ones'],
  fix: ['Fixes that would stop it', 'What it suggested, for the real ones'],
  held: ['Fixes that held', 'Not back two weeks after they were made'],
  imp_caught: ['Improvements it caught', 'Of those sessions it read showed a need for'],
  imp_real: ['Improvements with a real need', 'People or agents really needed it'],
  imp_fix: ['Suggestions that would meet it', 'Of the ones with a real need'],
  imp_helped: ['Improvements that helped', 'The number it was meant to move got better'],
  runs: ['Runs that went well', 'Read all they were given, with no trouble'],
}
const VERDICTS: Record<Part['verdict'], string> = {
  improved: 'Better', worse: 'Worse', no_change: 'No clear change', too_few: 'Too few to say',
}
const GROUPS: [Part['about'], string][] = [
  ['all', 'Overall'], ['problems', 'Problems'], ['improvements', 'Improvements to things that already work'],
]
type Found = BrainProgress['found'][number]
const KINDS: Record<Found['kind'], string> = { problems: 'Problems', improvements: 'Improvements', ideas: 'Project ideas' }
const total = (f: Found, key: 'raised' | 'taken_up' | 'declined' | 'waiting') => f.weeks.reduce((n, w) => n + w[key], 0)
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
              {GROUPS.map(([about, name]) => {
                const parts = data.parts.filter((p) => p.about === about)
                return parts.length > 0 && (
                  <Fragment key={about}>
                    <Tr rule="bottom-last"><Td colSpan={4} className="font-medium text-foreground">{name}</Td></Tr>
                    {parts.map((p) => <PartRow key={p.key} part={p} />)}
                  </Fragment>
                )
              })}
            </tbody>
          </Table>
          {data.by_driver.some((d) => d.problems.of > 0) && (
            <Table>
              <thead><Tr head="label"><Th>Sessions checked so far</Th><Th>Had a problem</Th><Th>Brain read</Th><Th>Problems it caught</Th></Tr></thead>
              <tbody>
                {data.by_driver.map((d) => (
                  <Tr key={String(d.person)} rule="bottom-last">
                    <Td>{d.person ? 'A person wrote in it' : 'An agent ran it alone'}</Td>
                    <Td><Cell share={d.problems} /></Td><Td><Cell share={d.read} /></Td><Td><Cell share={d.caught} /></Td>
                  </Tr>
                ))}
              </tbody>
            </Table>
          )}
          <Table>
            <thead><Tr head="label"><Th>Raised in the last {data.found[0]?.weeks.length ?? 0} weeks</Th><Th>Raised</Th><Th>Taken up</Th>
              <Th>Declined</Th><Th>Not decided</Th></Tr></thead>
            <tbody>
              {data.found.map((f) => (
                <Tr key={f.kind} rule="bottom-last">
                  <Td>{KINDS[f.kind]}<span className="block text-xs text-muted-foreground">Week by week:{' '}
                    {f.weeks.map((w) => w.raised).join(', ')}</span></Td>
                  <Td>{total(f, 'raised')}</Td><Td>{total(f, 'taken_up')}</Td><Td>{total(f, 'declined')}</Td>
                  <Td>{total(f, 'waiting')}</Td>
                </Tr>
              ))}
            </tbody>
          </Table>
        </>
      )}
    </Section>
  )
}

function PartRow({ part: p }: { part: Part }): JSX.Element {
  const earlier = p.earlier.filter((e) => e.of).map(percent)
  return (
    <Tr rule="bottom-last">
      <Td>{PARTS[p.key][0]}<span className="block text-xs text-muted-foreground">{PARTS[p.key][1]}</span></Td>
      <Td><Cell share={p.now} />
        {(p.less_often ?? 0) > 0 && <span className="block text-xs text-muted-foreground">{p.less_often} more happen
          less often than before</span>}</Td>
      <Td><Cell share={p.before} />
        {earlier.length > 0 && <span className="block text-xs text-muted-foreground">Rounds before: {earlier.join(', ')}</span>}</Td>
      <Td>{VERDICTS[p.verdict]}</Td>
    </Tr>
  )
}
