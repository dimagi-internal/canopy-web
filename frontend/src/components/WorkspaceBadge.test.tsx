// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, screen } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'
import { makeWorkspace } from '@/testing/factories'
import { renderApp } from '@/testing/render'
import { WorkspaceBadge } from './WorkspaceBadge'

afterEach(cleanup)

function onPage(path: string, row: string | null) {
  renderApp(
    <Routes>
      <Route path="/w/:workspace/agents" element={<WorkspaceBadge workspace={row} />} />
      <Route path="/supervisor" element={<WorkspaceBadge workspace={row} />} />
    </Routes>,
    { at: path, workspaces: [makeWorkspace({ slug: 'connect', display_name: 'Connect' })], active: null },
  )
}

describe('WorkspaceBadge', () => {
  it('marks a row from a workspace below the page workspace, by its name', () => {
    onPage('/w/dimagi/agents', 'connect')
    expect(screen.getByTestId('workspace-badge').textContent).toBe('Connect')
  })

  it('falls back to the slug for a workspace the list does not name', () => {
    onPage('/w/dimagi/agents', 'operations')
    expect(screen.getByTestId('workspace-badge').textContent).toBe('operations')
  })

  it("stays out of the way for the page's own rows", () => {
    onPage('/w/dimagi/agents', 'dimagi')
    expect(screen.queryByTestId('workspace-badge')).toBeNull()
  })

  it('shows nothing when the page or the row has no workspace', () => {
    onPage('/supervisor', 'connect')
    expect(screen.queryByTestId('workspace-badge')).toBeNull()
    cleanup()
    onPage('/w/dimagi/agents', null)
    expect(screen.queryByTestId('workspace-badge')).toBeNull()
  })
})
