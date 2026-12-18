/**
 * Render a component the way the app does: inside a router, a signed-in person and their
 * workspaces, without mocking the providers.
 *
 * ```tsx
 * renderApp(<AgentPage />, { at: '/w/dimagi/agents/hal', path: '/w/:workspace/agents/:slug' })
 * renderApp(<Menu />, { me: makeMe({ email: 'ed@dimagi.com' }), workspaces: [makeWorkspace({ role: 'member' })] })
 * ```
 *
 * A component that needs only a router (links, `useParams`, `useNavigate`) and reads no person
 * or workspace renders with `renderWithRouter`: no auth context (hooks see the app's default,
 * `loading`), no workspace provider.
 *
 * ```tsx
 * renderWithRouter(<TeamPage />, { at: '/w/acme/team', path: '/w/:workspace/team' })
 * renderWithRouter(<Routes>…several routes…</Routes>, { at: '/w/acme/agents/hal/skills' })
 * ```
 */
import type { ReactElement, ReactNode } from 'react'
import { render, type RenderResult } from '@testing-library/react'
import { MemoryRouter, Route, Routes, type InitialEntry } from 'react-router-dom'
import type { MeOut } from '@/api/me'
import type { WorkspaceOut } from '@/api/workspaces'
import { AuthContext } from '@/auth/AuthProvider'
import { StaticWorkspaceProvider } from '@/workspace/WorkspaceProvider'
import { makeMe } from './factories'

export interface RouterOptions {
  /** The URL the router opens at (or a `{ pathname, search, state }` entry). Default `/`. */
  at?: InitialEntry
  /** A route pattern to mount `ui` under, so `useParams` reads `at` (`'/w/:workspace/agents/:slug'`). */
  path?: string
}

/** `ui` inside a memory router at `at`, mounted under `path` when given; pass it to `rerender`. */
export function withRouter(ui: ReactElement, opts: RouterOptions = {}): ReactElement {
  const { at = '/', path } = opts
  return (
    <MemoryRouter initialEntries={[at]}>
      {path ? <Routes><Route path={path} element={ui} /></Routes> : ui}
    </MemoryRouter>
  )
}

export function renderWithRouter(ui: ReactElement, opts: RouterOptions = {}): RenderResult {
  return render(withRouter(ui, opts))
}

export interface AppOptions extends RouterOptions {
  /** The signed-in person (default `makeMe()`); `null` renders an anonymous visitor. */
  me?: MeOut | null
  /** The caller's workspaces; omitted, no workspace provider is mounted (hooks see none). */
  workspaces?: WorkspaceOut[]
  /** The active workspace when `workspaces` is given (default: the first). */
  active?: string | null
  /** What the workspace provider's `refresh` does (a `vi.fn()` to assert on it). */
  refreshWorkspaces?: () => Promise<void>
}

/** `ui` wrapped in the app's providers; pass it to `rerender` to keep them. */
export function withApp(ui: ReactElement, opts: AppOptions = {}): ReactElement {
  const { at = '/', path, me, workspaces, active, refreshWorkspaces } = opts
  let tree: ReactNode = path ? <Routes><Route path={path} element={ui} /></Routes> : ui
  if (workspaces) {
    tree = (
      <StaticWorkspaceProvider workspaces={workspaces} active={active} refresh={refreshWorkspaces}>
        {tree}
      </StaticWorkspaceProvider>
    )
  }
  const user = me === undefined ? makeMe() : me
  return (
    <AuthContext.Provider value={user ? { status: 'authenticated', user } : { status: 'anonymous', user: null }}>
      <MemoryRouter initialEntries={[at]}>{tree}</MemoryRouter>
    </AuthContext.Provider>
  )
}

export function renderApp(ui: ReactElement, opts: AppOptions = {}): RenderResult {
  return render(withApp(ui, opts))
}
