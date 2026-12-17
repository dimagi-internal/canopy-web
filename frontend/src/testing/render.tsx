/**
 * Render a component the way the app does: inside a router, a signed-in person and their
 * workspaces, without mocking the providers.
 *
 * ```tsx
 * renderApp(<AgentPage />, { at: '/w/dimagi/agents/hal', path: '/w/:workspace/agents/:slug' })
 * renderApp(<Menu />, { me: makeMe({ email: 'ed@dimagi.com' }), workspaces: [makeWorkspace({ role: 'member' })] })
 * ```
 */
import type { ReactElement, ReactNode } from 'react'
import { render, type RenderResult } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import type { MeOut } from '@/api/me'
import type { WorkspaceOut } from '@/api/workspaces'
import { AuthContext } from '@/auth/AuthProvider'
import { StaticWorkspaceProvider } from '@/workspace/WorkspaceProvider'
import { makeMe } from './factories'

export interface AppOptions {
  /** The URL the router opens at. Default `/`. */
  at?: string
  /** A route pattern to mount `ui` under, so `useParams` reads `at` (`'/w/:workspace/agents/:slug'`). */
  path?: string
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
