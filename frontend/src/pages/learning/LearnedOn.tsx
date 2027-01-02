// The Learning list of one thing that is not a project: a product, an agent. What was found about it may sit anywhere in
// the organisation, so it is read from the top workspace the viewer is in there, and the server still shows only what
// they may read.
import { useMemo, type JSX } from 'react'
import { Loading } from 'canopy-ui/ui'

import { listFindingsOn, type BrainOutput } from '@/api/brain'
import type { WorkspaceOut } from '@/api/workspaces'
import { useLoad } from '@/hooks/useLoad'
import { useWorkspace } from '@/workspace/WorkspaceProvider'
import { best } from './findingState'
import { LearnedList } from './LearnedList'

/** The highest workspace above `slug`, through ones the viewer is in. A team is its own: a read above it leaves it out. */
export function topOf(workspaces: readonly (Pick<WorkspaceOut, 'slug' | 'parent'> & { kind?: string })[], slug: string): string {
  if (workspaces.find((w) => w.slug === slug)?.kind === 'team') return slug
  const parent = new Map(workspaces.map((w) => [w.slug, w.parent]))
  let top = slug
  for (let up = parent.get(top); up && parent.has(up) && up !== slug; up = parent.get(top)) top = up
  return top
}

export function LearnedOn({ workspace, thing, it, openMeans, partOf }: {
  workspace: string
  /** As a finding names it: `product:<slug>`, `agent:<slug>`. */
  thing: string
  it: string
  openMeans?: string
  partOf?: (o: BrainOutput) => string
}): JSX.Element {
  const { workspaces, loading } = useWorkspace()
  const top = topOf(workspaces, workspace)
  const { data, error, reload } = useLoad(() => (loading ? Promise.resolve(null) : listFindingsOn(top, thing, 'live')),
    [loading, top, thing], { keepData: true })
  const live = useMemo(() => [...(data ?? [])].sort(best), [data])
  if (error && !data) return <p role="alert" className="text-[13px] text-destructive">{error.message}</p>
  if (!data) return <Loading rows={5} />
  return <LearnedList key={thing} here={thing} it={it} live={live} reload={reload} openMeans={openMeans} partOf={partOf}
                      loadClosed={() => listFindingsOn(top, thing, 'closed')} />
}
