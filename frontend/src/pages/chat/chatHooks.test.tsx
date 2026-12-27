// @vitest-environment jsdom
import type { ReactNode } from 'react'
import { act, cleanup, renderHook, waitFor } from '@testing-library/react'
import { withRouter } from '@/testing/render'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { SessionMenu, TurnStatus } from 'canopy-ui/chat'

import { type ChatSessionDetail } from '@/api/chat'
import { ApiError } from '@/api/problem'
import type { RunnerOut } from '@/api/harness'
import { makeRunner, makeSession } from '@/testing/factories'
import { useAttachments } from './useAttachments'
import { useMenuAnswer } from './useMenuAnswer'
import { useMessageFork } from './useMessageFork'
import { useRunnerPlacement } from './useRunnerPlacement'
import { useSessionActions } from './useSessionActions'
import { useSessionMeta } from './useSessionMeta'
import { useTranscriptPaging } from './useTranscriptPaging'
import type * as ChatApi from '@/api/chat'
import type * as HarnessApi from '@/api/harness'
import type * as AgentsApi from '@/api/agents'
import type * as SessionWorkspaceApi from '@/api/sessionWorkspace'
import { partial } from '@/testing/partial'

const chat = vi.hoisted(() => ({
  answerMenu: vi.fn<typeof ChatApi.answerMenu>(),
  closeSession: vi.fn<typeof ChatApi.closeSession>(),
  deleteAttachment: vi.fn<typeof ChatApi.deleteAttachment>(),
  detachSessionFromSlack: vi.fn<typeof ChatApi.detachSessionFromSlack>(),
  forkSession: vi.fn<typeof ChatApi.forkSession>(),
  getSession: vi.fn<typeof ChatApi.getSession>(),
  listMessages: vi.fn<typeof ChatApi.listMessages>(),
  moveSession: vi.fn<typeof ChatApi.moveSession>(),
  placeTurn: vi.fn<typeof ChatApi.placeTurn>(),
  transferSession: vi.fn<typeof ChatApi.transferSession>(),
  requestBackfill: vi.fn<typeof ChatApi.requestBackfill>(),
  resetSession: vi.fn<typeof ChatApi.resetSession>(),
  deleteSessionContent: vi.fn<typeof ChatApi.deleteSessionContent>(),
  setSessionNotify: vi.fn<typeof ChatApi.setSessionNotify>(),
  setSessionTitle: vi.fn<typeof ChatApi.setSessionTitle>(),
  uploadAttachment: vi.fn<typeof ChatApi.uploadAttachment>(),
}))
const harness = vi.hoisted(() => ({ listRunners: vi.fn<typeof HarnessApi.listRunners>(), unpauseRunner: vi.fn<typeof HarnessApi.unpauseRunner>() }))
const agents = vi.hoisted(() => ({ getAgent: vi.fn<typeof AgentsApi.getAgent>() }))
const sessionWorkspace = vi.hoisted(() => ({ getSessionWorkspacePreference: vi.fn<typeof SessionWorkspaceApi.getSessionWorkspacePreference>() }))
const nav = vi.hoisted(() => ({ navigate: vi.fn() }))

vi.mock(import('@/api/chat'), async (orig) => ({ ...(await orig()), ...chat }))
vi.mock(import('@/api/harness'), async (orig) => ({ ...(await orig()), ...harness }))
vi.mock(import('@/api/agents'), async (orig) => ({ ...(await orig()), ...agents }))
vi.mock(import('@/api/sessionWorkspace'), () => sessionWorkspace)
vi.mock('react-router-dom', async (orig) => ({
  ...(await orig<object>()),
  useNavigate: () => nav.navigate,
}))

const wrapper = ({ children }: { children: ReactNode }) => withRouter(<>{children}</>)

const meta = (over: Partial<ChatSessionDetail> = {}): ChatSessionDetail =>
  ({
    id: 's1',
    title: 'T',
    workspace: 'ws',
    runner_name: 'box',
    runner_online: null,
    runner_status: null,
    my_role: 'owner',
    can_move: false,
    notify_every_completion: false,
    has_more_before: true,
    oldest_loaded_turn_index: 10,
    messages: [],
    status: 'active',
    ...over,
  }) as unknown as ChatSessionDetail

const runner = (over: Partial<RunnerOut> = {}): RunnerOut => makeRunner({ name: 'box', ...over })

const menu: SessionMenu = { title: 'Allow?', options: [{ number: 1, label: 'Yes' }] } as SessionMenu

beforeEach(() => {
  vi.clearAllMocks()
  harness.listRunners.mockResolvedValue([])
})
afterEach(cleanup)

describe('useAttachments', () => {
  it('shows an uploading chip, swaps in the server id, and clears', async () => {
    chat.uploadAttachment.mockResolvedValue(partial({ id: 'a1', filename: 'x.png' }))
    const { result } = renderHook(() => useAttachments('s1'))
    act(() => result.current.attach([new File(['x'], 'x.png')]))
    expect(result.current.attachments[0]).toMatchObject({ filename: 'x.png', uploading: true })
    await waitFor(() => expect(result.current.attachments).toEqual([{ id: 'a1', filename: 'x.png' }]))
    act(() => result.current.clear())
    expect(result.current.attachments).toEqual([])
  })

  it('marks a failed upload and forgets it without a server call', async () => {
    chat.uploadAttachment.mockRejectedValue(new Error('too big'))
    const { result } = renderHook(() => useAttachments('s1'))
    act(() => result.current.attach([new File(['x'], 'x.png')]))
    await waitFor(() => expect(result.current.attachments[0]).toMatchObject({ error: 'too big', uploading: false }))
    act(() => result.current.remove(result.current.attachments[0].id))
    expect(result.current.attachments).toEqual([])
    expect(chat.deleteAttachment).not.toHaveBeenCalled()
  })

  it('keeps the files, and an upload on its way, when the chat is left and opened again', async () => {
    let done: (a: unknown) => void = () => undefined
    chat.uploadAttachment.mockReturnValueOnce(new Promise((r) => { done = r }) as never)
    const first = renderHook(() => useAttachments('left'))
    act(() => first.result.current.attach([new File(['x'], 'x.png')]))
    first.unmount()

    // Still on its way: the composer goes on holding the message for it.
    const { result } = renderHook(() => useAttachments('left'))
    expect(result.current.attachments[0]).toMatchObject({ filename: 'x.png', uploading: true })
    await act(async () => { done({ id: 'a1', filename: 'x.png' }) })
    await waitFor(() => expect(result.current.attachments).toEqual([{ id: 'a1', filename: 'x.png' }]))
    // Another chat holds its own.
    expect(renderHook(() => useAttachments('other')).result.current.attachments).toEqual([])
    act(() => result.current.clear())
    expect(renderHook(() => useAttachments('left')).result.current.attachments).toEqual([])
  })

  it('removing a saved attachment deletes it server-side', () => {
    chat.deleteAttachment.mockResolvedValue(undefined)
    const { result } = renderHook(() => useAttachments('s1'))
    act(() => result.current.remove('a1'))
    expect(chat.deleteAttachment).toHaveBeenCalledWith('a1')
  })
})

describe('useMenuAnswer', () => {
  it('hides the answered menu at tap time', async () => {
    chat.answerMenu.mockResolvedValue(partial({ ok: true }))
    const { result } = renderHook(() => useMenuAnswer('s1', menu, 'blocked'))
    expect(result.current.visibleMenu).toBe(menu)
    await act(async () => { await result.current.answer(1) })
    expect(chat.answerMenu).toHaveBeenCalledWith('s1', 1, undefined, undefined)
    expect(result.current.menuHidden).toBe(true)
    expect(result.current.visibleMenu).toBeUndefined()
  })

  it('puts the menu back with the reason when the answer is not relayed', async () => {
    chat.answerMenu.mockResolvedValue({ ok: false, reason: 'unavailable' })
    const { result } = renderHook(() => useMenuAnswer('s1', menu, 'blocked'))
    await act(async () => { await result.current.answer(1) })
    expect(result.current.visibleMenu).toBe(menu)
    expect(result.current.answerError).toMatch(/offline/)
  })

  it('lets go of the answer once the agent is working again', async () => {
    chat.answerMenu.mockResolvedValue(partial({ ok: true }))
    const { result, rerender } = renderHook(({ m, a }) => useMenuAnswer('s1', m, a), {
      initialProps: { m: menu as SessionMenu | undefined, a: 'blocked' as 'blocked' | 'working' },
    })
    await act(async () => { await result.current.answer(1) })
    expect(result.current.pendingAnswer).not.toBeNull()
    rerender({ m: undefined, a: 'working' })
    expect(result.current.pendingAnswer).toBeNull()
  })
})

describe('useSessionMeta', () => {
  it('loads the detail, hands it to onLoaded, and resolves the agent name', async () => {
    chat.getSession.mockResolvedValue(meta({ agent_slug: 'ada' } as Partial<ChatSessionDetail>))
    agents.getAgent.mockResolvedValue(partial({ name: 'Ada' }))
    const onLoaded = vi.fn()
    const { result } = renderHook(() => useSessionMeta('s1', onLoaded))
    await waitFor(() => expect(result.current.agentName).toBe('Ada'))
    expect(result.current.meta?.id).toBe('s1')
    expect(onLoaded).toHaveBeenCalledTimes(1)
  })

  it('falls back to the slug and reports a missing session', async () => {
    // Not 'ada': the name the test above resolved is kept for the life of the tab.
    chat.getSession.mockResolvedValueOnce(meta({ agent_slug: 'eve' } as Partial<ChatSessionDetail>))
    agents.getAgent.mockRejectedValue(new Error('nope'))
    const { result, rerender } = renderHook(({ id }) => useSessionMeta(id), { initialProps: { id: 's1' } })
    await waitFor(() => expect(result.current.agentName).toBe('eve'))
    chat.getSession.mockRejectedValueOnce(new Error('session not found'))
    rerender({ id: 's2' })
    await waitFor(() => expect(result.current.metaError).toBe('session not found'))
    expect(result.current.meta).toBeNull()
    expect(result.current.metaUnavailable).toBe(false)
  })

  it('marks a 404 as unavailable, and retries a failed read on retryMeta', async () => {
    chat.getSession.mockRejectedValueOnce(new ApiError(404, 'Not found'))
    const { result } = renderHook(() => useSessionMeta('gone'))
    await waitFor(() => expect(result.current.metaError).toBe('Not found'))
    expect(result.current.metaUnavailable).toBe(true)

    chat.getSession.mockRejectedValueOnce(new ApiError(500, 'Server error'))
    act(() => result.current.retryMeta())
    await waitFor(() => expect(result.current.metaError).toBe('Server error'))
    expect(result.current.metaUnavailable).toBe(false)

    chat.getSession.mockResolvedValueOnce(meta({ id: 'gone' } as Partial<ChatSessionDetail>))
    act(() => result.current.retryMeta())
    await waitFor(() => expect(result.current.meta?.id).toBe('gone'))
    expect(result.current.metaError).toBeNull()
  })

  it("drops a previous session's late answer when the chat switches", async () => {
    let resolveOld: (m: ChatSessionDetail) => void = () => {}
    chat.getSession.mockReturnValueOnce(new Promise<ChatSessionDetail>((r) => { resolveOld = r }))
    const { result, rerender } = renderHook(({ id }) => useSessionMeta(id), { initialProps: { id: 'old' } })
    chat.getSession.mockResolvedValueOnce(meta({ id: 'new' } as Partial<ChatSessionDetail>))
    rerender({ id: 'new' })
    await waitFor(() => expect(result.current.meta?.id).toBe('new'))
    await act(async () => resolveOld(meta({ id: 'old' } as Partial<ChatSessionDetail>)))
    expect(result.current.meta?.id).toBe('new')
  })
})

describe('useTranscriptPaging', () => {
  it('loads every message the server holds in one read', async () => {
    chat.getSession.mockResolvedValue(meta({
      messages: [{ turn_index: 0, role: 'user', content: {} }],
      oldest_loaded_turn_index: 0,
    } as unknown as Partial<ChatSessionDetail>))
    const prepend = vi.fn()
    const { result } = renderHook(() => useTranscriptPaging('s1', prepend))
    act(() => result.current.seed(meta()))
    expect(result.current.hasMoreBefore).toBe(true)
    await act(async () => { await result.current.loadAll() })
    expect(chat.getSession).toHaveBeenCalledWith('s1', { full: true })
    expect(chat.listMessages).not.toHaveBeenCalled()
    expect(prepend).toHaveBeenCalledTimes(1)
    expect(result.current.hasMoreBefore).toBe(false)
  })

  it('hands "nothing older" to the socket state with the rows, so a reconnect keeps both', async () => {
    chat.getSession.mockResolvedValue(meta({ messages: [], oldest_loaded_turn_index: 0 }))
    const prepend = vi.fn()
    const { result } = renderHook(() => useTranscriptPaging('s1', prepend))
    await act(async () => { await result.current.loadAll() })
    expect(prepend).toHaveBeenCalledWith([], { hasMoreBefore: false })
  })

  it("the socket state's has_more_before outranks the REST seed", () => {
    const { result, rerender } = renderHook(
      ({ more }: { more?: boolean }) => useTranscriptPaging('s1', vi.fn(), more),
      { initialProps: { more: undefined as boolean | undefined } },
    )
    act(() => result.current.seed(meta({ has_more_before: false })))
    expect(result.current.hasMoreBefore).toBe(false)
    rerender({ more: true })
    expect(result.current.hasMoreBefore).toBe(true)
  })

  it('reports full history unavailable when the runner is offline', async () => {
    chat.requestBackfill.mockResolvedValue({ status: 'unavailable' })
    const { result } = renderHook(() => useTranscriptPaging('s1', vi.fn()))
    await act(async () => { await result.current.loadFull() })
    expect(result.current.historyUnavailable).toBe(true)
    expect(result.current.historyError).toBe('runner offline')
    expect(result.current.loadingFull).toBe(false)
  })

  it('reports a failed backfill as itself, not as the runner being offline', async () => {
    chat.requestBackfill.mockRejectedValue(new Error('An unexpected error occurred.'))
    const { result } = renderHook(() => useTranscriptPaging('s1', vi.fn()))
    await act(async () => { await result.current.loadFull() })
    expect(result.current.historyUnavailable).toBe(true)
    expect(result.current.historyError).toBe('An unexpected error occurred.')
  })

  it('reads the full transcript once after the backfill', async () => {
    chat.requestBackfill.mockResolvedValue({ status: 'complete' })
    chat.getSession.mockResolvedValue(meta({ messages: [], oldest_loaded_turn_index: 0 }))
    const prepend = vi.fn()
    const { result } = renderHook(() => useTranscriptPaging('s1', prepend))
    await act(async () => { await result.current.loadFull() })
    expect(chat.getSession).toHaveBeenCalledWith('s1', { full: true })
    expect(prepend).toHaveBeenCalledTimes(1)
    expect(result.current.hasMoreBefore).toBe(false)
  })
})

const turnStatus = (over: Partial<TurnStatus> = {}): TurnStatus => ({
  state: 'waiting_runner', agent_slug: null, runners: ['box'], claimed_by: null, pinned: true,
  cloud_runner: null, cloud_runner_id: null, last_seen_at: null, menu_pending: false,
  settled: false, stuck: true, ...over,
})

describe('useRunnerPlacement', () => {
  it('raises the banner from the turn status and offers the online runners', async () => {
    harness.listRunners.mockResolvedValue([
      runner({ status: 'offline' }),
      runner({ id: 'r2', name: 'other', status: 'online', capabilities: { sessions: true } } as Partial<RunnerOut>),
    ])
    const { result } = renderHook(() => useRunnerPlacement('s1', meta(), vi.fn(), turnStatus()))
    expect(result.current.boundOffline).toBe(true)
    expect(result.current.runnerName).toBe('box')
    await waitFor(() => expect(result.current.boundRunner?.id).toBe('r1'))
    expect(result.current.placementRunners.map((r) => r.id)).toEqual(['r2'])
    expect(result.current.boundPaused).toBe(false)
  })

  it('never guesses offline from the fleet list or a page-load liveness', async () => {
    harness.listRunners.mockResolvedValue([runner({ status: 'offline' })])
    const { result } = renderHook(() =>
      useRunnerPlacement('s1', meta({ runner_online: false }), vi.fn(), turnStatus({ state: 'done', settled: true, stuck: false })))
    await waitFor(() => expect(harness.listRunners).toHaveBeenCalled())
    expect(result.current.boundOffline).toBe(false)
  })

  it('a runner that went offline mid-turn holds the turn too', () => {
    const { result } = renderHook(() =>
      useRunnerPlacement('s1', meta(), vi.fn(), turnStatus({ state: 'paused', claimed_by: 'laptop', runners: ['laptop'] })))
    expect(result.current.boundOffline).toBe(true)
    expect(result.current.runnerName).toBe('laptop')
  })

  it('places the turn on another runner and says so', async () => {
    chat.placeTurn.mockResolvedValue(partial({}))
    const { result } = renderHook(() => useRunnerPlacement('s1', meta(), vi.fn()))
    await act(async () => {
      result.current.continueOn('r2')
      await Promise.resolve()
    })
    await waitFor(() => expect(result.current.placeInfo).toMatch(/Placed/))
    expect(chat.placeTurn).toHaveBeenCalledWith('s1', 'r2')
    expect(result.current.placing).toBe(false)
  })

  it('moves the whole session when there is no queued message to place', async () => {
    chat.placeTurn.mockRejectedValue(new ApiError(404, 'no queued turn to place'))
    chat.transferSession.mockResolvedValue(partial({ status: 'moved', runner: 'other' }))
    chat.getSession.mockResolvedValue(meta({ runner_name: 'other', runner_online: true }))
    const setMeta = vi.fn()
    const { result } = renderHook(() => useRunnerPlacement('s1', meta(), setMeta))
    act(() => result.current.continueOn('r2'))
    await waitFor(() => expect(result.current.placeInfo).toBe('Moved to other.'))
    expect(chat.transferSession).toHaveBeenCalledWith('s1', 'r2')
    await waitFor(() => expect(setMeta).toHaveBeenCalled())
    expect(result.current.placing).toBe(false)
  })

  it('offers a transfer at once when the runner is full, else after a minute', () => {
    vi.useFakeTimers()
    try {
      const at = new Date().toISOString()
      const { result, rerender } = renderHook(({ s }) => useRunnerPlacement('s1', meta(), vi.fn(), s), {
        initialProps: { s: turnStatus({ state: 'picking_up', stuck: false, queued_at: at }) },
      })
      expect(result.current.queued).toBeNull()
      act(() => { vi.advanceTimersByTime(61_000) })
      expect(result.current.queued).toBe('waiting')
      rerender({ s: turnStatus({ state: 'picking_up', stuck: false, queued_at: new Date().toISOString(), full: 'memory' }) })
      expect(result.current.queued).toBe('full')
      rerender({ s: turnStatus({ state: 'working', stuck: false }) })
      expect(result.current.queued).toBeNull()
    } finally {
      vi.useRealTimers()
    }
  })

  it('transfers a queued chat to a fleet, or places a message no machine has started', async () => {
    const box = { status: 'online', capabilities: { sessions: true }, fleet_id: 'f1', fleet_name: 'fleet-1', power: 'on' }
    harness.listRunners.mockResolvedValue([
      runner({ ...box } as Partial<RunnerOut>),
      runner({ ...box, id: 'r2', name: 'other' } as Partial<RunnerOut>),
    ])
    chat.transferSession.mockResolvedValueOnce(partial({ status: 'moved', runner: 'other' }))
    chat.getSession.mockResolvedValue(meta({ runner_name: 'other' }))
    const { result } = renderHook(() =>
      useRunnerPlacement('s1', meta(), vi.fn(), turnStatus({ state: 'picking_up', stuck: false, full: 'turns' })))
    await waitFor(() => expect(result.current.transferChoices).toEqual([
      { id: 'fleet:f1', name: 'fleet-1 · fleet', online: true }]))
    act(() => result.current.transferQueued('fleet:f1'))
    await waitFor(() => expect(result.current.placeInfo).toBe('Moved to other.'))
    expect(chat.transferSession).toHaveBeenCalledWith('s1', { fleet: 'f1' })
    expect(chat.placeTurn).not.toHaveBeenCalled()

    chat.transferSession.mockRejectedValueOnce(new ApiError(404, 'session has no runner binding to transfer'))
    chat.placeTurn.mockResolvedValue(partial({}))
    act(() => result.current.transferQueued('fleet:f1'))
    await waitFor(() => expect(result.current.placeInfo).toMatch(/Placed/))
    expect(chat.placeTurn).toHaveBeenCalledWith('s1', 'fleet:f1')
  })

  it('says who must approve a move onto someone else\'s runner', async () => {
    chat.placeTurn.mockRejectedValue(new ApiError(404, 'no queued turn to place'))
    chat.transferSession.mockResolvedValue(partial({ status: 'pending', approvers: ['a@x.org'] }))
    const { result } = renderHook(() => useRunnerPlacement('s1', meta(), vi.fn()))
    act(() => result.current.continueOn('r2'))
    await waitFor(() => expect(result.current.placeInfo).toMatch(/a@x\.org to approve/))
  })

  it('shows a refused move as an error', async () => {
    chat.placeTurn.mockRejectedValue(new ApiError(404, 'no queued turn to place'))
    chat.transferSession.mockRejectedValue(new ApiError(409, 'a turn is running'))
    const { result } = renderHook(() => useRunnerPlacement('s1', meta(), vi.fn()))
    act(() => result.current.continueOn('r2'))
    await waitFor(() => expect(result.current.placeError).toBe('a turn is running'))
  })

  it('shows the server refusal on a 422', async () => {
    chat.placeTurn.mockRejectedValue(new ApiError(422, 'not allowed here'))
    const { result } = renderHook(() => useRunnerPlacement('s1', meta(), vi.fn()))
    act(() => result.current.waitForIt())
    await waitFor(() => expect(result.current.placeError).toBe('not allowed here'))
  })

  it('resuming a paused runner patches the fleet and stops calling it paused', async () => {
    harness.listRunners.mockResolvedValue([runner({ status: 'offline', paused: true })])
    harness.unpauseRunner.mockResolvedValue(runner({ status: 'online', paused: false }))
    const parked = turnStatus({ parked: true })
    const { result } = renderHook(() => useRunnerPlacement('s1', meta(), vi.fn(), parked))
    expect(result.current.boundPaused).toBe(true)
    await waitFor(() => expect(result.current.boundRunner?.id).toBe('r1'))
    act(() => result.current.resumeBoundRunner())
    await waitFor(() => expect(result.current.placeInfo).toBe('box resumed.'))
    expect(result.current.boundPaused).toBe(false)
  })
})

describe('useSessionActions', () => {
  it('renames and reports the new title', async () => {
    chat.setSessionTitle.mockResolvedValue(makeSession({ title: 'New' }))
    const setMeta = vi.fn()
    const onTitleChange = vi.fn()
    const { result } = renderHook(
      () => useSessionActions({ sessionId: 's1', meta: meta(), setMeta, onTitleChange, editTitle: true }),
      { wrapper },
    )
    expect(result.current.renaming).toBe(true)
    await act(async () => { await result.current.renameTo('New') })
    expect(result.current.renaming).toBe(false)
    expect(onTitleChange).toHaveBeenCalled()
    expect(setMeta).toHaveBeenCalled()
  })

  it('closes and leaves when the server closed it outright', async () => {
    chat.closeSession.mockResolvedValue(partial({ ok: true, closing: false }))
    const onLeave = vi.fn()
    const { result } = renderHook(
      () => useSessionActions({ sessionId: 's1', meta: meta(), setMeta: vi.fn(), onLeave }),
      { wrapper },
    )
    await act(async () => { await result.current.closeThisSession() })
    expect(chat.closeSession).toHaveBeenCalledWith('s1')
    expect(onLeave).toHaveBeenCalledWith(false)
  })

  it('tells onLeave of a relayed close at once, without polling the session', async () => {
    chat.closeSession.mockResolvedValue(partial({ ok: true, closing: true }))
    chat.getSession.mockClear()
    const onLeave = vi.fn()
    const { result } = renderHook(
      () => useSessionActions({ sessionId: 's1', meta: meta(), setMeta: vi.fn(), onLeave }),
      { wrapper },
    )
    await act(async () => { await result.current.closeThisSession() })
    expect(onLeave).toHaveBeenCalledWith(true)
    expect(chat.getSession).not.toHaveBeenCalled()
  })

  it('does not leave when the close is refused', async () => {
    chat.closeSession.mockResolvedValue({ ok: false, closing: false, reason: 'unavailable' })
    const onLeave = vi.fn()
    const { result } = renderHook(
      () => useSessionActions({ sessionId: 's1', meta: meta(), setMeta: vi.fn(), onLeave }),
      { wrapper },
    )
    await act(async () => { await result.current.closeThisSession() })
    expect(onLeave).not.toHaveBeenCalled()
    expect(result.current.closeNote).toMatch(/Could not close/)
  })

  it('deletes only after a confirm that says it cannot be undone, then leaves', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    chat.deleteSessionContent.mockResolvedValue({ deleted_at: 'now', messages: 1, attachments: 0, turns: 0 })
    const onLeave = vi.fn()
    const { result } = renderHook(
      () => useSessionActions({ sessionId: 's1', meta: meta(), setMeta: vi.fn(), onLeave }),
      { wrapper },
    )
    await act(async () => { await result.current.deleteContent() })
    expect(chat.deleteSessionContent).not.toHaveBeenCalled()
    const asked = confirm.mock.calls[0][0]
    expect(asked).toMatch(/can’t be undone/)
    for (const out of ['copy on your computer', 'notes, logs and mailbox', 'review request', 'share links',
      'Memory facts', 'Artifacts', 'other agents']) {
      expect(asked).toContain(out)
    }
    confirm.mockReturnValue(true)
    await act(async () => { await result.current.deleteContent() })
    expect(chat.deleteSessionContent).toHaveBeenCalledWith('s1')
    expect(onLeave).toHaveBeenCalled()
    confirm.mockRestore()
  })

  it('shows why a delete was refused and stays', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    chat.deleteSessionContent.mockRejectedValue(new Error('Other people are or were in this conversation'))
    const onLeave = vi.fn()
    const { result } = renderHook(
      () => useSessionActions({ sessionId: 's1', meta: meta(), setMeta: vi.fn(), onLeave }),
      { wrapper },
    )
    await act(async () => { await result.current.deleteContent() })
    expect(result.current.deleteNote).toMatch(/Other people/)
    expect(onLeave).not.toHaveBeenCalled()
    confirm.mockRestore()
  })

  it('describes a reset the runner could not do', async () => {
    chat.resetSession.mockResolvedValue(partial({ ok: false, reason: 'runner_unreachable' }))
    const { result } = renderHook(
      () => useSessionActions({ sessionId: 's1', meta: meta(), setMeta: vi.fn() }),
      { wrapper },
    )
    await act(async () => { await result.current.resetFromTranscript() })
    expect(result.current.resetNote).toMatch(/offline/)
  })

  it('rolls back the notify toggle when the server refuses', async () => {
    chat.setSessionNotify.mockRejectedValue(new Error('x'))
    const updates: Array<boolean | undefined> = []
    let current: ChatSessionDetail | null = meta()
    const setMeta = (fn: unknown) => {
      current = (fn as (p: ChatSessionDetail | null) => ChatSessionDetail | null)(current)
      updates.push(current?.notify_every_completion)
    }
    const { result } = renderHook(
      () => useSessionActions({ sessionId: 's1', meta: meta(), setMeta: setMeta as never }),
      { wrapper },
    )
    await act(async () => { await result.current.toggleNotify() })
    expect(updates).toEqual([true, false])
  })

  it('only a manager may manage; move targets load only when movable', async () => {
    sessionWorkspace.getSessionWorkspacePreference.mockResolvedValue(partial({ choices: [{ slug: 'b' }] }))
    const { result } = renderHook(
      () => useSessionActions({ sessionId: 's1', meta: meta({ my_role: 'viewer', can_move: true } as Partial<ChatSessionDetail>), setMeta: vi.fn() }),
      { wrapper },
    )
    expect(result.current.canManage).toBe(false)
    await waitFor(() => expect(result.current.moveTargets).toEqual([{ slug: 'b' }]))
  })
})

describe('useMessageFork', () => {
  it('opens on a forkable row and navigates to the fork', async () => {
    chat.forkSession.mockResolvedValue(makeSession({ id: 'f1', workspace: 'ws' }))
    const fleet = [runner({ kind: 'cloud' } as Partial<RunnerOut>)]
    const messages = [{ turn_index: 3, status: 'done' }] as never
    const { result } = renderHook(() => useMessageFork('s1', 'box', fleet, messages))
    const target = document.createElement('div')
    target.setAttribute('data-turn-index', '3')
    const preventDefault = vi.fn()
    act(() => result.current.onMessageContextMenu({ target, clientX: 1, clientY: 2, preventDefault } as never))
    expect(result.current.messageMenu).toEqual({ x: 1, y: 2, turnIndex: 3, copyText: '', canFork: true })
    expect(preventDefault).toHaveBeenCalled()
    await act(async () => { await result.current.forkHere() })
    expect(chat.forkSession).toHaveBeenCalledWith('s1', 3)
    expect(nav.navigate).toHaveBeenCalled()
  })

  it('offers Copy alone where the runner cannot fork, with a tool call as command and output', () => {
    const messages = [
      { id: 'u', turn_index: 10, role: 'tool_use', status: 'complete', plaintext: '',
        content: { id: 'toolu_1', name: 'Bash', input: { command: 'ls -la' } } },
      { id: 'r', turn_index: 11, role: 'tool_result', status: 'complete', plaintext: 'a\nb',
        content: { tool_use_id: 'toolu_1' } },
    ] as never
    const { result } = renderHook(() => useMessageFork('s1', null, [], messages))
    const target = document.createElement('div')
    target.setAttribute('data-turn-index', '10')
    const preventDefault = vi.fn()
    act(() => result.current.onMessageContextMenu({ target, clientX: 1, clientY: 2, preventDefault } as never))
    expect(result.current.messageMenu).toMatchObject({ turnIndex: 10, copyText: '$ ls -la\n\na\nb', canFork: false })
    expect(result.current.messageActions.canFork?.({ id: 'u', status: 'complete' } as never)).toBe(false)
  })

  it('forks at once from the hover bar, and shows a refusal beside it', async () => {
    chat.forkSession.mockRejectedValue(new ApiError(403, 'only its owner can fork it'))
    const fleet = [runner({ kind: 'cloud' } as Partial<RunnerOut>)]
    const { result } = renderHook(() => useMessageFork('s1', 'box', fleet, []))
    const row = { id: 'm1', turn_index: 4, status: 'complete' } as never
    expect(result.current.messageActions.canFork?.(row)).toBe(true)
    expect(result.current.messageActions.canFork?.({ id: 'local:x', status: 'pending' } as never)).toBe(false)
    await act(async () => { result.current.messageActions.onFork?.(row, { x: 9, y: 8 }) })
    expect(chat.forkSession).toHaveBeenCalledWith('s1', 4)
    await waitFor(() => expect(result.current.forkError).toBe('only its owner can fork it'))
    expect(result.current.messageMenu).toMatchObject({ x: 9, y: 8, turnIndex: 4 })
  })

  it('leaves the browser menu alone when nothing can fork', () => {
    const preventDefault = vi.fn()
    const { result } = renderHook(() => useMessageFork('s1', null, [], []))
    act(() => result.current.onMessageContextMenu({ target: document.body, preventDefault } as never))
    expect(preventDefault).not.toHaveBeenCalled()
    expect(result.current.messageMenu).toBeNull()
  })
})
