// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'

import type { MemberTreeOut } from '@/api/workspaces'
import { makeMe } from '@/testing/factories'
import type * as WorkspacesApi from '@/api/workspaces'
import { partial } from '@/testing/partial'

const getMemberTree = vi.fn<typeof WorkspacesApi.getMemberTree>()
const addTreeMember = vi.fn<typeof WorkspacesApi.addTreeMember>()
const setMemberRole = vi.fn<typeof WorkspacesApi.setMemberRole>()
const removeMember = vi.fn<typeof WorkspacesApi.removeMember>()

vi.mock(import('@/api/workspaces'), () => ({
  getMemberTree,
  addTreeMember,
  setMemberRole,
  removeMember,
}))


const { WorkspaceMemberTreePage } = await import('./WorkspaceMemberTreePage')
const { renderApp } = await import('@/testing/render')

function tree(): MemberTreeOut {
  return {
    root: 'org',
    workspaces: [
      { slug: 'org', display_name: 'Org', parent: null, depth: 0, my_role: 'owner', can_manage: true },
      { slug: 'connect', display_name: 'Connect', parent: 'org', depth: 1, my_role: 'owner', can_manage: true },
    ],
    people: [
      {
        user_id: 1,
        email: 'owner@dimagi.com',
        cells: {
          org: { role: 'owner', inherited: false, inherited_from: null },
          connect: { role: 'owner', inherited: true, inherited_from: 'org' },
        },
      },
      {
        user_id: 2,
        email: 'wvink@dimagi.com',
        cells: { org: { role: 'editor', inherited: false, inherited_from: null } },
      },
      {
        user_id: 3,
        email: 'sam@dimagi.com',
        cells: {
          org: { role: 'editor', inherited: false, inherited_from: null },
          connect: { role: 'viewer', inherited: false, inherited_from: null },
        },
      },
    ],
  }
}

function renderPage() {
  return renderApp(
    <Routes>
      <Route path="/w/:workspace/settings/member-tree" element={<WorkspaceMemberTreePage />} />
      <Route path="/" element={<div>HOME</div>} />
    </Routes>,
    {
      at: '/w/org/settings/member-tree',
      me: makeMe({ email: 'owner@dimagi.com', name: 'O' }),
      workspaces: [], active: 'org',
    },
  )
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('WorkspaceMemberTreePage', () => {
  it('renders a matrix of people by workspace, inherited cells read-only', async () => {
    getMemberTree.mockResolvedValue(tree())
    renderPage()

    expect(await screen.findByText('wvink@dimagi.com')).toBeTruthy()
    expect(screen.getByText('Connect')).toBeTruthy()
    expect(screen.getByText('inherited from Org')).toBeTruthy()
    // The inherited cell is not a control.
    expect(screen.queryByLabelText('owner@dimagi.com in Connect')).toBeNull()
    // The gap is an empty select.
    const gap = screen.getByLabelText('wvink@dimagi.com in Connect') as HTMLSelectElement
    expect(gap.value).toBe('')
  })

  it('picking a role on an empty cell adds them to that workspace', async () => {
    getMemberTree.mockResolvedValue(tree())
    addTreeMember.mockResolvedValue(partial({}))
    renderPage()

    fireEvent.change(await screen.findByLabelText('wvink@dimagi.com in Connect'), { target: { value: 'editor' } })

    await waitFor(() => expect(addTreeMember).toHaveBeenCalledWith('connect', 2, 'editor'))
    expect(setMemberRole).not.toHaveBeenCalled()
    await waitFor(() => expect(getMemberTree).toHaveBeenCalledTimes(2))
  })

  it('changing a held role patches it, and a failure shows on the cell', async () => {
    getMemberTree.mockResolvedValue(tree())
    setMemberRole.mockRejectedValue(new Error('cannot demote the last owner'))
    renderPage()

    fireEvent.change(await screen.findByLabelText('sam@dimagi.com in Connect'), {
      target: { value: 'editor' },
    })

    await waitFor(() => expect(setMemberRole).toHaveBeenCalledWith('connect', 3, 'editor'))
    expect((await screen.findByRole('alert')).textContent).toContain('last owner')
  })

  it('only show gaps hides people who are everywhere', async () => {
    getMemberTree.mockResolvedValue(tree())
    renderPage()
    await screen.findByText('wvink@dimagi.com')

    fireEvent.click(screen.getByLabelText(/Only show gaps/))

    expect(screen.getByText('wvink@dimagi.com')).toBeTruthy()
    expect(screen.queryByText('owner@dimagi.com')).toBeNull()
    expect(screen.queryByText('sam@dimagi.com')).toBeNull()
  })
})
