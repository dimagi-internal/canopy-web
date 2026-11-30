import { useWorkspaceList } from './WorkspaceProvider'
import { operates } from '../lib/workspaceRoles'

/**
 * Does the viewer run canopy (`operates`: admin and up) in `slug` — or, called
 * with no slug, in ANY of their workspaces (the cross-workspace pages: Home,
 * /activity, the supervisor's Sessions)? Returns a function so a list spanning
 * workspaces asks per row. A display hint only: the server gates.
 *
 * Outside a provider nobody operates anything: the member view is the safe
 * default, since it hides machinery rather than offering a control that 403s.
 * Its own module, so a test can stub just this.
 */
export function useOperatorCheck(): (slug?: string | null) => boolean {
  const workspaces = useWorkspaceList()
  return (slug) =>
    slug ? operates(workspaces.find((w) => w.slug === slug)?.role) : workspaces.some((w) => operates(w.role))
}
