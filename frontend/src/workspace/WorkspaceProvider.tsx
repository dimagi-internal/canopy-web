// Workspace (tenant) context. The active workspace is driven by the URL's
// :workspace segment (source of truth); this provider fetches the caller's
// memberships so the header switcher can render and so a bare/legacy route can
// redirect to a sensible default. Off a tenant route, the workspace the caller
// last had in the URL stays active (remembered per browser), so leaving a
// tenant page for /supervisor or /sessions keeps the workspace they picked.
import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from 'react'
import { listWorkspaces, type WorkspaceOut } from '../api/workspaces'
import { listGuestWorkspaces, type GuestWorkspaceOut } from '../api/guests'
import { resolveActiveWorkspace } from './resolveActiveWorkspace'
import { registerTeams } from '../lib/teamPaths'

interface WorkspaceCtx {
  workspaces: WorkspaceOut[]
  /** Workspaces the caller is only a GUEST of: never in `workspaces`, never `active`.
   *  The shell shows a guest only the apps each one opens to them. */
  guestOf: GuestWorkspaceOut[]
  active: string | null
  loading: boolean
  // Re-fetch `workspaces` on demand. The list (incl. each membership's
  // `role`) is fetched once on mount and otherwise never invalidated — a
  // page that mutates the CALLER's own role in a workspace (e.g. an owner
  // demoting themselves on WorkspaceMembersPage) must call this afterward,
  // or every consumer of this context (header switcher, per-page
  // isOwner/role checks) keeps rendering the stale pre-mutation role until a
  // full reload, then gets surprised by a 403 on the very next owner-only
  // action it still thinks it can take.
  refresh: () => Promise<void>
  /** Make `slug` the workspace root pages stand in, as picking it on a tenant
   *  page does: Home's switcher filters Home and moves the menus with it. */
  remember: (slug: string) => void
}

const Ctx = createContext<WorkspaceCtx | null>(null)

// Per-browser convenience, so storage failing (private mode, blocked site data)
// only costs the memory, never the page.
const REMEMBERED_KEY = 'canopy:lastWorkspace'

function readRemembered(): string | null {
  try {
    return localStorage.getItem(REMEMBERED_KEY)
  } catch {
    return null
  }
}

function writeRemembered(slug: string): void {
  try {
    localStorage.setItem(REMEMBERED_KEY, slug)
  } catch {
    /* storage unavailable — the URL still drives tenant pages */
  }
}

export function WorkspaceProvider({
  urlSlug,
  children,
}: {
  urlSlug: string | null
  children: ReactNode
}) {
  const [workspaces, setWorkspaces] = useState<WorkspaceOut[]>([])
  const [guestOf, setGuestOf] = useState<GuestWorkspaceOut[]>([])
  const [loading, setLoading] = useState(true)
  // A team's pages show under its workspace (lib/teamPaths.ts): say which slugs are teams.
  useEffect(() => registerTeams(workspaces), [workspaces])

  const refresh = useCallback(async () => {
    const ws = await listWorkspaces()
    setWorkspaces(ws)
  }, [])

  useEffect(() => {
    let live = true
    listWorkspaces()
      .then((ws) => {
        if (live) setWorkspaces(ws)
      })
      .finally(() => {
        if (live) setLoading(false)
      })
    // Best-effort: a failure only means no guest apps in the header.
    listGuestWorkspaces()
      .then((g) => {
        if (live) setGuestOf(g)
      })
      .catch(() => {})
    return () => {
      live = false
    }
  }, [])

  // Bumped by `remember` so a choice made off a tenant page re-renders at once.
  const [, setRemembered] = useState(0)
  const remember = useCallback((slug: string) => {
    writeRemembered(slug)
    setRemembered((n) => n + 1)
  }, [])
  const active = resolveActiveWorkspace(workspaces, urlSlug, readRemembered())
  // Remember a workspace only once it is confirmed a membership — a bad slug in
  // a pasted URL must not become the default for every root page after it.
  useEffect(() => {
    if (urlSlug && workspaces.some((w) => w.slug === urlSlug)) writeRemembered(urlSlug)
  }, [urlSlug, workspaces])
  return <Ctx.Provider value={{ workspaces, guestOf, active, loading, refresh, remember }}>{children}</Ctx.Provider>
}

/** A fixed list of workspaces with no fetch behind it: what tests render pages inside
 *  (`src/testing/render.tsx`). `active` defaults to the first workspace. */
export function StaticWorkspaceProvider({
  workspaces,
  active,
  guestOf = [],
  refresh = async () => {},
  children,
}: {
  workspaces: WorkspaceOut[]
  active?: string | null
  guestOf?: GuestWorkspaceOut[]
  refresh?: () => Promise<void>
  children: ReactNode
}) {
  const value: WorkspaceCtx = {
    workspaces, guestOf, refresh, loading: false, remember: () => {},
    active: active === undefined ? (workspaces[0]?.slug ?? null) : active,
  }
  return <Ctx.Provider value={value}>{children}</Ctx.Provider>
}

/** The caller's role in `slug`, or null when it is unknown — outside a
 *  provider, still loading, or not a member. Display hints only. */
export function useWorkspaceRole(slug: string | null | undefined): string | null {
  const ctx = useContext(Ctx)
  if (!ctx || !slug) return null
  return ctx.workspaces.find((w) => w.slug === slug)?.role ?? null
}

/** The active workspace (the URL's on a tenant page), or null outside a
 *  provider. Display hints only — never a gate. */
export function useActiveWorkspace(): string | null {
  return useContext(Ctx)?.active ?? null
}

/** The workspace `slug` when the caller is only a guest there, else undefined. */
export function useGuestWorkspace(slug: string | null | undefined): GuestWorkspaceOut | undefined {
  const ctx = useContext(Ctx)
  if (!ctx || !slug) return undefined
  return ctx.guestOf.find((g) => g.slug === slug)
}

/** The caller's workspaces, or [] outside a provider or while loading. */
export function useWorkspaceList(): WorkspaceOut[] {
  return useContext(Ctx)?.workspaces ?? []
}

export function useWorkspace(): WorkspaceCtx {
  const ctx = useContext(Ctx)
  if (!ctx) throw new Error('useWorkspace must be used within WorkspaceProvider')
  return ctx
}
