// A project's settings: the words that define it, saved with a button; who is on it; who
// publishes; and turning it into a specialty or back. Status, lead and dates are changed where
// they are shown, on the overview. A reader gets the people only (the tab is then "People").
import { useState, type FormEvent, type JSX } from 'react'
import {
  Button,
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  Field,
  Input,
  Textarea,
  confirmAction,
} from 'canopy-ui/ui'

import type { ProjectPatch } from '@/api/work'
import { SettingRow } from '@/components/objectPage/SettingRow'
import { Section } from '@/components/objectPage/settingsLayout'
import { useAgentName } from '@/components/people/ActorChip'
import { PROJECT_STATUSES } from '@/components/work/meta'
import { scopedPath } from '@/lib/scopedLinks'

import { useSave } from './ProjectFacts'
import { PersonPublishes } from './ProjectFiles'
import { ProjectMembers } from './ProjectMembers'
import { ProjectShares } from './ProjectShares'
import { SpecialtyUse } from './SpecialtyUse'
import { LeadAgentPublishes } from './ProjectUpdates'
import { ReachNote } from './ReachNote'
import { primaryLink, projectAgents, sayList, useProject } from './projectContext'

const LIST = 'divide-y divide-border rounded-lg border border-border bg-card px-4 py-3'

export function ProjectSettingsTab(): JSX.Element {
  const { detail, workspace, handle, lead, reload } = useProject()
  const shared = detail.visibility !== 'personal'
  const specialty = detail.kind === 'specialty'
  return (
    <div className="max-w-3xl">
      {detail.may_edit && <Definition key={detail.id} />}
      {shared && <ProjectMembers detail={detail} workspace={workspace} handle={handle} onChanged={reload} />}
      {shared && <ProjectShares detail={detail} workspace={workspace} handle={handle} onChanged={reload} />}
      {detail.kind === 'specialty' && <SpecialtyUse workspace={workspace} handle={handle} />}
      {(detail.may_edit || detail.may_decide) && (
        <Section id="project-publishing" title="Publishing">
          <div className={LIST}>
            {!specialty && lead && detail.agent_slug && (
              <LeadAgentPublishes detail={detail} workspace={workspace} handle={handle} onChanged={reload} />
            )}
            <PersonPublishes />
          </div>
        </Section>
      )}
      {detail.may_edit && (
        <Section id="project-kind" title={specialty ? 'Status and kind' : 'Kind'}>
          <div className={LIST}>
            {specialty && <SpecialtyStatus />}
            {shared && detail.status !== 'proposed' && <Kind />}
          </div>
        </Section>
      )}
    </div>
  )
}

/** The words that define it, and a project's main screen. One form, one Save. */
function Definition(): JSX.Element {
  const { detail, workspace, save } = useProject()
  const specialty = detail.kind === 'specialty'
  const prefix = scopedPath(workspace, '/')
  const saved = {
    name: detail.name,
    use_when: detail.use_when ?? '',
    outcome: detail.outcome ?? '',
    screen: primaryLink(detail)?.label ?? '',
    url: primaryLink(detail)?.url ?? '',
  }
  const savedKey = JSON.stringify(saved)
  const [form, setForm] = useState(saved)
  const [shownKey, setShownKey] = useState(savedKey)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [done, setDone] = useState(false)
  // Someone else (an agent, another tab) changed it: show what is there now. Set while rendering, not in an
  // effect: an effect also runs after the first render, and wiped what was typed before it did.
  if (shownKey !== savedKey) {
    setShownKey(savedKey)
    setForm(saved)
  }
  const dirty = JSON.stringify(form) !== savedKey
  const set = (key: keyof typeof saved) => (e: { target: { value: string } }) => {
    setDone(false)
    setForm((f) => ({ ...f, [key]: e.target.value }))
  }

  const url = form.url.trim()
  const wrongPage = Boolean(url) && !(url.startsWith(prefix) && url.length > prefix.length)
  const halfScreen = Boolean(url) !== Boolean(form.screen.trim())
  const invalid = !form.name.trim() || (specialty && !form.use_when.trim()) || wrongPage || halfScreen

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    if (!dirty || invalid || busy) return
    const others = (detail.links ?? []).filter((l) => l.kind !== 'primary')
    const name = form.name.trim()
    const outcome = form.outcome.trim()
    const use_when = form.use_when.trim()
    // Only what changed: an agent may be writing the other fields.
    const body: ProjectPatch = {
      ...(name !== saved.name && { name }),
      ...(outcome !== saved.outcome && { outcome }),
      ...(specialty && use_when !== saved.use_when && { use_when }),
      ...((form.screen !== saved.screen || form.url !== saved.url) && {
        links: url ? [...others, { label: form.screen.trim(), url, kind: 'primary', waiting_on: '' }] : others,
      }),
    }
    setBusy(true)
    const failed = await save(body)
    setBusy(false)
    setError(failed)
    setDone(!failed)
  }

  return (
    <Section id="project-definition" title="About" description={specialty ? <ReachNote /> : undefined}>
      <form onSubmit={(e) => void submit(e)} className="space-y-4" data-testid="project-definition">
        <Field label="Name" error={form.name.trim() ? undefined : 'Give it a name.'}>
          <Input value={form.name} onChange={set('name')} />
        </Field>
        {specialty && (
          <Field
            label="Use when"
            hint="The work that should make an agent open it. Shown to each of them when a run starts."
            error={form.use_when.trim() ? undefined : 'Agents need this line to know when to open it.'}
          >
            <Input value={form.use_when} maxLength={300} onChange={set('use_when')} placeholder="writing or reviewing code" />
          </Field>
        )}
        <Field label={specialty ? 'What good looks like' : 'What done looks like'}>
          <Textarea value={form.outcome} onChange={set('outcome')} className="min-h-20" />
        </Field>
        {!specialty && (
          <div className="grid gap-4 sm:grid-cols-[12rem_1fr]">
            <Field label="Main screen" optional error={halfScreen && url ? 'Name its button.' : undefined}>
              <Input value={form.screen} onChange={set('screen')} placeholder="Home" />
            </Field>
            <Field
              label="Its page"
              optional
              hint="The page behind the button at the top of the project."
              error={wrongPage ? `A page of this workspace: it starts with ${prefix}` : halfScreen && !url ? 'Which page does it open?' : undefined}
            >
              <Input value={form.url} onChange={set('url')} placeholder={`${prefix}apps/…`} className="font-mono" />
            </Field>
          </div>
        )}
        <div className="flex items-center gap-3">
          <Button type="submit" disabled={!dirty || invalid || busy}>{busy ? 'Saving…' : 'Save'}</Button>
          {dirty && !busy && <Button type="button" variant="outline" onClick={() => setForm(saved)}>Cancel</Button>}
          <span role="status" className="text-[13px] text-muted-foreground">{done && !dirty ? 'Saved' : ''}</span>
        </div>
        {error && <p role="alert" className="text-[13px] text-destructive">{error}</p>}
      </form>
    </Section>
  )
}

/** A specialty is active until it is retired; its overview shows a status only when it is not. */
function SpecialtyStatus(): JSX.Element {
  const { detail } = useProject()
  const { set, error } = useSave()
  return (
    <SettingRow
      label="Status"
      help="Only an active specialty is offered to its agents."
      control={
        <select aria-label="Status" value={detail.status} onChange={(e) => set({ status: e.target.value })}>
          {PROJECT_STATUSES.filter((s) => s.value !== 'proposed' || detail.status === 'proposed').map((s) => (
            <option key={s.value} value={s.value}>{s.label}</option>
          ))}
        </select>
      }
    >
      {error && <p role="alert" className="text-[12px] text-destructive">{error}</p>}
    </SettingRow>
  )
}

/** Project or specialty. Either way it changes what its agents are told, so it asks first. */
function Kind(): JSX.Element {
  const { detail, workspace, lead, save } = useProject()
  const nameOf = useAgentName(workspace)
  const [asking, setAsking] = useState(false)
  const [when, setWhen] = useState(detail.use_when ?? '')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const names = projectAgents(detail, lead).map(nameOf)
  const who = names.length ? sayList(names) : 'Its agents'
  const change = async (body: ProjectPatch) => {
    setBusy(true)
    const failed = await save(body)
    setBusy(false)
    setError(failed)
    return !failed
  }
  if (detail.kind === 'specialty') {
    const back = async () => {
      const yes = await confirmAction({
        title: `Make ${detail.name} a project again?`,
        body: `${who} will no longer be told when to use it. Its files and skills stay.`,
        action: 'Make it a project',
      })
      if (yes) void change({ kind: 'project' })
    }
    return (
      <SettingRow
        label="Specialty"
        help="A way of working its agents share, with no end date."
        control={<Button size="sm" variant="outline" disabled={busy} onClick={() => void back()}>Make it a project…</Button>}
      >
        {error && <p role="alert" className="text-[12px] text-destructive">{error}</p>}
      </SettingRow>
    )
  }
  return (
    <SettingRow
      label="Project"
      help="Work with an end. A specialty is a way of working instead: its agents are told when to use it."
      control={<Button size="sm" variant="outline" onClick={() => setAsking(true)}>Make it a specialty…</Button>}
    >
      <Dialog open={asking} onOpenChange={setAsking}>
        <DialogContent>
          <form
            data-testid="specialty-form"
            className="flex flex-col gap-4"
            onSubmit={(e) => {
              e.preventDefault()
              if (!when.trim() || busy) return
              void change({ kind: 'specialty', use_when: when.trim() }).then((ok) => ok && setAsking(false))
            }}
          >
            <DialogHeader>
              <DialogTitle>Make {detail.name} a specialty?</DialogTitle>
              <DialogDescription>{who} will be told at the start of each run to open it for the work you name here.</DialogDescription>
            </DialogHeader>
            <Field label="Use when" error={error} hint="The work that should make an agent open it.">
              <Input value={when} maxLength={300} onChange={(e) => setWhen(e.target.value)} placeholder="writing or reviewing code" />
            </Field>
            <DialogFooter>
              <Button type="button" variant="outline" onClick={() => setAsking(false)}>Cancel</Button>
              <Button type="submit" disabled={busy || !when.trim()}>Make it a specialty</Button>
            </DialogFooter>
          </form>
        </DialogContent>
      </Dialog>
    </SettingRow>
  )
}
