// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

const m = vi.hoisted(() => ({
  getProjectFiles: vi.fn(),
  setProjectFilesPersonPublishes: vi.fn(),
  publishProjectFiles: vi.fn(),
  discardProjectFiles: vi.fn(),
  getProjectFile: vi.fn(),
}))
vi.mock('@/api/work', async (orig) => ({
  ...(await orig<typeof import('@/api/work')>()),
  ...m,
}))

import { ProjectFiles } from './ProjectFiles'

const REV = {
  number: 3, status: 'draft', message: 'filtered pull', root_sha256: 'r', commit: 'c', author: '',
  author_agent: 'hal', published_by: null, published_at: null, created_at: '2026-11-30T00:00:00Z',
  files: [], changes: [{ path: 'skills/intacct/intacct.py', change: 'modified' }],
}

function files(over: Record<string, unknown> = {}) {
  return {
    project: 'dimagi/intacct', live: null, draft: REV, skills: [], may_draft: true, may_publish: false,
    policy: ['skills/**'], person_publishes: true, person_publishes_set: null, may_set_person_publishes: false,
    ...over,
  }
}

beforeEach(() => vi.clearAllMocks())
afterEach(cleanup)

describe('ProjectFiles: who publishes', () => {
  it('says only a person publishes a shared project, and why, to someone who cannot change it', async () => {
    m.getProjectFiles.mockResolvedValue(files())
    render(<ProjectFiles workspace="dimagi" handle="intacct" />)
    await screen.findByTestId('project-files-draft')
    expect(screen.getByText('Only a person publishes these files.')).toBeTruthy()
    expect(screen.getByText(/shared with other workspaces/)).toBeTruthy()
    expect(screen.getByText(/Waiting for one of the project’s people to publish it/)).toBeTruthy()
  })

  it('lets a manager let its agents publish', async () => {
    m.getProjectFiles.mockResolvedValue(files({ may_set_person_publishes: true, may_publish: true }))
    m.setProjectFilesPersonPublishes.mockResolvedValue(files({ person_publishes: false, person_publishes_set: false }))
    render(<ProjectFiles workspace="dimagi" handle="intacct" />)
    const box = (await screen.findByLabelText('Only a person publishes these files')) as HTMLInputElement
    expect(box.checked).toBe(true)
    fireEvent.click(box)
    await waitFor(() => expect(m.setProjectFilesPersonPublishes).toHaveBeenCalledWith('dimagi', 'intacct', false))
  })
})
