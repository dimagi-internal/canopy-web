import { useEffect, useState, type FormEvent, type JSX, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { Button } from 'canopy-ui/ui'
import { scopedPath } from '@/lib/scopedLinks'
import { type ProjectDetail, type ProjectPatch } from '@/api/work'
import { PriorityPicker } from '@/components/work/bits'
import { PROJECT_STATUSES, agentName, priorityLabel } from '@/components/work/meta'
import {
  PersonalBadge,
  AgentPicker,
  AgentsPicker,
  HealthBadge,
  PersonPicker,
  ProjectStatusBadge,
  SpecialtyBadge,
} from '@/components/work/projectBits'
import { useDirectory } from '@/components/work/useDirectory'
import { ProjectKbLink, ProjectMcpInstall } from '@/pages/projects/WorkspaceProjects'

type ProjectLink = NonNullable<ProjectDetail['links']>[number]

/** The project's main screen: its one `primary` link, a page of its own workspace. */
export function primaryLink(detail: Pick<ProjectDetail, 'links'>): ProjectLink | null {
  return (detail.links ?? []).find((l) => l.kind === 'primary') ?? null
}

export function PropertyHeader({
  detail,
  workspace,
  onSave,
  actions,
}: {
  detail: ProjectDetail
  workspace: string
  onSave: (body: ProjectPatch) => Promise<void>
  /** The page's own buttons under the name (its main screen, Add…). */
  actions?: ReactNode
}): JSX.Element {
  const editable = detail.may_edit
  const specialty = detail.kind === 'specialty'
  const directory = useDirectory(workspace)
  const lead = detail.agent_slug || detail.steward_slug || ''
  const members = detail.member_agents ?? []
  const links = (detail.links ?? []).filter((l) => l.kind !== 'primary')
  // On a phone the property grid folds behind one button; from sm up it is always open.
  const [details, setDetails] = useState(false)
  const agents = (
    <Prop label={specialty ? 'Used by' : 'Agents'}>
      <AgentsPicker
        slugs={members}
        lead={lead}
        directory={directory}
        disabled={!editable}
        label={specialty ? 'Used by' : undefined}
        menuLabel={specialty ? 'Agents that use it' : undefined}
        empty={specialty ? 'Only its lead agent' : undefined}
        onChange={(member_agents) => void onSave({ member_agents })}
      />
    </Prop>
  )
  const outcome = (
    <div className="mt-3">
      {specialty && (editable || detail.outcome) && <h2 className="text-[13px] font-medium text-foreground">What good looks like</h2>}
      {editable ? (
        <EditableText
          value={detail.outcome}
          multiline
          disabled={false}
          label="Outcome"
          placeholder={specialty ? 'What good looks like' : 'What done looks like'}
          onSave={(outcome) => void onSave({ outcome })}
          className="text-[14px] leading-relaxed text-foreground-secondary"
        />
      ) : (
        detail.outcome && (
          <p className="text-[14px] leading-relaxed text-foreground-secondary" data-testid="project-outcome">
            {detail.outcome}
          </p>
        )
      )}
    </div>
  )
  return (
    <header className="mb-8 mt-3 border-b border-border pb-5" data-testid="project-header">
      <EditableText
        value={detail.name}
        disabled={!editable}
        label="Project name"
        onSave={(name) => void onSave({ name })}
        className="text-xl font-semibold text-foreground"
      />
      {detail.visibility === 'personal' && (
        <p className="mt-1 flex items-center gap-2 text-[13px] text-muted-foreground">
          <PersonalBadge project={detail} />
          Only its lead and the agents on it can see this project.
        </p>
      )}
      {specialty && (
        <div className="mt-1 text-[13px] text-muted-foreground" data-testid="specialty-when">
          <p className="flex items-center gap-2">
            <SpecialtyBadge project={detail} />
            A way of working that agents share, not a piece of work with an end.
          </p>
          <label className="mt-1.5 flex items-start gap-2">
            <span className="shrink-0 py-0.5">Use when</span>
            {editable ? (
              <EditableText
                value={detail.use_when ?? ''}
                multiline
                rows={1}
                maxLength={300}
                disabled={false}
                label="Use when"
                placeholder="writing or reviewing code"
                onSave={(use_when) => void onSave({ use_when })}
                className="text-[13px] text-foreground"
              />
            ) : (
              <span className="py-0.5 text-foreground">{detail.use_when}</span>
            )}
          </label>
        </div>
      )}
      {specialty && outcome}
      {actions}
      <button
        type="button"
        aria-expanded={details}
        onClick={() => setDetails((on) => !on)}
        className="mt-3 text-[12px] text-muted-foreground hover:text-foreground sm:hidden"
        data-testid="project-details-toggle"
      >
        {details ? 'Hide details' : specialty ? 'Who uses and leads it' : 'Status, lead and dates'}
      </button>
      <dl
        className={`mt-3 ${details ? 'grid' : 'hidden'} grid-cols-[7rem_1fr] gap-x-3 gap-y-1.5 text-[13px] sm:grid sm:grid-cols-[7rem_1fr_7rem_1fr]`}
        data-testid="project-properties"
      >
        {specialty && agents}
        {(!specialty || editable || detail.status !== 'active') && (
          <Prop label="Status">
            <StatusControl detail={detail} onChange={(status) => void onSave({ status })} />
          </Prop>
        )}
        {!specialty && (
          <Prop label="Health">
            <HealthBadge project={detail} />
            {!detail.health && !detail.update_missing && <span className="text-foreground-subtle">No update yet</span>}
          </Prop>
        )}
        <Prop label="Lead">
          <PersonPicker email={detail.owner_email} directory={directory} disabled={!editable} onChange={(owner_email) => void onSave({ owner_email })} />
        </Prop>
        <Prop label="Lead agent">
          <AgentPicker slug={lead} directory={directory} disabled={!editable} onChange={(steward) => void onSave({ steward })} />
        </Prop>
        {!specialty && agents}
        {!specialty && (
          <>
            <Prop label="Priority">
              <PriorityPicker priority={detail.priority ?? 0} disabled={!editable} onChange={(priority) => void onSave({ priority })}>
                <span>{priorityLabel(detail.priority ?? 0)}</span>
              </PriorityPicker>
            </Prop>
            <Prop label="Start">
              <DateField label="Start date" value={detail.start_date} disabled={!editable} onChange={(start_date) => void onSave({ start_date })} />
            </Prop>
            <Prop label="Target">
              <DateField label="Target date" value={detail.target_date} disabled={!editable} onChange={(target_date) => void onSave({ target_date })} />
            </Prop>
          </>
        )}
        {editable && detail.visibility !== 'personal' && detail.status !== 'proposed' && (
          <Prop label="Kind">
            <KindControl detail={detail} onSave={onSave} />
          </Prop>
        )}
        {editable && !specialty && (
          <Prop label="Main screen">
            <PrimaryScreenField
              workspace={workspace}
              current={primaryLink(detail)}
              onSave={(link) =>
                void onSave({ links: [...(detail.links ?? []).filter((l) => l.kind !== 'primary'), ...(link ? [link] : [])] })
              }
            />
          </Prop>
        )}
      </dl>
      {!specialty && outcome}
      <div className="mt-3 flex flex-wrap items-center gap-x-4 gap-y-1 text-[12px] text-muted-foreground" data-testid="project-where">
        <span className="font-mono">{detail.address}</span>
        {detail.ext_id && lead && (
          <span>
            {agentName(lead, directory.agents)}’s {detail.ext_id}
          </span>
        )}
        {detail.drive_folder_url && (
          <a href={detail.drive_folder_url} target="_blank" rel="noreferrer" className="text-primary hover:underline">
            Drive folder
          </a>
        )}
        {detail.repo_slug && <span>Repo: {detail.repo_slug}</span>}
        {links.map((l) => (
          <a key={`${l.label}|${l.url}`} href={l.url} target="_blank" rel="noreferrer" className="text-primary hover:underline">
            {l.label || l.url}
          </a>
        ))}
        {detail.spawned_from && (
          <span data-testid="spawned-from">
            From{' '}
            <Link to={detail.spawned_from.url} className="text-primary hover:underline">
              {detail.spawned_from.ref} {detail.spawned_from.title}
            </Link>
            {detail.spawned_from.project_name ? ` in ${detail.spawned_from.project_name}` : ''}
          </span>
        )}
      </div>
      <ProjectKbLink project={detail} />
      <ProjectMcpInstall project={detail} />
    </header>
  )
}

/** A proposed project is started only from its decision card (the server says 409 otherwise). */
function StatusControl({ detail, onChange }: { detail: ProjectDetail; onChange: (s: string) => void }): JSX.Element {
  if (!detail.may_edit || detail.status === 'proposed') {
    return (
      <span className="inline-flex items-center gap-2">
        <ProjectStatusBadge status={detail.status} />
        {detail.may_edit && detail.proposal && (
          <a href="#project-proposal" className="text-[12px] text-primary hover:underline">
            Decide below
          </a>
        )}
      </span>
    )
  }
  return (
    <select
      aria-label="Project status"
      value={detail.status}
      onChange={(e) => onChange(e.target.value)}
      className="rounded border border-input bg-background px-1.5 py-0.5 text-[12px] text-foreground"
    >
      {PROJECT_STATUSES.filter((s) => s.value !== 'proposed').map((s) => (
        <option key={s.value} value={s.value}>
          {s.label}
        </option>
      ))}
    </select>
  )
}

/** Project or specialty. A specialty needs its "use when" line first, so turning it on asks for it. */
function KindControl({ detail, onSave }: { detail: ProjectDetail; onSave: (body: ProjectPatch) => Promise<void> }): JSX.Element {
  const [asking, setAsking] = useState(false)
  const [when, setWhen] = useState(detail.use_when ?? '')
  const specialty = detail.kind === 'specialty'
  const pick = (kind: string) => {
    if (kind === 'specialty') setAsking(true)
    else {
      setAsking(false)
      if (specialty) void onSave({ kind: 'project' })
    }
  }
  const submit = (e: FormEvent) => {
    e.preventDefault()
    if (!when.trim()) return
    setAsking(false)
    void onSave({ kind: 'specialty', use_when: when.trim() })
  }
  const field = 'rounded border border-input bg-background px-1.5 py-0.5 text-[12px] text-foreground placeholder:text-placeholder'
  return (
    <span className="flex min-w-0 flex-wrap items-center gap-1.5">
      <select aria-label="Kind" value={asking || specialty ? 'specialty' : 'project'} onChange={(e) => pick(e.target.value)} className={field}>
        <option value="project">Project</option>
        <option value="specialty">Specialty</option>
      </select>
      {asking && !specialty && (
        <form onSubmit={submit} className="flex flex-wrap items-center gap-1.5" data-testid="specialty-form">
          <input
            aria-label="When its agents should use it"
            placeholder="Use when… writing or reviewing code"
            value={when}
            maxLength={300}
            onChange={(e) => setWhen(e.target.value)}
            className={`${field} w-56`}
          />
          <Button size="xs" type="submit" disabled={!when.trim()}>
            Save
          </Button>
        </form>
      )}
    </span>
  )
}

function Prop({ label, children }: { label: string; children: ReactNode }): JSX.Element {
  return (
    <>
      <dt className="py-0.5 text-muted-foreground">{label}</dt>
      <dd className="flex min-w-0 items-center gap-2 py-0.5">{children}</dd>
    </>
  )
}

export function DateField({
  label,
  value,
  onChange,
  disabled,
}: {
  label: string
  value: string | null | undefined
  onChange: (d: string | null) => void
  disabled?: boolean
}): JSX.Element {
  if (disabled) return <span className="text-foreground-secondary">{value || <span className="text-foreground-subtle">—</span>}</span>
  return (
    <input
      type="date"
      aria-label={label}
      value={value ?? ''}
      onChange={(e) => onChange(e.target.value || null)}
      className="w-[8.5rem] rounded border border-transparent bg-transparent px-1 text-[12px] text-foreground-secondary hover:border-input focus:border-input"
    />
  )
}

function EditableText({
  value,
  onSave,
  disabled,
  label,
  className,
  multiline = false,
  rows = 2,
  maxLength,
  placeholder,
}: {
  value: string
  onSave: (v: string) => void
  disabled: boolean
  label: string
  className: string
  multiline?: boolean
  rows?: number
  maxLength?: number
  placeholder?: string
}): JSX.Element {
  const [draft, setDraft] = useState(value)
  useEffect(() => setDraft(value), [value])
  if (disabled) return multiline ? <p className={className}>{value}</p> : <h1 className={className}>{value}</h1>
  const commit = () => {
    const v = draft.trim()
    if (v !== value.trim() && (v || multiline)) onSave(v)
    else setDraft(value)
  }
  const field = 'w-full rounded border border-transparent bg-transparent px-1 -mx-1 hover:border-input focus:border-input focus:outline-none'
  if (multiline) {
    return (
      <textarea
        value={draft}
        aria-label={label}
        placeholder={placeholder}
        rows={rows}
        maxLength={maxLength}
        onChange={(e) => setDraft(e.target.value)}
        onBlur={commit}
        className={`${field} field-sizing-content resize-y placeholder:text-placeholder ${className}`}
      />
    )
  }
  return (
    <h1 className={className}>
      <input
        value={draft}
        aria-label={label}
        onChange={(e) => setDraft(e.target.value)}
        onBlur={commit}
        onKeyDown={(e) => {
          if (e.key === 'Enter') (e.target as HTMLInputElement).blur()
          if (e.key === 'Escape') setDraft(value)
        }}
        className={field}
      />
    </h1>
  )
}

/** Set, change or clear the project's main screen: a name and a page of this workspace. */
function PrimaryScreenField({
  workspace,
  current,
  onSave,
}: {
  workspace: string
  current: ProjectLink | null
  onSave: (link: ProjectLink | null) => void
}): JSX.Element {
  const [editing, setEditing] = useState(false)
  const [label, setLabel] = useState(current?.label ?? '')
  const prefix = scopedPath(workspace, '/')
  const [url, setUrl] = useState(current?.url ?? prefix)
  const valid = label.trim() && url.trim().startsWith(prefix) && url.trim().length > prefix.length
  if (!editing) {
    return (
      <span className="flex min-w-0 items-center gap-2">
        {current ? (
          <span className="truncate text-foreground-secondary" title={current.url}>
            {current.label} <span className="font-mono text-[11.5px] text-muted-foreground">{current.url}</span>
          </span>
        ) : (
          <span className="text-foreground-subtle">None</span>
        )}
        <button type="button" className="text-[12px] text-primary hover:underline" onClick={() => setEditing(true)}>
          {current ? 'Change' : 'Set'}
        </button>
        {current && (
          <button type="button" className="text-[12px] text-muted-foreground hover:text-foreground" onClick={() => onSave(null)}>
            Clear
          </button>
        )}
      </span>
    )
  }
  const submit = (e: FormEvent) => {
    e.preventDefault()
    if (!valid) return
    onSave({ label: label.trim(), url: url.trim(), kind: 'primary', waiting_on: '' })
    setEditing(false)
  }
  const field = 'rounded border border-input bg-background px-1.5 py-0.5 text-[12px] text-foreground placeholder:text-placeholder'
  return (
    <form onSubmit={submit} className="flex flex-wrap items-center gap-1.5" data-testid="primary-screen-form">
      <input aria-label="Main screen name" placeholder="Home" value={label} onChange={(e) => setLabel(e.target.value)} className={`${field} w-24`} />
      <input
        aria-label="Main screen page"
        placeholder={`${prefix}apps/…`}
        value={url}
        onChange={(e) => setUrl(e.target.value)}
        className={`${field} w-56 font-mono`}
      />
      <Button size="xs" type="submit" disabled={!valid}>
        Save
      </Button>
      <Button size="xs" variant="ghost" type="button" onClick={() => setEditing(false)}>
        Cancel
      </Button>
    </form>
  )
}
