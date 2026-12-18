// @vitest-environment jsdom
import { cleanup, screen } from '@testing-library/react'
import { useParams } from 'react-router-dom'
import { afterEach, expect, it } from 'vitest'
import { useAuth } from '@/auth/AuthProvider'
import { useActiveWorkspace, useWorkspaceRole } from '@/workspace/WorkspaceProvider'
import { makeMe, makeWorkspace } from './factories'
import { renderApp, renderWithRouter } from './render'

afterEach(cleanup)

function Probe() {
  const { slug } = useParams()
  const auth = useAuth()
  const active = useActiveWorkspace()
  const role = useWorkspaceRole(active)
  return <p data-testid="probe">{[slug ?? '-', auth.user?.email ?? auth.status, active ?? '-', role ?? '-'].join(' ')}</p>
}

it('mounts the page under its route, as the signed-in person, in their workspaces', () => {
  renderApp(<Probe />, {
    at: '/w/connect/agents/hal', path: '/w/:workspace/agents/:slug',
    me: makeMe({ email: 'ed@dimagi.com' }),
    workspaces: [makeWorkspace({ slug: 'connect', role: 'member' })],
  })
  expect(screen.getByTestId('probe').textContent).toBe('hal ed@dimagi.com connect member')
})

it('defaults to a signed-in person and no workspaces, and renders an anonymous visitor on request', () => {
  renderApp(<Probe />)
  expect(screen.getByTestId('probe').textContent).toBe('- jj@dimagi.com - -')
  cleanup()
  renderApp(<Probe />, { me: null })
  expect(screen.getByTestId('probe').textContent).toBe('- anonymous - -')
})

it('renderWithRouter mounts under the route with no person or workspace provider', () => {
  function RouterProbe() {
    const { slug } = useParams()
    return <p data-testid="router-probe">{[slug ?? '-', useAuth().status].join(' ')}</p>
  }
  renderWithRouter(<RouterProbe />, { at: '/w/connect/agents/hal', path: '/w/:workspace/agents/:slug' })
  expect(screen.getByTestId('router-probe').textContent).toBe('hal loading')
})
