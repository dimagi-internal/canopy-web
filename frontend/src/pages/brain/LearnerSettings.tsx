import { useState, type JSX } from 'react'
import { Button, StatusBadge } from 'canopy-ui/ui'

import {
  configureLearner,
  setLearningReads,
  type BrainState,
  type LearnerConfig,
  type LearningReads,
} from '@/api/brain'
import { Td, Th, Tr } from '@/components/DataTable'
import { relativeAge } from '@/lib/relativeAge'
import { FIELD, messageOf, Section, Table } from './parts'

// Whether learners may read here, and each learner's own settings.

const onOff = (v: boolean | null | undefined) => (v == null ? 'inherit' : v ? 'on' : 'off')

/** "Learning reads": whether learners may read this workspace's sessions at all. Its owners and admins change it; every
 *  change is listed, newest first. */
export function LearningReadsSection({ ws, reads, onChanged }: {
  ws: string; reads: LearningReads; onChanged: () => void
}): JSX.Element {
  const [choice, setChoice] = useState(onOff(reads.own))
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState('')
  const save = async () => {
    setBusy(true)
    setNote('')
    try {
      await setLearningReads(ws, choice === 'inherit' ? null : choice === 'on')
      onChanged()
    } catch (e) {
      setNote(messageOf(e, 'Could not save'))
    } finally {
      setBusy(false)
    }
  }
  const where = reads.own != null
    ? 'set here'
    : reads.source ? `inherited from ${reads.source}` : 'not set here or above, so off'
  return (
    <Section
      title="Learning reads"
      note="Whether learners may read this workspace's sessions (and the ones below it that do not set their own). On, a session is still read only when everyone in it agreed."
    >
      <p className="flex flex-wrap items-center gap-2 text-[13px] text-foreground">
        <StatusBadge tone={reads.on ? 'success' : 'neutral'} dot>{reads.on ? 'On' : 'Off'}</StatusBadge>
        <span className="text-muted-foreground">{where}</span>
      </p>
      {reads.can_edit && (
        <div className="flex flex-wrap items-center gap-1.5 text-[13px]">
          <label htmlFor="learning-reads" className="text-muted-foreground">Learning reads in {ws}</label>
          <select
            id="learning-reads"
            value={choice}
            onChange={(e) => setChoice(e.target.value)}
            className="rounded-md border border-input bg-background px-1.5 py-0.5 text-xs text-foreground"
          >
            <option value="on">On</option>
            <option value="off">Off</option>
            <option value="inherit">Inherit</option>
          </select>
          <Button size="sm" variant="outline" disabled={busy || choice === onOff(reads.own)} onClick={() => void save()}>
            {busy ? 'Saving…' : 'Save'}
          </Button>
          {note && <span role="status" className="text-xs text-destructive">{note}</span>}
        </div>
      )}
      {(reads.changes ?? []).length > 0 && (
        <Table>
          <thead>
            <Tr head="label">
              <Th>When</Th>
              <Th>Who</Th>
              <Th>Setting</Th>
              <Th>In effect</Th>
            </Tr>
          </thead>
          <tbody>
            {(reads.changes ?? []).map((c) => (
              <Tr key={`${c.at}-${c.by}`} rule="bottom-last">
                <Td tone="muted" nowrap>{relativeAge(c.at, undefined, { seconds: false })}</Td>
                <Td>{c.by || 'someone'}</Td>
                <Td>{onOff(c.before)} → {onOff(c.after)}</Td>
                <Td>{c.was_on ? 'on' : 'off'} → {c.now_on ? 'on' : 'off'}</Td>
              </Tr>
            ))}
          </tbody>
        </Table>
      )}
    </Section>
  )
}

/** A learner's settings a workspace's owners and admins may change: which agents of this workspace or below operate it,
 *  and (when every operator it has lives here or below) whether it is on and the plugin command a run starts with.
 *  Where and when it runs is its targets. Only what changed is sent; the server refuses the rest. */
export function LearnerForm({ ws, learner, onSaved }: { ws: string; learner: BrainState['learners'][number]; onSaved: () => void }): JSX.Element {
  const [enabled, setEnabled] = useState(learner.enabled)
  const current = learner.operators ?? []
  const [operators, setOperators] = useState(current.join(', '))
  const [entry, setEntry] = useState(learner.entry)
  const [busy, setBusy] = useState(false)
  const [note, setNote] = useState('')
  const save = async () => {
    setBusy(true)
    setNote('')
    try {
      const named = operators.split(',').map((s) => s.trim()).filter(Boolean)
      const body: LearnerConfig = {
        ...(named.join(',') !== current.join(',') ? { operators: named } : {}),
        ...(entry.trim() !== learner.entry ? { entry: entry.trim() } : {}),
        ...(enabled !== learner.enabled ? { enabled } : {}),
      }
      await configureLearner(ws, learner.slug, body)
      onSaved()
    } catch (e) {
      setNote(messageOf(e, 'Could not save'))
    } finally {
      setBusy(false)
    }
  }
  return (
    <form
      aria-label={`Configure ${learner.slug}`}
      className="flex flex-wrap items-center gap-2 text-xs"
      onSubmit={(e) => { e.preventDefault(); void save() }}
    >
      <label className="flex items-center gap-1">
        <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} /> Enabled
      </label>
      <label className="flex items-center gap-1">
        Operators
        <input aria-label="Operator agents" placeholder="agent slugs, comma separated" value={operators}
               onChange={(e) => setOperators(e.target.value)} className={`w-44 ${FIELD}`} />
      </label>
      <label className="flex items-center gap-1">
        Entry
        <input aria-label="Entry command" placeholder="/plugin:skill" value={entry}
               onChange={(e) => setEntry(e.target.value)} className={`w-44 ${FIELD}`} />
      </label>
      <Button size="sm" variant="outline" type="submit" disabled={busy}>{busy ? 'Saving…' : 'Save'}</Button>
      {note && <span role="status" className="text-destructive">{note}</span>}
    </form>
  )
}
