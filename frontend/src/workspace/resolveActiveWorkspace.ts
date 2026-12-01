// Pure workspace-selection logic, extracted so it can be unit-tested without a
// React renderer (jsdom + @testing-library/react ARE installed and used by
// other test files — this stays a plain function because it doesn't need
// one, not because a renderer is unavailable).

export interface WorkspaceLike {
  slug: string
  parent?: string | null
}

/**
 * Pick the active workspace slug given the URL's :workspace segment (if any),
 * the workspace the caller last chose (remembered across root pages and
 * reloads), and the caller's memberships. Preference order:
 *   1. `urlSlug` when it names a workspace the user belongs to,
 *   2. `remembered` when it still names one,
 *   3. the first workspace at the top of the caller's tree (one whose parent
 *      they are not in): the organisation, not one of its divisions,
 *   4. null (no memberships yet).
 * An `urlSlug` that isn't a membership is ignored (the caller 404s / redirects).
 *
 * (2) keeps a root page (/supervisor, /sessions), whose URL carries no
 * workspace, on the workspace the person last picked rather than their first
 * membership.
 */
export function resolveActiveWorkspace(
  workspaces: WorkspaceLike[],
  urlSlug: string | null,
  remembered: string | null = null,
): string | null {
  if (urlSlug && workspaces.some((w) => w.slug === urlSlug)) return urlSlug
  if (remembered && workspaces.some((w) => w.slug === remembered)) return remembered
  // Not `workspaces[0]`: the server's order can put a division before its
  // organisation, and the default is the organisation.
  const slugs = new Set(workspaces.map((w) => w.slug))
  const root = workspaces.find((w) => !w.parent || !slugs.has(w.parent))
  return (root ?? workspaces[0])?.slug ?? null
}
