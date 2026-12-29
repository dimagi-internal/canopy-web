// @vitest-environment jsdom
import { act, cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type * as ChatApi from '@/api/chat'
import type { ChatSessionDetail } from '@/api/chat'
import { partial } from '@/testing/partial'

/** A move to another machine, said in the chat page: waiting (and cancelled from here), or not made and why. */

let socketOpts: { onUnknownEvent?: (f: { event: string; data?: unknown }) => void } = {}
vi.mock('canopy-ui/chat', async (orig) => {
  const real = await orig<typeof import('canopy-ui/chat')>()
  return {
    ...real,
    ChatPanel: () => <div data-testid="chat-panel" />,
    useSessionSocket: (opts: typeof socketOpts) => {
      socketOpts = opts
      return {
        state: { messages: [], activity: 'idle', menu: null, participants: [], presence_user_ids: [],
                 current_user_id: 1, active_draft: null },
        connected: true, awaitingReply: false, sendChat: vi.fn(), stopChat: vi.fn(),
        unqueueChat: vi.fn(), updateDraft: vi.fn(), takeOverDraft: vi.fn(), discardDraft: vi.fn(),
        prependMessages: vi.fn(), noteLocalSend: vi.fn(), typingVisibility: 'live',
        setTypingVisibility: vi.fn(),
      }
    },
  }
})

const SESSION = partial<ChatSessionDetail>({
  id: 's1', sensitive: false, you_are_in_it: true, my_role: 'owner', sealed_key: null,
  agent_slug: 'labsdata', title: '', workspace: 'w1', created_by: 'jj@dimagi.com',
  started_by_name: 'Jonathan Jackson', your_join_request: '',
})
const WAITING = { state: 'waiting' as const, text: 'This conversation moves to cloud-1 when this answer is finished.',
                  request_id: 'r1', can_cancel: true }
const STOPPED = { state: 'not_moved' as const, text: 'This conversation was not moved to cloud-1: cancelled by Jo.',
                  request_id: 'r1', can_cancel: false }

const getSession = vi.fn<typeof ChatApi.getSession>()
const cancelMove = vi.fn<typeof ChatApi.cancelMove>()
vi.mock(import('@/api/chat'), async (orig) => {
  const real = await orig()
  return {
    ...real,
    getSession: (...a) => getSession(...a),
    cancelMove: (...a) => cancelMove(...a),
    attachSession: async () => ({ streaming: true }),
    detachSession: async () => ({ streaming: false }),
  }
})

const { ChatPage } = await import('./ChatPage')

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, status: 200, json: async () => [] }) as unknown as Response))
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.clearAllMocks()
})

const page = () => renderWithRouter(<ChatPage />, { at: '/ide/s1', path: '/ide/:id' })

describe('a move to another machine, in the chat page', () => {
  it('waits, and is cancelled from here', async () => {
    getSession.mockResolvedValue({ ...SESSION, move: WAITING })
    page()
    expect((await screen.findByTestId('move-note')).textContent).toContain('moves to cloud-1')
    cancelMove.mockResolvedValue({})
    getSession.mockResolvedValue({ ...SESSION, move: STOPPED })
    fireEvent.click(screen.getByRole('button', { name: 'Cancel the move' }))
    await waitFor(() => expect(screen.getByTestId('move-note').textContent).toContain('cancelled by Jo'))
    expect(cancelMove).toHaveBeenCalledWith('r1')
    expect(screen.queryByRole('button', { name: 'Cancel the move' })).toBeNull()
  })

  it('says a refusal, and leaves the move where it is', async () => {
    getSession.mockResolvedValue({ ...SESSION, move: WAITING })
    cancelMove.mockRejectedValue(new Error('this request is already approved'))
    page()
    fireEvent.click(await screen.findByRole('button', { name: 'Cancel the move' }))
    expect(await screen.findByText('this request is already approved')).toBeTruthy()
  })

  it('arrives live, and goes when there is nothing more to say', async () => {
    getSession.mockResolvedValue({ ...SESSION, move: null })
    page()
    await waitFor(() => expect(getSession).toHaveBeenCalled())
    // The page may paint its cached copy first.
    await waitFor(() => expect(screen.queryByTestId('move-note')).toBeNull())
    getSession.mockResolvedValue({ ...SESSION, move: STOPPED })
    act(() => socketOpts.onUnknownEvent?.({ event: 'session.move' }))
    expect((await screen.findByTestId('move-note')).textContent).toContain('was not moved')
    getSession.mockResolvedValue({ ...SESSION, move: null })
    act(() => socketOpts.onUnknownEvent?.({ event: 'session.move' }))
    await waitFor(() => expect(screen.queryByTestId('move-note')).toBeNull())
  })
})
