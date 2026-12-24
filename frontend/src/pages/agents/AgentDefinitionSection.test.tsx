// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { enabled } from '@/testing/interact'
import { Outlet, Route, Routes } from 'react-router-dom'
import { renderWithRouter } from '@/testing/render'

// The rules are the server's (apps/agent_definitions/tests); pinned here is that the page
// offers Publish and Roll back only when the server says the viewer may, and that each
// button calls its route.
vi.mock(import('@/api/agentDefinitions'), () => ({
  getDefinition: vi.fn<typeof AgentDefinitionsApi.getDefinition>(),
  listRevisions: vi.fn<typeof AgentDefinitionsApi.listRevisions>(),
  getRevision: vi.fn<typeof AgentDefinitionsApi.getRevision>(),
  getRevisionDiff: vi.fn<typeof AgentDefinitionsApi.getRevisionDiff>(),
  getRevisionFile: vi.fn<typeof AgentDefinitionsApi.getRevisionFile>(),
  publishRevision: vi.fn<typeof AgentDefinitionsApi.publishRevision>(),
  discardRevision: vi.fn<typeof AgentDefinitionsApi.discardRevision>(),
  rollbackTo: vi.fn<typeof AgentDefinitionsApi.rollbackTo>(),
}))

import { ApiError } from '@/api/problem'
import * as api from '@/api/agentDefinitions'
import { AgentDefinitionSection } from './AgentDefinitionSection'
import type * as AgentDefinitionsApi from '@/api/agentDefinitions'

const m = api as unknown as Record<string, ReturnType<typeof vi.fn>>
const SHA = 'b'.repeat(64)

function rev(number: number, status: string, extra: Record<string, unknown> = {}) {
  return { number, status, branch: 'draft', pushed: false, root_sha256: SHA, message: `r${number}`, parent: number > 1 ? number - 1 : null,
    author: { email: 'olive@dimagi.com', by_agent: false, turn_id: null }, files: 2, size: 10,
    created_at: '2026-11-21T00:00:00Z', published_at: null, published_by: null, approval_id: null, ...extra }
}

function setup(canPublish: boolean, revisions?: ReturnType<typeof rev>[], drafts = [rev(3, 'draft')]) {
  m.getDefinition.mockResolvedValue({ source: 'stored', live: rev(2, 'published'),
    draft: drafts[0], drafts,
    policy: { max_files: 200, max_file_bytes: 1, max_tree_bytes: 1, editable: [], generated: [] },
    can_draft: true, can_publish: canPublish })
  m.listRevisions.mockResolvedValue(revisions ?? [rev(3, 'draft'), rev(2, 'published'), rev(1, 'superseded')])
  m.getRevision.mockResolvedValue({ ...rev(3, 'draft'), tree: { 'persona.md': { sha256: SHA, size: 3, executable: false } } })
  m.getRevisionDiff.mockResolvedValue({ revision: 3, against: 2, files: [
    { path: 'persona.md', status: 'modified', diff: '-old\n+new\n', truncated: false }] })
  m.getRevisionFile.mockResolvedValue('new\n')
  m.publishRevision.mockResolvedValue(rev(3, 'published'))
  m.rollbackTo.mockResolvedValue(rev(4, 'published'))
  const agent = { slug: 'scout', name: 'Scout', workspace: 'scouts' }
  return renderWithRouter(
    <Routes>
      <Route path="/w/:workspace/agents/:slug" element={<Outlet context={{ agent }} />}>
        <Route path="definition" element={<AgentDefinitionSection />} />
      </Route>
    </Routes>,
    { at: '/w/scouts/agents/scout/definition' },
  )
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('AgentDefinitionSection', () => {
  it('shows the draft diff and the files, and publishes for an admin', async () => {
    setup(true)
    await waitFor(() => expect(screen.getByTestId('definition-draft-diff').textContent).toContain('persona.md'))
    fireEvent.click(await screen.findByRole('button', { name: 'persona.md' }))
    await waitFor(() => expect(screen.getByTestId('definition-file-text').textContent).toBe('new\n'))
    fireEvent.click(screen.getByRole('button', { name: 'Publish' }))
    await waitFor(() => expect(m.publishRevision).toHaveBeenCalledWith('scout', 3))
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    fireEvent.click(await enabled(screen.getByRole('button', { name: 'Roll back to this' })))
    await waitFor(() => expect(m.rollbackTo).toHaveBeenCalledWith('scout', 1))
  })

  it('lists every open draft, each with its own Publish', async () => {
    setup(true, undefined, [rev(4, 'draft', { branch: 'count' }), rev(3, 'draft')])
    const row = await screen.findByTestId('definition-draft-count')
    expect(screen.getByTestId('definition-draft-draft').textContent).toContain('Revision 3')
    fireEvent.click(within(row).getByRole('button', { name: 'Publish' }))
    await waitFor(() => expect(m.publishRevision).toHaveBeenCalledWith('scout', 4))
  })

  it('says a draft is being tested, or why it did not pass, and offers to go without', async () => {
    setup(true, undefined, [
      rev(4, 'draft', { branch: 'a', check: { status: 'running', turn_id: 't', note: '' } }),
      rev(3, 'draft', { branch: 'b', check: { status: 'failed', turn_id: 't', note: 'assert 1 == 2' } })])
    expect((await screen.findByTestId('definition-draft-a')).parentElement?.textContent).toContain('goes live when they pass')
    const failed = screen.getByTestId('definition-draft-b')
    expect(failed.parentElement?.textContent).toContain('assert 1 == 2')
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    fireEvent.click(within(failed).getByRole('button', { name: 'Publish without tests' }))
    await waitFor(() => expect(m.publishRevision).toHaveBeenCalledWith('scout', 3, true))
  })

  it('offers to go without tests when no runner can run them', async () => {
    setup(true)
    m.publishRevision.mockRejectedValueOnce(new ApiError(409, 'no runner can run them', { error: 'no_checker' }))
    expect(await screen.findByRole('button', { name: 'Publish' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Publish without tests' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Publish' }))
    expect(await screen.findByRole('button', { name: 'Publish without tests' })).toBeTruthy()
  })

  it('names the agent that published a revision as its person', async () => {
    setup(true, [rev(2, 'published', {
      published_by: 'olive@dimagi.com',
      acted_by: { agent: 'ace', person: 'olive@dimagi.com', act_as_grant: 'g1' } }), rev(1, 'superseded')])
    await waitFor(() => expect(screen.getByTestId('definition-acted-by').textContent)
      .toBe('ace as olive@dimagi.com'))
  })

  it('names the admin agent that published a revision as itself', async () => {
    setup(true, [rev(2, 'published', { published_by: 'ace (agent)', published_by_agent: 'ace' }),
      rev(1, 'superseded')])
    await waitFor(() => expect(screen.getByTestId('definition-published-by-agent').textContent)
      .toBe('published by ace (agent)'))
  })

  it('offers no Publish or Roll back to someone who may only draft', async () => {
    setup(false)
    await screen.findByTestId('definition-revisions')
    await waitFor(() => expect(screen.getByRole('button', { name: 'Discard' })).toBeTruthy())
    expect(screen.queryByRole('button', { name: 'Publish' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Roll back to this' })).toBeNull()
  })
})
