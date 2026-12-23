// A specialty's first tab, for the person who keeps it: a draft waiting on them, its skills
// with how often each is loaded, and who used it lately. What agents read (the guide) is one
// click away in full.
import { useState, type JSX } from 'react'
import { Clamp } from 'canopy-ui/ui'

import { getProjectFile, type ProjectFiles } from '@/api/work'
import { errorText } from '@/api/problem'
import { Td, Th, Tr } from '@/components/DataTable'
import { Markdown } from '@/components/Markdown'
import { Fact, Facts, ObjectColumns } from '@/components/objectPage/Facts'
import { Section } from '@/components/objectPage/settingsLayout'
import { useAgentName } from '@/components/people/ActorChip'
import { AgentPicker, AgentsPicker, PersonPicker } from '@/components/work/projectBits'
import { useDirectory } from '@/components/work/useDirectory'
import { useLoad } from '@/hooks/useLoad'

import { Decisions } from './Decisions'
import { useSave } from './ProjectFacts'
import { FilesDraft } from './ProjectFiles'
import { projectAgents, useProject } from './projectContext'

/** The page already says the name, and a skill's header block is for the machine. */
export function readable(text: string): string {
  return text.replace(/^---\n[\s\S]*?\n---\n/, '').trimStart().replace(/^# .*\n+/, '')
}

export function SpecialtyOverview(): JSX.Element {
  const { detail, files } = useProject()
  const data = files.data
  const live = data?.live ?? null
  return (
    <ObjectColumns side={<><Use /><Keepers /></>}>
      <Decisions />
      {data?.draft && <FilesDraft className="mb-8" />}
      {detail.outcome && (
        <Section id="specialty-good" title="What good looks like">
          <Clamp lines={4} className="text-[14px] leading-relaxed text-foreground-secondary">{detail.outcome}</Clamp>
        </Section>
      )}
      {files.loadError && <p role="alert" className="text-[13px] text-destructive">{files.loadError}</p>}
      {data && !live && (
        <p className="text-[13px] text-muted-foreground">
          No guide yet. Suggest one, or ask its lead agent to draft it; it appears here to publish.
        </p>
      )}
      {data && live && (
        <>
          <Section id="specialty-skills" title="Skills" description="An agent reads the guide, then loads the one skill the work needs.">
            {data.skills.length === 0 ? (
              <p className="text-[13px] text-muted-foreground">No skills yet, only the guide.</p>
            ) : (
              <ul className="divide-y divide-border rounded-lg border border-border bg-card" data-testid="specialty-skills">
                {data.skills.map((s) => (
                  <Skill key={s.name} skill={s} loaded={data.use ? (data.use.skills[s.name] ?? 0) : null} revision={live.number} />
                ))}
              </ul>
            )}
          </Section>
          {live.files.some((f) => f.path === 'README.md') && (
            <Section id="specialty-guide" title="Guide" description="What every agent using it reads first.">
              <Clamp lines={12} more="Read the full guide" className="rounded-lg border border-border bg-card px-4 py-3 text-[13px]">
                <FileProse path="README.md" revision={live.number} />
              </Clamp>
            </Section>
          )}
        </>
      )}
    </ObjectColumns>
  )
}

/** Who has opened it lately, and whether they went on to load a skill. */
function Use(): JSX.Element {
  const { detail, workspace, files, lead } = useProject()
  const nameOf = useAgentName(workspace)
  const directory = useDirectory(workspace)
  const { set, error } = useSave()
  const use: ProjectFiles['use'] = files.data?.use ?? null
  const counts = new Map((use?.agents ?? []).map((a) => [a.slug, a]))
  const agents = [...new Set([...projectAgents(detail, lead), ...counts.keys()])]
  // Most active first; who never opened it is at the end, where it reads as a list to act on.
  if (use) agents.sort((a, b) => (counts.get(b)?.opened ?? 0) + (counts.get(b)?.loaded ?? 0) - (counts.get(a)?.opened ?? 0) - (counts.get(a)?.loaded ?? 0))
  return (
    <section data-testid="specialty-use">
      <div className="mb-2 flex items-baseline justify-between gap-2">
        <h2 className="text-[13px] font-semibold text-foreground">Used by</h2>
        {use && <span className="text-[12px] text-muted-foreground">Last {use.days} days</span>}
      </div>
      <div className="overflow-hidden rounded-lg border border-border bg-card">
        <table className="w-full text-[13px]">
          <thead className="border-b border-border">
            <Tr head="label">
              <Th density="snug">Agent</Th>
              {use && <Th density="snug" align="right" title="Times it opened the guide">Opened</Th>}
              {use && <Th density="snug" align="right" title="Times it loaded a skill">Skills</Th>}
            </Tr>
          </thead>
          <tbody>
            {agents.map((slug) => {
              const c = counts.get(slug)
              const idle = !c?.opened && !c?.loaded
              return (
                <Tr key={slug} rule="bottom-last" data-testid={`use-${slug}`}>
                  <Td density="snug" className={use && idle ? 'text-muted-foreground' : 'text-foreground'}>{nameOf(slug)}</Td>
                  {use && <Td density="snug" align="right" numeric tone="muted">{c?.opened ?? 0}</Td>}
                  {use && <Td density="snug" align="right" numeric tone="muted">{c?.loaded ?? 0}</Td>}
                </Tr>
              )
            })}
          </tbody>
        </table>
      </div>
      {use && use.opened > 0 && !use.loaded && (
        <p className="mt-2 text-[12px] text-warning">Agents read the guide and skip its skills. The guide should say which one to load, and when.</p>
      )}
      {detail.may_edit && (
        <div className="mt-1.5 text-[13px]">
          <AgentsPicker
            slugs={detail.member_agents ?? []}
            lead={lead}
            directory={directory}
            label="Change which agents use it"
            menuLabel="Agents that use it"
            trigger={<span className="py-1 text-[12px] font-medium text-primary">Add or remove agents</span>}
            onChange={(member_agents) => set({ member_agents })}
          />
        </div>
      )}
      {error && <p role="alert" className="mt-1 text-[12px] text-destructive">{error}</p>}
    </section>
  )
}

/** Who keeps it: they publish what its agents draft. */
function Keepers(): JSX.Element {
  const { detail, workspace, lead } = useProject()
  const directory = useDirectory(workspace)
  const { set, error } = useSave()
  return (
    <div>
      <Facts title="Kept by">
        <Fact label="Lead">
          <PersonPicker email={detail.owner_email} directory={directory} disabled={!detail.may_edit} onChange={(owner_email) => set({ owner_email })} />
        </Fact>
        <Fact label="Lead agent">
          <AgentPicker slug={lead} directory={directory} disabled={!detail.may_edit} onChange={(steward) => set({ steward })} />
        </Fact>
        <Fact label="Address"><span className="break-all font-mono text-[12px] text-muted-foreground">{detail.address}</span></Fact>
      </Facts>
      {error && <p role="alert" className="mt-1 text-[12px] text-destructive">{error}</p>}
    </div>
  )
}

function FileProse({ path, revision }: { path: string; revision: number }): JSX.Element {
  const { workspace, handle } = useProject()
  const { data, error } = useLoad(() => getProjectFile(workspace, handle, path, revision), [workspace, handle, path, revision])
  if (error) return <p role="alert" className="text-[13px] text-destructive">{errorText(error, 'Could not read it')}</p>
  if (data === null) return <div role="status" aria-label="Loading" className="h-24 animate-pulse rounded bg-muted" />
  return <Markdown wrapped className="text-[13px] leading-relaxed text-foreground-secondary">{readable(data)}</Markdown>
}

function Skill({ skill, loaded, revision }: {
  skill: ProjectFiles['skills'][number]
  loaded: number | null
  revision: number
}): JSX.Element {
  const [open, setOpen] = useState(false)
  return (
    <li>
      <details onToggle={(e) => setOpen((e.target as HTMLDetailsElement).open)}>
        <summary className="cursor-pointer px-4 py-2.5 text-[13px] hover:bg-muted/50">
          <span className="font-medium text-foreground">{skill.name}</span>
          {loaded !== null && (
            <span className="float-right pl-3 text-[12px] text-muted-foreground">{loaded ? `Loaded ${loaded}×` : 'Not loaded'}</span>
          )}
          {skill.description && <span className="mt-0.5 block text-[12.5px] text-muted-foreground">{skill.description}</span>}
        </summary>
        {open && <div className="px-4 pb-4"><FileProse path={`skills/${skill.name}/SKILL.md`} revision={revision} /></div>}
      </details>
    </li>
  )
}
