// A project's files: the git repository canopy hosts for the project
// (`apps/agents/project_files.py`) — its skills, the scripts they run and their docs.
// What is published runs in the project's member agents' turns with its vault, so the files
// are written (drafted and published) only by the people and agents that vault opens to: its
// people, and its lead and member agents. Where its people turn on "only a person publishes"
// (`person_publishes`, off by default), an agent drafts and a person publishes here after
// reading the draft; an agent's publish is always told to the project's people.
import { useState, type JSX } from 'react'
import { Button, Switch, confirmAction } from 'canopy-ui/ui'

import {
  discardProjectFiles,
  getProjectFile,
  publishProjectFiles,
  setProjectFilesPersonPublishes,
  type ProjectFilesRevision,
} from '@/api/work'
import { errorText } from '@/api/problem'
import { Td, Th, Tr } from '@/components/DataTable'
import { SettingRow } from '@/components/objectPage/SettingRow'
import { Section } from '@/components/objectPage/settingsLayout'
import { useAgentName } from '@/components/people/ActorChip'

import { useProject } from './projectContext'
import { ReachNote } from './ReachNote'

const CHANGE_TONE: Record<string, string> = {
  added: 'text-success',
  modified: 'text-warning',
  removed: 'text-destructive',
}

function FileText({ path, revision }: { path: string; revision: number }): JSX.Element {
  const { workspace, handle } = useProject()
  const [text, setText] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  return (
    <details
      className="mt-0.5"
      onToggle={(e) => {
        if ((e.target as HTMLDetailsElement).open && text === null) {
          getProjectFile(workspace, handle, path, revision).then(setText, (err: unknown) =>
            setError(errorText(err, 'Could not read it')),
          )
        }
      }}
    >
      <summary className="cursor-pointer break-all font-mono text-[12px] text-foreground">{path}</summary>
      {error && <p role="alert" className="text-[12px] text-destructive">{error}</p>}
      {text !== null && (
        <pre className="mt-1 max-h-80 overflow-auto whitespace-pre-wrap rounded bg-muted p-2 font-mono text-[11.5px] text-foreground-secondary">
          {text}
        </pre>
      )}
    </details>
  )
}

/** The draft waiting to be published: what it changes, and Publish or Discard. */
export function FilesDraft({ className = '' }: { className?: string }): JSX.Element | null {
  const { detail, workspace, handle, files } = useProject()
  const nameOf = useAgentName(workspace)
  const draft = files.data?.draft
  if (!files.data || !draft) return null
  const { may_publish, person_publishes } = files.data
  const specialty = detail.kind === 'specialty'
  const by = (rev: ProjectFilesRevision) => (rev.author_agent ? nameOf(rev.author_agent) : rev.author || 'someone')
  const discard = async () => {
    const yes = await confirmAction({
      title: `Discard draft ${draft.number}?`,
      body: 'Its changes are lost. What is live stays as it is.',
      action: 'Discard',
      destructive: true,
    })
    if (yes) void files.act(() => discardProjectFiles(workspace, handle, draft.number))
  }
  return (
    <section
      aria-label="Draft waiting to be published"
      className={`rounded-lg border border-warning/40 bg-warning/5 px-4 py-3 text-[13px] ${className}`}
      data-testid="project-files-draft"
    >
      <p className="font-medium text-foreground">
        {by(draft)} drafted a change{draft.message ? `: ${draft.message}` : ''}
      </p>
      <ul className="mt-2 space-y-0.5">
        {draft.changes.map((c) => (
          <li key={c.path} className="flex gap-2">
            <span className={`w-16 shrink-0 text-[12px] ${CHANGE_TONE[c.change] ?? 'text-muted-foreground'}`}>{c.change}</span>
            {c.change === 'removed' ? (
              <span className="break-all font-mono text-[12px] text-muted-foreground line-through">{c.path}</span>
            ) : (
              <FileText path={c.path} revision={draft.number} />
            )}
          </li>
        ))}
      </ul>
      <div className="mt-3 flex flex-wrap items-center gap-2">
        {may_publish ? (
          <Button size="sm" disabled={files.busy}
            onClick={() => void files.act(() => publishProjectFiles(workspace, handle, draft.number, draft.root_sha256))}>
            Publish
          </Button>
        ) : (
          <span className="text-[12px] text-muted-foreground">
            {person_publishes
              ? 'Waiting for one of the project’s people to publish it.'
              : specialty
                ? 'Waiting for its lead agent or one of its people to publish it.'
                : 'Waiting for one of the project’s people or agents to publish it.'}
          </span>
        )}
        <Button size="sm" variant="ghost" disabled={files.busy} onClick={() => void discard()}>
          Discard
        </Button>
        {may_publish && specialty && <span className="text-[12px] text-muted-foreground"><ReachNote /></span>}
      </div>
      {files.error && <p role="alert" className="mt-2 text-[12px] text-destructive">{files.error}</p>}
    </section>
  )
}

/** The Files and tools tab's files: what is live, and a draft over it. */
export function ProjectFiles(): JSX.Element | null {
  const { detail, files } = useProject()
  const { data, loadError } = files
  if (!data) return loadError ? <p role="alert" className="text-[13px] text-destructive">{loadError}</p> : null
  const { live, draft } = data
  if (!live && !draft && !data.may_draft) return null
  const specialty = detail.kind === 'specialty'
  return (
    <Section
      id="project-files"
      title="Files"
      description={specialty
        ? 'The guide (README.md) and its skills, as the agents using it get them.'
        : "Skills, the scripts they run, and their docs. What is published is used in its agents' runs, with its vault."}
    >
      {draft && <FilesDraft className="mb-4" />}
      {live ? (
        <div className="overflow-x-auto rounded-lg border border-border bg-card" data-testid="project-files-live">
          <table className="w-full text-[13px]">
            <thead>
              <Tr rule="bottom" head="label">
                <Th density="snug">Revision {live.number}{live.published_by ? `, published by ${live.published_by}` : ''}</Th>
                <Th density="snug" align="right">Size</Th>
              </Tr>
            </thead>
            <tbody>
              {live.files.map((f) => (
                <Tr rule="bottom-last" top key={f.path}>
                  <Td density="roomy"><FileText path={f.path} revision={live.number} /></Td>
                  <Td density="roomy" tone="muted" align="right" nowrap>{f.size.toLocaleString()} B</Td>
                </Tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="text-[13px] text-muted-foreground">
          Nothing published yet. Its people, or its lead and member agents, draft files
          ({data.policy.join(', ')}); they appear here to publish.
        </p>
      )}
    </Section>
  )
}

/** Whether an agent may publish the files, or only a person: a switch for whoever may set it. */
export function PersonPublishes(): JSX.Element | null {
  const { detail, workspace, handle, files } = useProject()
  const data = files.data
  if (!data) return null
  const agents = detail.kind === 'specialty' ? 'its lead agent' : 'its agents'
  return (
    <SettingRow
      testId="project-files-publisher"
      label="Only a person publishes its files"
      help={data.person_publishes
        ? 'Agents draft changes, and one of its people publishes them.'
        : `Its people or ${agents} can publish changes; its people are told each time.`}
      control={data.may_set_person_publishes ? (
        <Switch
          label="Only a person publishes its files"
          checked={data.person_publishes}
          disabled={files.busy}
          onCheckedChange={(on) => void files.act(() => setProjectFilesPersonPublishes(workspace, handle, on))}
        />
      ) : (
        <span className="text-[13px] text-muted-foreground">{data.person_publishes ? 'On' : 'Off'}</span>
      )}
    >
      {files.error && <p role="alert" className="text-[12px] text-destructive">{files.error}</p>}
    </SettingRow>
  )
}
