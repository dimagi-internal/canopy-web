// What Canopy Brain knows about one project, read once for its page: whether it is learned from, and what was found
// that nobody has closed. A project it cannot be asked about (a personal one) has no learning, and no tab. A specialty
// is never read by itself: its tab lists the findings that name it or one of its skills, and is there once one does.
import { useMemo } from 'react'

import { getProjectLearning, listProjectFindings, type BrainOutput, type ProjectLearning } from '@/api/brain'
import type { ProjectDetail } from '@/api/work'
import { useLoad } from '@/hooks/useLoad'

export interface ProjectLearningState {
  /** Null until read, and where it cannot be. */
  setup: ProjectLearning | null
  /** Every finding still open or taken up, best first. */
  live: BrainOutput[]
  /** Those of them somebody has yet to take on or let go, and learning is sure enough of to ask. */
  open: BrainOutput[]
  /** Whether the page has a Learning tab. */
  offered: boolean
  loading: boolean
  error: string
  reload: () => void
}

/** Whether a finding is only words to read. */
export const isReading = (o: BrainOutput) => o.needs === 'read'
/** Whether learning is too unsure of it to ask anyone yet. */
export const isUnsure = (o: BrainOutput) => o.needs === 'wait'
const best = (a: BrainOutput, b: BrainOutput) => (b.rank ?? 0) - (a.rank ?? 0) || b.created_at.localeCompare(a.created_at)

export function useProjectLearning(detail: ProjectDetail | null, workspace: string, handle: string): ProjectLearningState {
  const lists = detail !== null && detail.visibility === 'workspace'
  const asks = lists && detail.kind !== 'specialty'
  const setup = useLoad(() => (asks ? getProjectLearning(workspace, handle) : Promise.resolve(null)), [asks, workspace, handle],
    { keepData: true })
  const found = useLoad(() => (lists ? listProjectFindings(workspace, handle, 'live') : Promise.resolve([])), [lists, workspace, handle],
    { keepData: true })
  const { data: is, error: setupError, loading: setupLoading, reload: reloadSetup } = setup
  const { data: rows, error: foundError, loading: foundLoading, reload: reloadFound } = found
  return useMemo(() => {
    const live = [...(rows ?? [])].sort(best)
    return {
      setup: is,
      live,
      open: live.filter((o) => (o.status || 'open') === 'open' && !isReading(o) && !isUnsure(o)),
      offered: lists && (live.length > 0 || Boolean(is && (is.can_manage || is.targets.length > 0))),
      loading: (setupLoading && !is) || (foundLoading && !rows),
      error: setupError?.message ?? foundError?.message ?? '',
      reload: () => {
        reloadSetup()
        reloadFound()
      },
    }
  }, [lists, is, rows, setupError, foundError, setupLoading, foundLoading, reloadSetup, reloadFound])
}
