import { Fragment, useState, type JSX } from 'react'
import { Button, StatusBadge, Loading } from 'canopy-ui/ui'

import { getBrainState, type BrainState } from '@/api/brain'
import { Td, Th, Tr } from '@/components/DataTable'
import { useLoad } from '@/hooks/useLoad'
import { Autonomy } from './Autonomy'
import { Flags } from './Flags'
import { Groups } from './Groups'
import { Lately } from './Lately'
import { LearnerForm, LearningReadsSection } from './LearnerSettings'
import { Empty, messageOf, Section, Table } from './parts'
import { Progress } from './Progress'
import { Runs, StoredLinks } from './RunsAndLinks'
import { Scorecard } from './Scorecard'
import { Targets } from './Targets'
import { WhyNotRead } from './WhyNotRead'

// The Brain page's "Setup and audit" tab: whether learning may read here, what it may read, what runs, on whose
// agreement, and what each run read. Every count and refusal is the server's (`apps/brain/state.py`).

const CLASSES = ['individual', 'memory', 'project', 'system', 'aggregate'] as const

/** Everything that makes learning run and shows what it read: the workspace's brain state, its settings and runs. What
 *  is on screen stays while it reads again, and when that fails. */
export function SetupTab({ ws }: { ws: string }): JSX.Element {
  const { data: state, error, reload } = useLoad(() => getBrainState(ws), [ws])
  // Bumped with every change made here and every run seen to finish, so the runs and the scorecard read again with the state.
  const [version, setVersion] = useState(0)
  const onChanged = () => {
    reload()
    setVersion((v) => v + 1)
  }
  return (
    <>
      {error && <p className="text-[13px] text-destructive">{messageOf(error, 'Could not load')}</p>}
      {state ? <Setup ws={ws} state={state} version={version} onChanged={onChanged} />
        : !error && <Loading />}
    </>
  )
}

const scopeNote = (scope: string) => (scope === 'workspace' ? 'whole workspace' : 'yours only')

function counts(map: Record<string, number>): string {
  const parts = Object.entries(map).map(([k, n]) => `${k.replace(/_/g, ' ')} ${n}`)
  return parts.length ? parts.join(', ') : '—'
}

function Setup({ ws, state, version, onChanged }: {
  ws: string; state: BrainState; version: number; onChanged: () => void
}): JSX.Element {
  const readsOn = state.learning_reads?.on ?? false
  // The learner whose settings are open, by slug.
  const [editing, setEditing] = useState('')
  return (
    <div className="space-y-4">
      {state.can_manage && <Progress ws={ws} />}
      {state.learning_reads && <LearningReadsSection ws={ws} reads={state.learning_reads} onChanged={onChanged} />}

      <Lately ws={ws} version={version} />

      <Section
        title="Consent"
        note={
          <>
            Members who agreed to each class, per workspace: counts, never names; a count under{' '}
            {state.consent.workspaces[0]?.small ?? 3} shows as &lt;{state.consent.workspaces[0]?.small ?? 3}. You agreed to{' '}
            {state.consent.mine.length ? state.consent.mine.join(', ') : 'nothing yet'}.
          </>
        }
      >
        {state.consent.workspaces.length === 0 ? (
          <Empty>Counts by workspace are for its owners and admins.</Empty>
        ) : (
          <Table>
            <thead>
              <Tr head="label">
                <Th>Workspace</Th>
                <Th align="right">Members</Th>
                <Th align="right">Any</Th>
                {CLASSES.map((c) => (
                  <Th key={c} align="right">{c}</Th>
                ))}
              </Tr>
            </thead>
            <tbody>
              {state.consent.workspaces.map((w) => (
                <Tr key={w.workspace} rule="bottom-last">
                  <Td>{w.name}</Td>
                  <Td numeric align="right">{w.members}</Td>
                  <Td numeric align="right">{w.agreed_any ?? `<${w.small}`}</Td>
                  {CLASSES.map((c) => (
                    <Td key={c} numeric align="right">{w.agreed[c] ?? `<${w.small}`}</Td>
                  ))}
                </Tr>
              ))}
            </tbody>
          </Table>
        )}
      </Section>

      <Section title="Sources" note="What could be learned from: open or withdrawn, and the sealed ones by why.">
        {state.sources.length === 0 ? (
          <Empty>No sources yet.</Empty>
        ) : (
          <Table>
            <thead>
              <Tr head="label">
                <Th>Workspace</Th>
                <Th>Counted</Th>
                <Th align="right">Open</Th>
                <Th align="right">Withdrawn</Th>
                <Th>Sealed</Th>
              </Tr>
            </thead>
            <tbody>
              {state.sources.map((s) => (
                <Tr key={s.workspace} rule="bottom-last">
                  <Td>{s.workspace}</Td>
                  <Td tone="muted">{scopeNote(s.scope)}</Td>
                  <Td numeric align="right">{s.open}</Td>
                  <Td numeric align="right">{s.withdrawn}</Td>
                  <Td tone="muted">{counts(s.sealed)}</Td>
                </Tr>
              ))}
            </tbody>
          </Table>
        )}
      </Section>

      <StoredLinks ws={ws} state={state} />

      <Section title="Learners" note="What is registered to learn, whether it is on, how much of a session it reads, and who answers for it.">
        <Table>
          <thead>
            <Tr head="label">
              <Th>Learner</Th>
              <Th>Class</Th>
              <Th>Enabled</Th>
              <Th hideBelow="sm">Scope</Th>
              <Th align="right">Targets</Th>
              <Th hideBelow="md">Operator</Th>
              <Th>Accountable admin</Th>
              {state.can_manage && <Th srOnly>Manage</Th>}
            </Tr>
          </thead>
          <tbody>
            {state.learners.map((l) => (
              <Fragment key={l.slug}>
              <Tr rule="bottom-last">
                <Td>
                  {l.name} <span className="font-mono text-muted-foreground">{l.slug}</span>
                </Td>
                <Td>{l.purpose_class}</Td>
                <Td>
                  <StatusBadge tone={l.enabled ? 'success' : 'neutral'}>{l.enabled ? 'on' : 'off'}</StatusBadge>
                </Td>
                <Td hideBelow="sm">{l.scope}</Td>
                <Td numeric align="right">
                  {l.runnable ? (l.targets ?? 0) : <span className="text-xs text-muted-foreground">
                    {l.purpose_class === 'individual' || l.purpose_class === 'memory' ? 'per person' : 'built in'}
                  </span>}
                </Td>
                <Td hideBelow="md" tone="muted">{l.operators?.length ? l.operators.join(', ') : '—'}</Td>
                <Td tone="muted">{l.accountable || 'nobody yet'}</Td>
                {state.can_manage && (
                  <Td>
                    {l.configurable && (
                      <Button size="sm" variant="ghost" onClick={() => setEditing(editing === l.slug ? '' : l.slug)}>
                        {editing === l.slug ? 'Close' : 'Configure'}
                      </Button>
                    )}
                  </Td>
                )}
              </Tr>
              {editing === l.slug && (
                <Tr rule="bottom-last">
                  <Td colSpan={8}>
                    <LearnerForm ws={ws} learner={l} onSaved={() => { setEditing(''); onChanged() }} />
                  </Td>
                </Tr>
              )}
              </Fragment>
            ))}
          </tbody>
        </Table>
      </Section>

      <Targets ws={ws} state={state} reads={readsOn} onChanged={onChanged} />
      <Groups ws={ws} canManage={state.can_manage} onChanged={onChanged} />
      {(state.targets ?? []).length > 0 && <Scorecard ws={ws} version={version} />}

      <Runs ws={ws} state={state} version={version} onFinished={onChanged} />
      <WhyNotRead ws={ws} state={state} />
      <Autonomy ws={ws} />
      <Flags ws={ws} flags={state.flags ?? []} onChanged={onChanged} />

      <Section
        title="Removals and cascade work"
        note="Counts only, never what was removed. Your own removals are listed in your learning settings."
      >
        {state.cascade.length === 0 ? (
          <Empty>Nothing pending, nothing removed in the last seven days.</Empty>
        ) : (
          <Table>
            <thead>
              <Tr head="label">
                <Th>Workspace</Th>
                <Th>Counted</Th>
                <Th align="right">To re-derive</Th>
                <Th align="right">Learners not yet told</Th>
                <Th align="right">Sessions removed, 7d</Th>
                <Th align="right">Outputs withdrawn, 7d</Th>
                <Th align="right">Outputs stale, 7d</Th>
              </Tr>
            </thead>
            <tbody>
              {state.cascade.map((c) => (
                <Tr key={c.workspace} rule="bottom-last">
                  <Td>{c.workspace}</Td>
                  <Td tone="muted">{scopeNote(c.scope)}</Td>
                  <Td numeric align="right">{c.rederive_open}</Td>
                  <Td numeric align="right">{c.revocations_undelivered}</Td>
                  <Td numeric align="right">{c.removed_recently}</Td>
                  <Td numeric align="right">{c.outputs_withdrawn_recently}</Td>
                  <Td numeric align="right">{c.outputs_stale_recently}</Td>
                </Tr>
              ))}
            </tbody>
          </Table>
        )}
      </Section>
    </div>
  )
}
