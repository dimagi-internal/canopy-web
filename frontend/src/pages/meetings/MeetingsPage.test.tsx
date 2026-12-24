// @vitest-environment jsdom
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'
import { renderWithRouter } from '@/testing/render'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

const list = vi.fn<typeof MeetingsApi.listMeetings>()
const create = vi.fn<typeof MeetingsApi.createMeeting>()
vi.mock(import('@/api/meetings'), async (original) => ({
  ...(await original()),
  listMeetings: (...a) => list(...a),
  createMeeting: (...a) => create(...a),
}))
vi.mock(import('@/api/work'), () => ({
  listProjects: () => Promise.resolve(partial<Project[]>([{ workspace: 'connect', handle: 'weekly', name: 'Weekly' }])),
}))
vi.mock(import('@/api/agents'), () => ({
  listMyAgents: () => Promise.resolve(partial<Awaited<ReturnType<typeof AgentsApi.listMyAgents>>>({ items: [{ slug: 'hal', name: 'Hal' }] })),
}))

import { linkOnly, linkSource } from '@/api/meetings'
import MeetingsPage from './MeetingsPage'
import type * as MeetingsApi from '@/api/meetings'
import type { Project } from '@/api/work'
import type * as AgentsApi from '@/api/agents'
import { partial } from '@/testing/partial'

const ROW = {
  id: 'm1', workspace: 'connect', title: 'Weekly sync', started_at: null, created_at: '2026-11-04T10:00:00Z',
  owner: 'Ana', is_mine: true, attendees: [], project: null, has: ['transcript:pasted'], snippet: 'we should ship',
}

function page() {
  return renderWithRouter(
    <Routes>
      <Route path="/w/:workspace/meetings" element={<MeetingsPage />} />
      <Route path="/w/:workspace/meetings/:id" element={<p>opened</p>} />
    </Routes>,
    { at: '/w/connect/meetings' },
  )
}

beforeEach(() => {
  list.mockResolvedValue({ meetings: [ROW], has_more: false })
  create.mockResolvedValue(partial({ id: 'm2' }))
})
afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('MeetingsPage', () => {
  it('says a meeting with no project is yours alone, and shows why a search matched', async () => {
    page()
    expect(await screen.findByText('Weekly sync')).toBeTruthy()
    expect(screen.getByText(/Just you/)).toBeTruthy()
    expect(screen.getByText('we should ship')).toBeTruthy()
  })

  it('searches with what was typed', async () => {
    page()
    await screen.findByText('Weekly sync')
    fireEvent.change(screen.getByLabelText('Search meetings'), { target: { value: 'budget' } })
    fireEvent.keyDown(screen.getByLabelText('Search meetings'), { key: 'Enter' })
    await waitFor(() => expect(list).toHaveBeenLastCalledWith({ workspace: 'connect', q: 'budget' }))
  })

  it('treats pasted text as the notes and a lone link as a pointer', async () => {
    expect(linkOnly(' https://docs.google.com/document/d/1/edit ')).toBe('https://docs.google.com/document/d/1/edit')
    expect(linkOnly('see https://x.org')).toBeNull()
    expect(linkSource('https://docs.google.com/document/d/1/edit')).toBe('google_doc')
    expect(linkSource('https://evil.example/docs.google.com')).toBe('link')
    expect(linkSource('https://docs.google.com.evil.example/x')).toBe('link')
    page()
    await screen.findByText('Weekly sync')
    fireEvent.click(screen.getByRole('button', { name: 'Add a meeting' }))
    fireEvent.change(screen.getByPlaceholderText(/Paste the text/), {
      target: { value: 'https://docs.google.com/document/d/1/edit' },
    })
    expect(screen.getByText(/Your agent will read this link/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(create).toHaveBeenCalled())
    expect(create.mock.calls[0][0]).toMatchObject({
      workspace: 'connect',
      project: '',
      follow_up: false,
      artifact: { source: 'google_doc', source_url: 'https://docs.google.com/document/d/1/edit' },
    })
    expect(await screen.findByText('opened')).toBeTruthy()
  })

  it('asks for help only when an agent is chosen, and offers the projects as who can see it', async () => {
    page()
    await screen.findByText('Weekly sync')
    fireEvent.click(screen.getByRole('button', { name: 'Add a meeting' }))
    await screen.findByText('Hal')
    expect(screen.getByText('Everyone on Weekly')).toBeTruthy()
    fireEvent.change(screen.getByPlaceholderText(/Paste the text/), { target: { value: 'we talked' } })
    fireEvent.change(screen.getByLabelText('Agent to help'), { target: { value: 'hal' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save and get help' }))
    await waitFor(() => expect(create).toHaveBeenCalled())
    expect(create.mock.calls[0][0]).toMatchObject({ agent: 'hal', follow_up: true, artifact: { text: 'we talked', source: 'pasted' } })
  })
})
