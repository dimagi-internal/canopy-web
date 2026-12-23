// The column of facts beside a project's overview: where it stands and who has it, each
// changed in place by its picker (a choice saves as it is made; words are in Settings).
import { useState, type JSX } from 'react'
import { Link } from 'react-router-dom'
import { Button } from 'canopy-ui/ui'

import type { ProjectPatch } from '@/api/work'
import { DateField } from '@/components/DateField'
import { Fact, Facts } from '@/components/objectPage/Facts'
import { useAgentName } from '@/components/people/ActorChip'
import { PriorityPicker } from '@/components/work/bits'
import { PROJECT_STATUSES, priorityLabel } from '@/components/work/meta'
import { AgentPicker, AgentsPicker, HealthBadge, PersonPicker, ProgressBar, ProjectStatusBadge } from '@/components/work/projectBits'
import { useDirectory } from '@/components/work/useDirectory'

import { useProject } from './projectContext'

/** Save a picked value, and say under the facts when it did not save. */
export function useSave(): { set: (body: ProjectPatch) => void; error: string | null } {
  const { save } = useProject()
  const [error, setError] = useState<string | null>(null)
  return { set: (body) => void save(body).then(setError), error }
}

export function ProjectFacts(): JSX.Element {
  const { detail, workspace, lead } = useProject()
  const directory = useDirectory(workspace)
  const { set, error } = useSave()
  const [planning, setPlanning] = useState(false)
  const editable = detail.may_edit
  const progress = detail.progress
  const planned = Boolean(detail.priority || detail.start_date || detail.target_date)
  return (
    <div data-testid="project-properties" className="space-y-2">
      <Facts>
        <Fact label="Status"><StatusControl onChange={(status) => set({ status })} /></Fact>
        {detail.health && <Fact label="Health"><HealthBadge project={detail} missing={false} /></Fact>}
        {progress && progress.total > 0 && (
          <Fact label="Done"><span data-testid="project-progress"><ProgressBar done={progress.done} total={progress.total} /></span></Fact>
        )}
        <Fact label="Lead">
          <PersonPicker email={detail.owner_email} directory={directory} disabled={!editable} onChange={(owner_email) => set({ owner_email })} />
        </Fact>
        <Fact label="Lead agent">
          <AgentPicker slug={lead} directory={directory} disabled={!editable} onChange={(steward) => set({ steward })} />
        </Fact>
        <Fact label="Agents">
          <AgentsPicker slugs={detail.member_agents ?? []} lead={lead} directory={directory} disabled={!editable} onChange={(member_agents) => set({ member_agents })} />
        </Fact>
        {/* Most projects have none of these three, so they wait behind one line until one is set. */}
        {(planned || planning) && (
          <>
            <Fact label="Priority">
              <PriorityPicker priority={detail.priority ?? 0} disabled={!editable} onChange={(priority) => set({ priority })}>
                <span>{priorityLabel(detail.priority ?? 0)}</span>
              </PriorityPicker>
            </Fact>
            <Fact label="Start">
              <DateField label="Start date" value={detail.start_date} disabled={!editable} onChange={(start_date) => set({ start_date })} />
            </Fact>
            <Fact label="Target">
              <DateField label="Target date" value={detail.target_date} disabled={!editable} onChange={(target_date) => set({ target_date })} />
            </Fact>
          </>
        )}
      </Facts>
      {editable && !planned && !planning && (
        <Button size="xs" variant="ghost" className="-ml-2 text-muted-foreground" onClick={() => setPlanning(true)}>
          Add priority, start or target date
        </Button>
      )}
      {error && <p role="alert" className="text-[12px] text-destructive">{error}</p>}
    </div>
  )
}

/** A proposed project is started only from its decision card (the server says 409 otherwise). */
function StatusControl({ onChange }: { onChange: (s: string) => void }): JSX.Element {
  const { detail } = useProject()
  if (!detail.may_edit || detail.status === 'proposed') return <ProjectStatusBadge status={detail.status} />
  return (
    <select aria-label="Project status" value={detail.status} onChange={(e) => onChange(e.target.value)}>
      {PROJECT_STATUSES.filter((s) => s.value !== 'proposed').map((s) => (
        <option key={s.value} value={s.value}>{s.label}</option>
      ))}
    </select>
  )
}

/** Where its things are: its address, folder, repository and links. */
export function ProjectWhere(): JSX.Element {
  const { detail, workspace, lead } = useProject()
  const nameOf = useAgentName(workspace)
  const links = (detail.links ?? []).filter((l) => l.kind !== 'primary')
  const outside = 'break-words text-primary hover:underline'
  return (
    <section data-testid="project-where">
      <h2 className="mb-2 text-[13px] font-semibold text-foreground">Links and address</h2>
      <ul className="space-y-1.5 text-[13px] text-muted-foreground">
        {detail.drive_folder_url && (
          <li><a href={detail.drive_folder_url} target="_blank" rel="noreferrer" className={outside}>Drive folder</a></li>
        )}
        {links.map((l) => (
          <li key={`${l.label}|${l.url}`}>
            <a href={l.url} target="_blank" rel="noreferrer" className={outside}>{l.label || l.url}</a>
          </li>
        ))}
        {detail.repo_slug && <li>Repo: {detail.repo_slug}</li>}
        <li className="break-all font-mono text-[12px]" title="What to call it when you ask an agent to open it">{detail.address}</li>
        {detail.ext_id && lead && <li>{nameOf(lead)}’s {detail.ext_id}</li>}
        {detail.spawned_from && (
          <li data-testid="spawned-from">
            From{' '}
            <Link to={detail.spawned_from.url} className={outside}>
              {detail.spawned_from.ref} {detail.spawned_from.title}
            </Link>
            {detail.spawned_from.project_name ? ` in ${detail.spawned_from.project_name}` : ''}
          </li>
        )}
      </ul>
    </section>
  )
}
