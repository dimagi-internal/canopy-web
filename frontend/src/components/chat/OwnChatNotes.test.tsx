// @vitest-environment jsdom
import { cleanup, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type * as ChatApi from '@/api/chat'
import { renderWithRouter } from '@/testing/render'
import { OwnChatNotes } from './OwnChatNotes'

const api = vi.hoisted(() => ({ listOwnChatNotes: vi.fn<typeof ChatApi.listOwnChatNotes>() }))
vi.mock(import('@/api/chat'), async (real) => ({ ...(await real()), ...api }))

const note = {
  id: 1, text: 'the server is free', written_at: '2026-12-29T10:00:00Z', passed_on_at: '2026-12-29T10:05:00Z',
  shown_at: null, state: 'waiting' as const, from_session_id: 's2',
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('OwnChatNotes', () => {
  it('shows a note you passed on as the agent’s, not read yet, with the chat it came from', async () => {
    api.listOwnChatNotes.mockResolvedValue({ notes: [note], schedule_results: [], waiting_for_you: [] })
    renderWithRouter(<OwnChatNotes sessionId="s1" agent="Hal" />, { at: '/ide/s1' })
    const box = await screen.findByTestId('own-chat-notes')
    expect(box.textContent).toContain('A note from Hal’s other chats with you, passed on by you')
    expect(box.textContent).toContain('Written by Hal')
    expect(box.textContent).toContain('the server is free')
    expect(box.textContent).toContain('not read by the agent yet')
    expect(box.textContent).not.toContain('utomatic')
    expect(box.hasAttribute('open')).toBe(true)
    expect(screen.getByRole('link').getAttribute('href')).toBe('/ide/s2')
  })

  it('folds away once the agent has them, and links no chat you may not open', async () => {
    api.listOwnChatNotes.mockResolvedValue({
      notes: [{ ...note, state: 'shown', from_session_id: null }], schedule_results: [], waiting_for_you: [],
    })
    renderWithRouter(<OwnChatNotes sessionId="s1" agent="Hal" />, { at: '/ide/s1' })
    const box = await screen.findByTestId('own-chat-notes')
    expect(box.hasAttribute('open')).toBe(false)
    expect(screen.queryByRole('link')).toBeNull()
  })

  it('shows a schedule’s result as automatic, with its name, and not as a note', async () => {
    api.listOwnChatNotes.mockResolvedValue({
      notes: [], waiting_for_you: [], schedule_results: [
        { id: 3, schedule_name: 'Backup check', text: 'all finished', posted_at: '2026-12-29T10:00:00Z', shown_at: null }],
    })
    renderWithRouter(<OwnChatNotes sessionId="s1" agent="Hal" />, { at: '/ide/s1' })
    const box = await screen.findByTestId('schedule-results')
    expect(box.textContent).toContain('An automatic result from schedules you set up in this chat')
    expect(box.textContent).toContain('Automatic · Backup check · posted by Hal')
    expect(box.textContent).toContain('all finished')
    expect(box.hasAttribute('open')).toBe(true)
    expect(screen.queryByTestId('own-chat-notes')).toBeNull()
  })

  it('links a note that waits for you to its approval, apart from the ones you passed on', async () => {
    api.listOwnChatNotes.mockResolvedValue({
      notes: [], schedule_results: [], waiting_for_you: [{ id: 2, written_at: note.written_at, approval_id: 41 }],
    })
    renderWithRouter(<OwnChatNotes sessionId="s1" agent="Hal" />, { at: '/ide/s1' })
    expect((await screen.findByTestId('own-chat-note-waiting')).textContent).toContain('hasn’t been given it')
    expect(screen.getByRole('link', { name: 'Read it and decide' }).getAttribute('href')).toBe('/approvals/41')
    expect(screen.queryByTestId('own-chat-notes')).toBeNull()
  })
})
