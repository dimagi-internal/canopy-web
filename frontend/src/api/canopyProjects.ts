/**
 * Which of your repos canopy works in (GET/PUT /api/me/canopy-projects/).
 *
 * Part of your canopy account, read by every runner you own. A repo outside it is
 * plain Claude Code: canopy routes no repo turn to it, mirrors no session or
 * transcript from it, and keeps no usage from it. An agent's own repo is always
 * canopy's. Unset is nothing. See apps/harness/models.py::ProjectOptIn.
 */
import { apiV2 } from './client.v2'
import { unwrap } from './problem'

/** Normalized from the generated `ProjectOptInOut` (its nested readonly arrays do
 *  not survive an inferred return type — TS2719 under `tsc -b`). */
export type CanopyProjects = {
  everything: boolean
  projects: string[]
  available: string[]
  /** The workspaces you assigned each repo to (and the ones below them). */
  repo_workspaces: Record<string, string[]>
  /** Which GitHub repo each one is (`owner/name`): where a cloud machine fetches it. */
  repo_addresses: Record<string, string>
  /** Where a repo you have not assigned belongs: your boxes' home workspaces. */
  default_workspaces: Record<string, string[]>
  /** The workspaces you may assign a repo to. */
  workspaces: { slug: string; display_name: string }[]
}

function normalize(data: {
  everything?: boolean
  projects?: ReadonlyArray<string>
  available?: ReadonlyArray<string>
  repo_workspaces?: Record<string, ReadonlyArray<string>>
  repo_addresses?: Record<string, string>
  default_workspaces?: Record<string, ReadonlyArray<string>>
  workspaces?: ReadonlyArray<{ slug: string; display_name: string }>
}): CanopyProjects {
  const lists = (m?: Record<string, ReadonlyArray<string>>) =>
    Object.fromEntries(Object.entries(m ?? {}).map(([k, v]) => [k, [...v]]))
  return {
    everything: data.everything ?? false,
    projects: [...(data.projects ?? [])],
    available: [...(data.available ?? [])],
    repo_workspaces: lists(data.repo_workspaces),
    repo_addresses: { ...data.repo_addresses },
    default_workspaces: lists(data.default_workspaces),
    workspaces: (data.workspaces ?? []).map((w) => ({ ...w })),
  }
}

export async function getCanopyProjects(): Promise<CanopyProjects> {
  const res = await apiV2.GET('/api/me/canopy-projects/')
  const data = unwrap(res, 'could not load your canopy projects')
  return normalize(data as unknown as Parameters<typeof normalize>[0])
}

export async function setCanopyProjects(
  everything: boolean,
  projects: string[],
  repoWorkspaces: Record<string, string[]>,
  repoAddresses: Record<string, string>,
): Promise<CanopyProjects> {
  const res = await apiV2.PUT('/api/me/canopy-projects/', {
    body: { everything, projects, repo_workspaces: repoWorkspaces, repo_addresses: repoAddresses },
  })
  const data = unwrap(res, 'could not save your canopy projects')
  return normalize(data as unknown as Parameters<typeof normalize>[0])
}
