// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

import type { RunnerFleetTreeOut } from '@/api/runnerFleetTrees'

const getRunnerFleetTree = vi.fn<(id: string) => Promise<RunnerFleetTreeOut>>()
const approveRunnerFleetTree = vi.fn<(id: string) => Promise<RunnerFleetTreeOut>>()
const approveRunnerFleetTreeRsaKey = vi.fn<(id: string) => Promise<RunnerFleetTreeOut>>()

vi.mock('@/api/runnerFleetTrees', () => ({ getRunnerFleetTree, approveRunnerFleetTree, approveRunnerFleetTreeRsaKey }))

const { RunnerFleetTreeApprovePage } = await import('./RunnerFleetTreeApprovePage')

const ID = '7d1e2f3a-4b5c-4d6e-8f70-81a2b3c4d5e6'

function tree(over: Partial<RunnerFleetTreeOut> = {}): RunnerFleetTreeOut {
  return {
    id: ID,
    fleet_id: '0b4f7f8e-1c2d-4e5f-8a9b-0c1d2e3f4a5b',
    fleet_name: 'shared', name: 'org-fleet-1',
    workspace: 'marshellis',
    status: 'pending',
    fleet_owner_email: 'jj@dimagi.com',
    role_arn: 'arn:aws:iam::123456789012:role/canopy-fleet-shared',
    region: 'us-east-1',
    group_name: 'canopy-fleet-shared',
    member_turns: 10,
    has_ecdh_key: true,
    has_rsa_key: false,
    rsa_fingerprint: '',
    rsa_waiting: false,
    owner_email: '',
    approved_at: null,
    held_since: null,
    held_until: null,
    held_reason: '',
    credential_set_id: null,
    credential_vault_id: null,
    approve_url: `https://canopy.dimagi.com/w/marshellis/runner-fleet-trees/${ID}`,
    created_at: '2026-12-02T10:00:00Z',
    members: [],
    ...over,
  }
}

function renderPage() {
  return render(
    <MemoryRouter initialEntries={[`/w/marshellis/runner-fleet-trees/${ID}`]}>
      <Routes>
        <Route path="/w/:workspace/runner-fleet-trees/:treeId" element={<RunnerFleetTreeApprovePage />} />
      </Routes>
    </MemoryRouter>,
  )
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('RunnerFleetTreeApprovePage', () => {
  it('says whose machines they are before asking for the approval', async () => {
    getRunnerFleetTree.mockResolvedValue(tree())
    renderPage()
    expect(await screen.findByText('shared')).toBeTruthy()
    expect(screen.getByTestId('fleet-tree-operator').textContent).toBe('jj@dimagi.com')
    expect(screen.getByTestId('fleet-tree-consent').textContent).toContain('whoever runs them can reach')
    expect(getRunnerFleetTree).toHaveBeenCalledWith(ID)
  })

  it('shows no RSA key when the tree has none', async () => {
    getRunnerFleetTree.mockResolvedValue(tree({ status: 'active' }))
    renderPage()
    expect(await screen.findByText('shared')).toBeTruthy()
    expect(screen.queryByTestId('fleet-tree-rsa')).toBeNull()
    expect(screen.queryByTestId('fleet-tree-rsa-waiting')).toBeNull()
  })

  it('approves an RSA key added to an approved tree, showing its fingerprint first', async () => {
    const fp = 'ABCD EFGH IJKL MNOP QRST UVWX YZ12 3456'
    getRunnerFleetTree.mockResolvedValue(tree({ status: 'active', has_rsa_key: true, rsa_fingerprint: fp, rsa_waiting: true }))
    approveRunnerFleetTreeRsaKey.mockResolvedValue(tree({ status: 'active', has_rsa_key: true, rsa_fingerprint: fp }))
    renderPage()
    expect((await screen.findByTestId('fleet-tree-rsa')).textContent).toBe(fp)
    fireEvent.click(screen.getByRole('button', { name: 'Approve its RSA key' }))
    await waitFor(() => expect(approveRunnerFleetTreeRsaKey).toHaveBeenCalledWith(ID))
    await waitFor(() => expect(screen.queryByTestId('fleet-tree-rsa-waiting')).toBeNull())
    expect(approveRunnerFleetTree).not.toHaveBeenCalled()
  })

  it('approves with one button and then says so', async () => {
    getRunnerFleetTree.mockResolvedValue(tree())
    approveRunnerFleetTree.mockResolvedValue(tree({ status: 'active', owner_email: 'mo@example.org' }))
    renderPage()
    fireEvent.click(await screen.findByRole('button', { name: 'Approve' }))
    await waitFor(() => expect(approveRunnerFleetTree).toHaveBeenCalledWith(ID))
    expect(await screen.findByRole('status')).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull()
  })

  it('says when the tree is held, why, and until when', async () => {
    getRunnerFleetTree.mockResolvedValue(
      tree({
        status: 'active',
        owner_email: 'mo@example.org',
        held_since: '2026-12-02T10:00:00Z',
        held_until: '2026-12-03T10:00:00Z',
        held_reason: 'its owner is no longer an admin of marshellis',
      }),
    )
    renderPage()
    const held = await screen.findByTestId('fleet-tree-held')
    expect(held.textContent).toContain('its owner is no longer an admin of marshellis')
    expect(held.textContent).toContain(new Date('2026-12-03T10:00:00Z').toLocaleString())
  })
})
