// @vitest-environment jsdom
import { act, cleanup, screen, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import { Route, Routes } from 'react-router-dom'
import { renderWithRouter } from '@/testing/render'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type * as ChatApi from '@/api/chat'
import { makeSession } from '@/testing/factories'
import type { ChatSessionDetail, SessionContexts } from '@/api/chat'
import { partial } from '@/testing/partial'

/**
 * Before you type: the composer reads the Turn Context preview, and when it says you could not take
 * a turn it shows why and how to fix it above the input, in the server's words. A preview that could
 * not be read refuses nothing: the server still decides on send.
 */

interface PanelProps {
  banner?: ReactNode
  disabledReason?: string
  sendAs?: { label: string }
  putBack?: { text: string } | null
  onAttach?: unknown
  onSend?: (body: string) => void
  onUpdateDraft?: (body: string) => void
}
let panelProps: PanelProps = {}
let onSendRefused: ((r: { code: string; text: string; clientId: string }) => void) | undefined
const sendChat = vi.fn()
const updateDraft = vi.fn()
vi.mock('canopy-ui/chat', async (orig) => {
  const real = await orig<typeof import('canopy-ui/chat')>()
  return {
    ...real,
    ChatPanel: (props: PanelProps) => {
      panelProps = props
      return <div data-testid="chat-panel">{props.banner}<span data-testid="disabled">{props.disabledReason ?? ''}</span></div>
    },
    useSessionSocket: (opts: { onSendRefused?: typeof onSendRefused }) => ((onSendRefused = opts.onSendRefused), {
      state: { messages: [], activity: 'idle', menu: null, participants: [], presence_user_ids: [],
               current_user_id: 1, active_draft: null },
      connected: true, synced: true, awaitingReply: false, sendChat, stopChat: vi.fn(),
      unqueueChat: vi.fn(), updateDraft, takeOverDraft: vi.fn(), discardDraft: vi.fn(),
      prependMessages: vi.fn(), noteLocalSend: vi.fn(), typingVisibility: 'live', setTypingVisibility: vi.fn(),
    }),
  }
})

const SESSION = partial<ChatSessionDetail>({ id: 's1', sensitive: false, my_role: 'owner', agent_slug: 'ada', runner_name: 'box', title: 'T',
                  workspace: 'w1', messages: [] })
const REFUSAL = {
  code: 'not_on_access_list', why: "you are not on ada's access list",
  how_to_fix: 'Have jj@dimagi.com or an admin of ada add you to its access list as read only (to put questions to it).',
  who_can_fix: 'jj@dimagi.com or an admin of ada',
}
const getSession = vi.fn<typeof ChatApi.getSession>()
const getSessionContext = vi.fn<typeof ChatApi.getSessionContext>()
const continueSession = vi.fn<typeof ChatApi.continueSession>()
vi.mock(import('@/api/chat'), async (orig) => {
  const real = await orig()
  return {
    ...real,
    getSession: (...a) => getSession(...a),
    getSessionContext: (...a) => getSessionContext(...a),
    continueSession: (...a) => continueSession(...a),
    listSlashCommands: async () => [],
    attachSession: async () => ({ streaming: true }),
    detachSession: async () => ({ streaming: false }),
  }
})

const { ChatPage } = await import('./ChatPage')
const { COMPOSER_REFUSED } = await import('./chat/usePreviewRefusal')
const { forgetAll, rememberListed } = await import('./chat/sessionCache')

beforeEach(() => {
  panelProps = {}
  rememberListed([{ id: 's1', sensitive: false }])
  getSession.mockResolvedValue(SESSION)
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, status: 200, json: async () => [] }) as unknown as Response))
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.clearAllMocks()
  forgetAll()
})

const page = () => renderWithRouter(<ChatPage />, { at: '/ide/s1', path: '/ide/:id' })

describe('the composer of a chat in a Slack thread', () => {
  const slack = { channel: 'C1', channel_name: 'support', is_dm: false, thread_ts: '1.2', shared: false, url: '', app_url: '' }

  it('says, by the message box, that each reply posts to the thread, and nothing in any other chat', async () => {
    getSessionContext.mockResolvedValue(partial({ session_context: {}, withheld: '' }))
    getSession.mockResolvedValue({ ...SESSION, slack })
    page()
    expect((await screen.findByTestId('slack-reply-note')).textContent).toBe(
      'Each reply the agent writes here is also posted to its Slack thread (#support).')
    cleanup()
    forgetAll()
    getSession.mockResolvedValue(SESSION)
    page()
    expect(await screen.findByTestId('chat-panel')).toBeTruthy()
    await waitFor(() => expect(getSession).toHaveBeenCalledTimes(2))
    expect(screen.queryByTestId('slack-reply-note')).toBeNull()
  })

  it('is not shown where what you type starts a chat of your own', async () => {
    getSession.mockResolvedValue({ ...SESSION, slack })
    getSessionContext.mockResolvedValue(partial({ session_context: {}, withheld: '',
      turn_context: { access: 'refused', refusal: { ...REFUSAL, code: 'caller_conversation' } } }))
    page()
    await waitFor(() => expect(panelProps.sendAs).toBeTruthy())
    expect(screen.queryByTestId('slack-reply-note')).toBeNull()
  })
})

describe('the composer before you type', () => {
  it('refused: says why, how to fix it and who can, above the input, and holds the send', async () => {
    getSessionContext.mockResolvedValue(partial({ session_context: {}, withheld: '',
      turn_context: { access: 'refused', refusal: REFUSAL } }))
    page()
    const notice = await screen.findByTestId('composer-refusal')
    expect(notice.textContent).toContain("You can't send a message here")
    expect(screen.getByTestId('composer-refusal-why').textContent).toBe("You are not on ada's access list.")
    expect(screen.getByTestId('composer-refusal-fix').textContent).toBe(REFUSAL.how_to_fix)
    expect(notice.textContent).toContain('jj@dimagi.com or an admin of ada')
    expect(notice.getAttribute('data-code')).toBe('not_on_access_list')
    expect(panelProps.disabledReason).toBe(COMPOSER_REFUSED)
    // The conversation is still drawn: only the composer is held.
    expect(screen.getByTestId('chat-panel')).toBeTruthy()
  })

  it('allowed: no notice, and the composer is open', async () => {
    getSessionContext.mockResolvedValue(partial({ session_context: {}, withheld: '',
      turn_context: { access: 'confined', refusal: null } }))
    page()
    await waitFor(() => expect(getSessionContext).toHaveBeenCalledWith('s1'))
    expect(screen.queryByTestId('composer-refusal')).toBeNull()
    expect(panelProps.disabledReason).toBeUndefined()
  })

  it('a preview that cannot be read, or is withheld, refuses nothing', async () => {
    getSessionContext.mockRejectedValue(new Error('500'))
    page()
    await waitFor(() => expect(getSessionContext).toHaveBeenCalled())
    expect(screen.queryByTestId('composer-refusal')).toBeNull()
    expect(panelProps.disabledReason).toBeUndefined()
    cleanup()
    getSessionContext.mockReset()
    getSessionContext.mockResolvedValue(partial({ session_context: {}, turn_context: null, withheld: 'private' }))
    page()
    await waitFor(() => expect(getSessionContext).toHaveBeenCalled())
    expect(screen.queryByTestId('composer-refusal')).toBeNull()
  })
})

describe("a conversation confined to its caller, opened by someone who has the whole agent", () => {
  const CALLERS = partial<SessionContexts>({
    session_context: { caller: 'Otto' }, withheld: '',
    turn_context: { access: 'refused', refusal: { code: 'caller_conversation', why: "this is Otto's", how_to_fix: 'x' } },
  })
  const ALLOWED = partial<SessionContexts>({ session_context: {}, withheld: '', turn_context: { access: 'full', refusal: null } })
  const pageWithSessions = () => renderWithRouter(
    <Routes>
      <Route path="/ide/:id" element={<ChatPage sessionPath={(s) => `/opened/${s.id}`} />} />
      <Route path="/opened/:id" element={<p>opened</p>} />
    </Routes>,
    { at: '/ide/s1' },
  )

  it('labels it read-only and offers one action, which carries what was typed into a new session', async () => {
    getSessionContext.mockResolvedValue(CALLERS)
    continueSession.mockResolvedValue(makeSession({ id: 's2', workspace: 'w1' }))
    pageWithSessions()
    const label = await screen.findByTestId('caller-conversation-label')
    expect(label.textContent).toMatch(/^Otto's conversation with .+\. Read-only\.$/)
    expect(panelProps.sendAs?.label).toBe('Work on this myself')
    expect(panelProps.disabledReason).toBeUndefined()
    expect(screen.queryByTestId('composer-refusal')).toBeNull()
    // Nothing typed here reaches this conversation or its people.
    panelProps.onUpdateDraft?.('look in')
    expect(updateDraft).not.toHaveBeenCalled()
    expect(panelProps.onAttach).toBeUndefined()
    act(() => panelProps.onSend?.(' look in Salesforce '))
    await screen.findByText('opened')
    expect(continueSession).toHaveBeenCalledWith('s1', 'look in Salesforce')
    expect(sendChat).not.toHaveBeenCalled()
  })

  it('a failure says why and puts the words back', async () => {
    getSessionContext.mockResolvedValue(CALLERS)
    continueSession.mockRejectedValue(new Error('offline'))
    pageWithSessions()
    await screen.findByTestId('caller-conversation-label')
    act(() => panelProps.onSend?.('look'))
    expect((await screen.findByRole('alert')).textContent).toContain('Your words are still in the box')
    expect(panelProps.putBack?.text).toBe('look')
  })

  it('keeps the label and its one action while it asks again, instead of flickering to a composer that writes here', async () => {
    // The preview answers first; the session's details land after it, which changes what the
    // preview is asked against (your role), so it is asked again. Until that answer lands the page
    // must still say whose conversation this is, and a send must still start a session of your own.
    let sessionArrives!: (s: typeof SESSION) => void
    getSession.mockReturnValue(new Promise((resolve) => { sessionArrives = resolve }))
    const reasked: Array<(v: typeof CALLERS) => void> = []
    getSessionContext.mockResolvedValueOnce(CALLERS)
      .mockImplementation(() => new Promise((resolve) => { reasked.push(resolve) }))
    continueSession.mockResolvedValue(makeSession({ id: 's2', workspace: 'w1' }))
    pageWithSessions()
    await screen.findByTestId('caller-conversation-label')
    expect(panelProps.sendAs?.label).toBe('Work on this myself')

    await act(async () => sessionArrives(SESSION))
    await waitFor(() => expect(reasked).toHaveLength(1))
    expect(screen.getByTestId('caller-conversation-label')).toBeTruthy()
    expect(panelProps.sendAs?.label).toBe('Work on this myself')
    expect(screen.queryByTestId('composer-refusal')).toBeNull()
    act(() => panelProps.onSend?.('look'))
    await screen.findByText('opened')
    expect(continueSession).toHaveBeenCalledWith('s1', 'look')
    expect(sendChat).not.toHaveBeenCalled()
  })

  it('a page that was out of date learns it from the refused send, and keeps the words', async () => {
    getSessionContext.mockResolvedValue(ALLOWED)
    pageWithSessions()
    await waitFor(() => expect(getSessionContext).toHaveBeenCalledTimes(1))
    expect(panelProps.sendAs).toBeUndefined()
    getSessionContext.mockResolvedValue(CALLERS)
    act(() => onSendRefused?.({ code: 'caller_conversation', text: 'look', clientId: 'c1' }))
    await screen.findByTestId('caller-conversation-label')
    expect(panelProps.putBack?.text).toBe('look')
    expect(panelProps.sendAs?.label).toBe('Work on this myself')
  })
})
