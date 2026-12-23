// What a specialty's agents read, for a person to read too: the guide as they get it
// (README.md, from `open_project`), then each skill with how often it was loaded. The raw
// files are in `ProjectFiles`, below it.
import { useEffect, useState, type JSX } from 'react'

import { getProjectFile, type ProjectFiles, type ProjectFilesRevision } from '@/api/work'
import { Markdown } from '@/components/Markdown'

/** The page already says the name, and a skill's header block is for the machine. */
export function readable(text: string): string {
  return text.replace(/^---\n[\s\S]*?\n---\n/, '').trimStart().replace(/^# .*\n+/, '')
}

const times = (n: number): string => (n === 1 ? 'once' : n === 2 ? 'twice' : `${n.toLocaleString()} times`)

/** "In the last 30 days the guide was opened 6 times and a skill was loaded once. Not opened by eva." */
export function UseLine({ use }: { use: NonNullable<ProjectFiles['use']> }): JSX.Element {
  if (!use.opened && !use.loaded) {
    return <p className="mb-3 text-[13px] text-muted-foreground" data-testid="specialty-use">No use recorded in the last {use.days} days.</p>
  }
  const idle = use.agents.filter((a) => !a.opened && !a.loaded).map((a) => a.slug)
  return (
    <div className="mb-3 text-[13px] text-muted-foreground" data-testid="specialty-use">
      <p>
        In the last {use.days} days the guide was opened {times(use.opened)} and a skill was loaded{' '}
        {use.loaded ? times(use.loaded) : 'zero times'}.
        {idle.length > 0 && ` Not opened by ${idle.join(', ')}.`}
      </p>
      {use.opened > 0 && !use.loaded && (
        <p className="text-warning">Agents read the guide and skip its skills. The guide should say which one to load, and when.</p>
      )}
    </div>
  )
}

function FileProse({ workspace, handle, path, revision }: {
  workspace: string
  handle: string
  path: string
  revision: number
}): JSX.Element {
  const [text, setText] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  useEffect(() => {
    let live = true
    getProjectFile(workspace, handle, path, revision).then(
      (t) => live && setText(t),
      (err: unknown) => live && setError(err instanceof Error ? err.message : 'Could not read it'),
    )
    return () => {
      live = false
    }
  }, [workspace, handle, path, revision])
  if (error) return <p className="text-[13px] text-destructive">{error}</p>
  if (text === null) return <p className="text-[13px] text-muted-foreground">Loading…</p>
  return <Markdown wrapped className="text-[13px] leading-relaxed text-foreground-secondary">{readable(text)}</Markdown>
}

function Skill({ skill, loaded, ...at }: {
  skill: ProjectFiles['skills'][number]
  loaded: number | null
  workspace: string
  handle: string
  revision: number
}): JSX.Element {
  const [open, setOpen] = useState(false)
  return (
    <li className="border-b border-border last:border-b-0">
      <details onToggle={(e) => setOpen((e.target as HTMLDetailsElement).open)}>
        <summary className="cursor-pointer px-3 py-2 text-[13px]">
          <span className="font-medium text-foreground">{skill.name}</span>
          {loaded !== null && (
            <span className="text-[12px] text-muted-foreground"> · {loaded ? `loaded ${times(loaded)}` : 'not loaded yet'}</span>
          )}
          {skill.description && <span className="mt-0.5 block text-[12.5px] text-muted-foreground">{skill.description}</span>}
        </summary>
        {open && (
          <div className="px-3 pb-3">
            <FileProse {...at} path={`skills/${skill.name}/SKILL.md`} />
          </div>
        )}
      </details>
    </li>
  )
}

export function SpecialtyGuide({ workspace, handle, live, skills, use }: {
  workspace: string
  handle: string
  live: ProjectFilesRevision
  skills: ProjectFiles['skills']
  use: ProjectFiles['use']
}): JSX.Element {
  const at = { workspace, handle, revision: live.number }
  return (
    <>
      {use && <UseLine use={use} />}
      {live.files.some((f) => f.path === 'README.md') && (
        <div className="mb-3 rounded-lg border border-border bg-card px-4 py-3" data-testid="specialty-guide">
          <FileProse {...at} path="README.md" />
        </div>
      )}
      {skills.length > 0 && (
        <>
          <h3 className="mb-1.5 text-[13px] font-medium text-foreground">Skills</h3>
          <ul className="mb-3 rounded-lg border border-border bg-card" data-testid="specialty-skills">
            {skills.map((s) => (
              <Skill key={s.name} skill={s} loaded={use ? (use.skills[s.name] ?? 0) : null} {...at} />
            ))}
          </ul>
        </>
      )}
    </>
  )
}
