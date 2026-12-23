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
  it('says only a person publishes, to someone who cannot change it', async () => {
    m.getProjectFiles.mockResolvedValue(files({ person_publishes_set: true }))
    render(<ProjectFiles workspace="dimagi" handle="intacct" />)
    await screen.findByTestId('project-files-draft')
    expect(screen.getByText('Only a person publishes these files.')).toBeTruthy()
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

describe('ProjectFiles: a specialty', () => {
  it('says its lead agent or its people publish', async () => {
    m.getProjectFiles.mockResolvedValue(files({ person_publishes: false }))
    render(<ProjectFiles workspace="dimagi" handle="programmer" specialty />)
    expect(await screen.findByText('Waiting for its lead agent or one of its people to publish it.')).toBeTruthy()
    expect(screen.getByText('Its lead agent or its people publish these files.')).toBeTruthy()
  })

  it('shows the guide and each skill as text, with how often each was loaded', async () => {
    m.getProjectFiles.mockResolvedValue(files({
      draft: null,
      live: { ...REV, status: 'published', files: [{ path: 'README.md', size: 9, sha256: 'a' }, { path: 'skills/review/SKILL.md', size: 9, sha256: 'b' }] },
      skills: [{ name: 'review', description: 'Review a change', files: [] }, { name: 'testing', description: 'Test it', files: [] }],
      use: { days: 30, opened: 6, loaded: 1, skills: { review: 1 }, agents: [{ slug: 'hal', opened: 6, loaded: 1 }, { slug: 'eva', opened: 0, loaded: 0 }] },
    }))
    m.getProjectFile.mockImplementation((_w: string, _h: string, path: string) =>
      Promise.resolve(path === 'README.md' ? '# Programmer\n\nStart with the **failing test**.\n' : '---\nname: review\n---\n# Reviewing\n\nRead the\ndiff.\n'))
    render(<ProjectFiles workspace="dimagi" handle="programmer" specialty />)
    expect((await screen.findByText('failing test')).tagName).toBe('STRONG')
    expect(screen.getByTestId('specialty-guide').textContent).not.toContain('# Programmer')
    expect(screen.getByTestId('specialty-use').textContent).toBe(
      'In the last 30 days the guide was opened 6 times and a skill was loaded once. Not opened by eva.')
    const list = screen.getByTestId('specialty-skills')
    expect(list.textContent).toContain('review · loaded once')
    expect(list.textContent).toContain('testing · not loaded yet')
    expect(m.getProjectFile).toHaveBeenCalledTimes(1) // a skill is read when it is opened
    const review = list.querySelector('details') as HTMLDetailsElement
    review.open = true
    fireEvent(review, new Event('toggle'))
    expect(await screen.findByText('Read the diff.')).toBeTruthy()
    expect(list.textContent).not.toContain('name: review')
    expect(list.querySelector('br')).toBeNull() // a file's wrapped lines are one paragraph
  })

  it('says so when agents open the guide and load nothing', async () => {
    m.getProjectFiles.mockResolvedValue(files({
      draft: null, live: { ...REV, status: 'published' },
      use: { days: 30, opened: 6, loaded: 0, skills: {}, agents: [{ slug: 'hal', opened: 6, loaded: 0 }] },
    }))
    render(<ProjectFiles workspace="dimagi" handle="programmer" specialty />)
    expect((await screen.findByTestId('specialty-use')).textContent).toContain('skip its skills')
  })
})
