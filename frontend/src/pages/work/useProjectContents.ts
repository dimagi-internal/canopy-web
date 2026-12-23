// How much each tab of a project's page holds, so the page offers the ones with something in
// them. Each lives with another part of canopy (views, meetings, check-ins, ideas), so it is
// asked there; one that cannot be read counts as nothing, and its tab is still in Add.
import { getProjectTeam } from '@/api/agents'
import { listProjectCheckins } from '@/api/checkins'
import { listDynamicViews } from '@/api/dynamicViews'
import { listMeetings } from '@/api/meetings'
import { listProjectMembers, type ProjectDetail } from '@/api/work'
import { useLoad } from '@/hooks/useLoad'

export interface ProjectContents {
  views: number
  meetings: number
  checkins: number
  /** Ideas, and links or decisions "Where it stands" would show. */
  ideas: number
  standing: number
  /** People on it by name. */
  members: number
}

const NOTHING: ProjectContents = { views: 0, meetings: 0, checkins: 0, ideas: 0, standing: 0, members: 0 }

export function useProjectContents(
  detail: ProjectDetail | null,
  at: { workspace: string; handle: string; lead: string; agentRef: string },
): { contents: ProjectContents; reload: () => void } {
  const { workspace, handle, lead, agentRef } = at
  const id = detail?.id ?? null
  const { data, reload } = useLoad<ProjectContents>(async () => {
    if (id === null) return NOTHING
    const count = <T,>(p: Promise<T>, n: (value: T) => number): Promise<number> => p.then(n).catch(() => 0)
    const team = lead && agentRef ? getProjectTeam(lead, agentRef).catch(() => null) : Promise.resolve(null)
    const [views, meetings, checkins, members, t] = await Promise.all([
      count(listDynamicViews(handle), (rows) => rows.filter((r) => r.workspace === workspace && r.project === handle).length),
      count(listMeetings({ project: `${workspace}/${handle}` }), (r) => r.meetings.length),
      lead && agentRef ? count(listProjectCheckins({ agent: lead, ref: agentRef, workspace }), (r) => r.length) : 0,
      count(listProjectMembers(workspace, handle), (p) => (p.members ?? []).length),
      team,
    ])
    return {
      views,
      meetings,
      checkins,
      members,
      ideas: t?.ideas.length ?? 0,
      standing: t ? t.waiting.length + t.links.filter((l) => l.kind === 'live').length : 0,
    }
  }, [id, workspace, handle, lead, agentRef])
  return { contents: data ?? NOTHING, reload }
}
