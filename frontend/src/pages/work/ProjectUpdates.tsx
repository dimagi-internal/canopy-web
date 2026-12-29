// A project's updates: the latest one, the drafts its agents wrote that wait for a person, and
// posting one. An update is a health and a few words; a page shows one, never a pile of them.
import { errorText } from '@/api/problem'
import { useState, type FormEvent, type JSX } from 'react'
import { Link } from 'react-router-dom'
import {
  Button,
  Clamp,
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  Field,
  Segmented,
  StatusBadge,
  Switch,
  Textarea,
} from 'canopy-ui/ui'
import { postUpdate, publishUpdate, setUpdateSettings, type Health, type ProjectDetail, type ProjectUpdate } from '@/api/work'
import { Markdown } from '@/components/Markdown'
import { SettingRow } from '@/components/objectPage/SettingRow'
import { Section } from '@/components/objectPage/settingsLayout'
import { useAgentName } from '@/components/people/ActorChip'
import { HEALTHS, displayPerson, healthMeta } from '@/components/work/meta'
import { relativeAge } from '@/lib/relativeAge'
import { projectPath } from './projectContext'

/** An agent's display name by slug (`useAgentName`). */
type NameOf = (slug: string) => string

function authorOf(u: ProjectUpdate, nameOf: NameOf): string {
  if (u.author_agent) return nameOf(u.author_agent)
  if (u.author_email) return displayPerson(u.author_email)
  return 'someone'
}

/** ", published by …" for an agent's update — the person, or the lead agent itself. */
function publishedBy(u: ProjectUpdate, nameOf: NameOf): string {
  if (!u.author_agent) return ''
  if (u.published_by_agent) return `, published by ${nameOf(u.published_by_agent)}`
  if (u.published_by_email) return `, published by ${displayPerson(u.published_by_email)}`
  return ''
}

/** "3 tasks done · 2 added · target Nov 1 → Nov 15 · Beta 4/6" from an update's `diff`. */
export function diffSummary(diff: Record<string, unknown> | undefined | null): string[] {
  if (!diff) return []
  const out: string[] = []
  const done = Number(diff.tasks_done ?? 0)
  const added = Number(diff.tasks_added ?? 0)
  if (done) out.push(`${done} task${done === 1 ? '' : 's'} done`)
  if (added) out.push(`${added} added`)
  const target = diff.target_date
  if (Array.isArray(target) && target.length === 2) out.push(`target ${target[0] ?? 'none'} → ${target[1] ?? 'none'}`)
  const ms = Array.isArray(diff.milestones) ? (diff.milestones as { name?: string; done?: number; total?: number }[]) : []
  for (const m of ms) if (m?.name) out.push(`${m.name} ${m.done ?? 0}/${m.total ?? 0}`)
  return out
}

function HealthChip({ health }: { health: string }): JSX.Element | null {
  const h = healthMeta(health)
  return h ? (
    <StatusBadge tone={h.tone} dot>
      {h.label}
    </StatusBadge>
  ) : null
}

/** The latest update, and the newest draft waiting under it. The page leaves the section out
 *  while the project has neither. */
export function UpdatesSection({
  detail,
  workspace,
  handle,
  onChanged,
  onPost,
}: {
  detail: ProjectDetail
  workspace: string
  handle: string
  onChanged: () => void
  /** Open the "Post an update" dialog. */
  onPost: () => void
}): JSX.Element {
  const nameOf = useAgentName(workspace)
  const latest = detail.latest_update ?? null
  // Newest first: an older draft describes a past the newer one already covers.
  const drafts = [...(detail.draft_updates ?? [])].sort((a, b) => b.created_at.localeCompare(a.created_at))
  const [newest, ...older] = drafts
  const [showOlder, setShowOlder] = useState(false)
  const diff = diffSummary(latest?.diff)
  const row = (d: ProjectUpdate) => (
    <DraftRow key={d.id} draft={d} canPublish={detail.may_edit} workspace={workspace} handle={handle} onChanged={onChanged} />
  )
  return (
    <Section
      id="project-update"
      title="Latest update"
      action={detail.may_edit && <Button size="sm" variant="outline" onClick={onPost}>Post an update</Button>}
    >
      {latest ? (
        <article className="rounded-lg border border-border bg-card px-4 py-3" data-testid="latest-update">
          <div className="mb-2 flex flex-wrap items-center gap-2 text-[12px] text-muted-foreground">
            <HealthChip health={latest.health} />
            <span>
              {authorOf(latest, nameOf)}
              {publishedBy(latest, nameOf)}
            </span>
            <span title={latest.published_at ?? latest.created_at}>
              {relativeAge(latest.published_at ?? latest.created_at, new Date(), { seconds: false })}
            </span>
            {detail.update_missing && <span data-testid="update-missing">· a new one is due</span>}
          </div>
          {latest.body ? (
            <Clamp lines={10} className="text-[13px]"><Markdown className="text-[13px]">{latest.body}</Markdown></Clamp>
          ) : (
            <p className="text-[13px] text-muted-foreground">No words, just the health.</p>
          )}
          {diff.length > 0 && (
            <p className="mt-2 text-[12px] text-muted-foreground" data-testid="update-diff">
              Since the last update: {diff.join(' · ')}
            </p>
          )}
        </article>
      ) : (
        <p className="text-[13px] text-muted-foreground">Nothing published yet.</p>
      )}

      {newest && (
        <div className="mt-4" data-testid="draft-updates">
          <h3 className="mb-1.5 text-[13px] font-medium text-foreground">
            {drafts.length === 1 ? 'A draft is waiting to be published' : `${drafts.length} drafts are waiting to be published`}
          </h3>
          <ul className="divide-y divide-border rounded-lg border border-border bg-card">
            {row(newest)}
            {showOlder && older.map(row)}
          </ul>
          <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-muted-foreground">
            {older.length > 0 && (
              <Button size="xs" variant="ghost" aria-expanded={showOlder} onClick={() => setShowOlder((on) => !on)}>
                {showOlder ? 'Hide older drafts' : `Show ${older.length} older ${older.length === 1 ? 'draft' : 'drafts'}`}
              </Button>
            )}
            {older.length > 1 && detail.may_decide && detail.agent_slug && !detail.lead_agent_may_publish && (
              <span>
                Drafts piling up?{' '}
                <Link to={`${projectPath(workspace, handle, 'settings')}#project-publishing`} className="text-primary hover:underline">
                  Let {nameOf(detail.agent_slug)} publish its own
                </Link>
              </span>
            )}
          </div>
        </div>
      )}
    </Section>
  )
}

/** Whether the lead agent publishes its own updates: a switch for whoever may decide it, words
 *  for everyone else. */
export function LeadAgentPublishes({
  detail,
  workspace,
  handle,
  onChanged,
}: {
  detail: ProjectDetail
  workspace: string
  handle: string
  onChanged: () => void
}): JSX.Element | null {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const nameOf = useAgentName(workspace)
  const lead = detail.agent_slug
  if (!lead) return null
  const on = Boolean(detail.lead_agent_may_publish)
  const name = nameOf(lead)
  const set = (next: boolean) => {
    setBusy(true)
    setError(null)
    setUpdateSettings(workspace, handle, { lead_agent_may_publish: next })
      .then(onChanged)
      .catch((err: unknown) => setError(errorText(err, 'Could not change it')))
      .finally(() => setBusy(false))
  }
  return (
    <SettingRow
      testId="lead-agent-publishes"
      label={`${name} publishes its own updates`}
      help={on ? 'Its updates appear as soon as it writes them.' : 'It writes drafts, and a person publishes them.'}
      control={detail.may_decide
        ? <Switch label={`${name} publishes its own updates`} checked={on} disabled={busy} onCheckedChange={set} />
        : <span className="text-[13px] text-muted-foreground">{on ? 'On' : 'Off'}</span>}
    >
      {error && <p role="alert" className="text-[12px] text-destructive">{error}</p>}
    </SettingRow>
  )
}

const HEALTH_OPTIONS = HEALTHS.map((h) => ({ value: h.value, label: h.label }))

/** Write an update: its health and a few words. */
export function PostUpdateDialog({ open, onOpenChange, workspace, handle, onPosted, draft = '' }: {
  open: boolean
  onOpenChange: (open: boolean) => void
  workspace: string
  handle: string
  onPosted: () => void
  /** Words to start from. */
  draft?: string
}): JSX.Element {
  const [health, setHealth] = useState<Health>('on_track')
  const [body, setBody] = useState(draft)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const submit = (e: FormEvent) => {
    e.preventDefault()
    if (busy) return
    setBusy(true)
    setError(null)
    postUpdate(workspace, handle, { health, body: body.trim() })
      .then(() => {
        setBody('')
        onOpenChange(false)
        onPosted()
      })
      .catch((err: unknown) => setError(errorText(err, 'Could not post the update')))
      .finally(() => setBusy(false))
  }
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent>
        <form onSubmit={submit} className="flex flex-col gap-4" data-testid="post-update">
          <DialogHeader>
            <DialogTitle>Post an update</DialogTitle>
            <DialogDescription>How it is going, for everyone who can see this project.</DialogDescription>
          </DialogHeader>
          <Segmented label="Health" value={health} options={HEALTH_OPTIONS} onChange={setHealth} className="self-start" />
          <Field label="Update" optional error={error} hint="What moved, what is next, what is in the way. Markdown works.">
            <Textarea value={body} onChange={(e) => setBody(e.target.value)} className="min-h-28" />
          </Field>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>Cancel</Button>
            <Button type="submit" disabled={busy}>{busy ? 'Posting…' : 'Post update'}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}

function DraftRow({
  draft,
  canPublish,
  workspace,
  handle,
  onChanged,
}: {
  draft: ProjectUpdate
  canPublish: boolean
  workspace: string
  handle: string
  onChanged: () => void
}): JSX.Element {
  // The agent's suggested health, which the publisher may change.
  const [health, setHealth] = useState<Health>(HEALTHS.find((h) => h.value === draft.health)?.value ?? 'on_track')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const nameOf = useAgentName(workspace)
  const publish = () => {
    setBusy(true)
    setError(null)
    publishUpdate(workspace, handle, draft.id, { health })
      .then(onChanged)
      .catch((err: unknown) => setError(errorText(err, 'Could not publish')))
      .finally(() => setBusy(false))
  }
  return (
    <li className="px-4 py-3 text-[13px]" data-testid={`draft-${draft.id}`}>
      <div className="mb-1 flex flex-wrap items-center gap-2 text-[12px] text-muted-foreground">
        <span>Draft by {authorOf(draft, nameOf)}</span>
        <span>{relativeAge(draft.created_at, new Date(), { seconds: false })}</span>
      </div>
      {draft.body && <Clamp lines={5} className="text-[13px]"><Markdown className="text-[13px]">{draft.body}</Markdown></Clamp>}
      {canPublish && (
        <div className="mt-3 flex flex-wrap items-center gap-3">
          <Segmented label="Health" value={health} options={HEALTH_OPTIONS} onChange={setHealth} />
          <Button size="sm" disabled={busy} onClick={publish}>
            {busy ? 'Publishing…' : 'Publish'}
          </Button>
        </div>
      )}
      {error && <p role="alert" className="mt-1 text-[12px] text-destructive">{error}</p>}
    </li>
  )
}
