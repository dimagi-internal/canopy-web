// @vitest-environment jsdom
import { act, cleanup, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { PREFS_KEY, RAIL_DEFAULT, RAIL_MAX, loadPrefs, useIdePrefs } from './useIdePrefs'
import { DOORBELL_MIN_MS, ERROR_AFTER_FAILURES, UNCONFIRMED_DELETE, frameChange, useIdeData, type FrameMemo } from './useIdeData'
import type * as ChatApi from '@/api/chat'
import type * as HarnessApi from '@/api/harness'
import type * as AgentsApi from '@/api/agents'
import { makeRunner } from '@/testing/factories'
import { partial } from '@/testing/partial'

const chat = vi.hoisted(() => ({ listSessions: vi.fn<typeof ChatApi.listSessions>() }))
const harness = vi.hoisted(() => ({ listRunners: vi.fn<typeof HarnessApi.listRunners>() }))
const agents = vi.hoisted(() => ({ listMyAgents: vi.fn<typeof AgentsApi.listMyAgents>() }))
const socket = vi.hoisted(() => ({ ring: null as null | ((frame?: unknown) => void), connected: false }))

vi.mock(import('@/api/chat'), async (orig) => ({ ...(await orig()), ...chat }))
vi.mock(import('@/api/harness'), async (orig) => ({ ...(await orig()), ...harness }))
vi.mock(import('@/api/agents'), async (orig) => ({ ...(await orig()), ...agents }))
vi.mock('@/hooks/useReconnectingSocket', () => ({
  useReconnectingSocket: (_url: string, onFrame: (frame?: unknown) => void) => {
    socket.ring = onFrame
    return { connected: socket.connected }
  },
}))

const session = (id: string, status = 'active') => ({ id, status, last_activity_at: '2026-10-22T00:00:00Z' })

describe('useIdePrefs', () => {
  // jsdom here exposes a `localStorage` whose methods are missing (see
  // NoteComposer.test.tsx), so a plain map stands in, fresh for every test.
  let store: Map<string, string>
  beforeEach(() => {
    store = new Map()
    vi.stubGlobal('localStorage', {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => void store.set(k, v),
      removeItem: (k: string) => void store.delete(k),
    })
  })
  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
  })

  it('falls back to defaults, and survives a corrupt entry', () => {
    expect(loadPrefs().railWidth).toBe(RAIL_DEFAULT)
    window.localStorage.setItem(PREFS_KEY, '{nope')
    expect(loadPrefs().railHidden).toBe(false)
  })

  it('merges a partial saved entry over the defaults and clamps the width', () => {
    window.localStorage.setItem(PREFS_KEY, JSON.stringify({ railWidth: 5000, filters: { archived: true }, collapsed: ['a'] }))
    const p = loadPrefs()
    expect(p.railWidth).toBe(RAIL_MAX)
    expect(p.filters.archived).toBe(true)
    expect(p.filters.states.working).toBe(true)
    expect(p.filters.states.done).toBe(false)
    expect(p.collapsed).toEqual(['a'])
  })

  it('drops a state filter saved before the states were whose-move, keeping done hidden', () => {
    window.localStorage.setItem(
      PREFS_KEY,
      JSON.stringify({ filters: { states: { running: false, input: true, idle: true, stuck: false } } }),
    )
    const p = loadPrefs()
    // `stuck` is no longer a state (a fault is `working`, delayed): a saved toggle for it is dropped.
    expect(p.filters.states).toEqual({ yours: true, working: true, done: false })
    expect('running' in p.filters.states).toBe(false)
  })

  it('writes every change back, but never the search text', () => {
    const { result } = renderHook(() => useIdePrefs())
    act(() => {
      result.current.setRailHidden(true)
      result.current.setCollapsed(new Set(['repo']))
      result.current.setFilters((f) => ({ ...f, query: 'secret' }))
    })
    const saved = JSON.parse(window.localStorage.getItem(PREFS_KEY) ?? '{}')
    expect(saved.railHidden).toBe(true)
    expect(saved.collapsed).toEqual(['repo'])
    expect(JSON.stringify(saved)).not.toContain('secret')
    const again = renderHook(() => useIdePrefs())
    expect(again.result.current.railHidden).toBe(true)
    expect(again.result.current.filters.query).toBe('')
  })
})

describe('useIdeData', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    socket.ring = null
    chat.listSessions.mockResolvedValue(partial([session('s1')]))
    harness.listRunners.mockResolvedValue([makeRunner({ id: 'r1' })])
    agents.listMyAgents.mockResolvedValue(partial({ items: [{ slug: 'ada' }] }))
  })
  afterEach(() => {
    cleanup()
    vi.useRealTimers()
  })

  it('loads sessions (to the list ceiling), runners and agents', async () => {
    const { result } = renderHook(() => useIdeData('active'))
    await waitFor(() => expect(result.current.loading).toBe(false))
    expect(chat.listSessions).toHaveBeenCalledWith('active', { limit: 500, reply: true })
    expect(result.current.sessions.map((s) => s.id)).toEqual(['s1'])
    expect(result.current.runners).toHaveLength(1)
    await waitFor(() => expect(result.current.agents).toHaveLength(1))
  })

  it('keeps the last good list through one dropped poll, and says so after three in a row', async () => {
    const { result } = renderHook(() => useIdeData('active'))
    await waitFor(() => expect(result.current.loading).toBe(false))
    chat.listSessions.mockRejectedValue(new Error('Failed to fetch'))
    for (let i = 1; i < ERROR_AFTER_FAILURES; i++) {
      await act(async () => {
        await result.current.refresh()
      })
      expect(result.current.error).toBeNull()
      expect(result.current.sessions.map((s) => s.id)).toEqual(['s1'])
    }
    await act(async () => {
      await result.current.refresh()
    })
    expect(result.current.error).toBe('Failed to fetch')
  })

  it('reports a failed session read and keeps runners', async () => {
    chat.listSessions.mockRejectedValue(new Error('down'))
    const { result } = renderHook(() => useIdeData('all'))
    await waitFor(() => expect(result.current.error).toBe('down'))
    expect(result.current.runners).toHaveLength(1)
  })

  const runnerFrame = (status: string) => ({ type: 'supervisor.runner', runner: { id: 'r1', status } })
  const sessionsFrame = (ids: string[]) => ({ type: 'supervisor.sessions', sessions: ids.map((id) => ({ id })) })

  it('a doorbell ring refetches, at most once per window', async () => {
    const { result } = renderHook(() => useIdeData('active'))
    await waitFor(() => expect(result.current.loading).toBe(false))
    vi.useFakeTimers()
    const calls = chat.listSessions.mock.calls.length
    act(() => {
      socket.ring?.(sessionsFrame(['a']))
      socket.ring?.(sessionsFrame(['a', 'b']))
      socket.ring?.(sessionsFrame(['b']))
    })
    await act(async () => { await vi.advanceTimersByTimeAsync(DOORBELL_MIN_MS) })
    expect(chat.listSessions.mock.calls.length).toBe(calls + 1)
  })

  it('a heartbeat or an unchanged session push rings nothing; a changed session list skips the fleet read', async () => {
    const { result } = renderHook(() => useIdeData('active'))
    await waitFor(() => expect(result.current.loading).toBe(false))
    vi.useFakeTimers()
    act(() => socket.ring?.(runnerFrame('online')))
    await act(async () => { await vi.advanceTimersByTimeAsync(DOORBELL_MIN_MS) })
    const sessions = chat.listSessions.mock.calls.length
    const fleet = harness.listRunners.mock.calls.length
    act(() => {
      socket.ring?.(runnerFrame('online'))
      socket.ring?.({ type: 'supervisor.waiting', agent: 'ada', waiting_count: 2 })
    })
    await act(async () => { await vi.advanceTimersByTimeAsync(DOORBELL_MIN_MS) })
    expect(chat.listSessions.mock.calls.length).toBe(sessions)
    act(() => socket.ring?.(sessionsFrame(['s1'])))
    await act(async () => { await vi.advanceTimersByTimeAsync(DOORBELL_MIN_MS) })
    expect(chat.listSessions.mock.calls.length).toBe(sessions + 1)
    expect(harness.listRunners.mock.calls.length).toBe(fleet)
    act(() => socket.ring?.(sessionsFrame(['s1'])))
    await act(async () => { await vi.advanceTimersByTimeAsync(DOORBELL_MIN_MS) })
    expect(chat.listSessions.mock.calls.length).toBe(sessions + 1)
    act(() => socket.ring?.(runnerFrame('offline')))
    await act(async () => { await vi.advanceTimersByTimeAsync(DOORBELL_MIN_MS) })
    expect(harness.listRunners.mock.calls.length).toBe(fleet + 1)
  })

  it('frameChange: a doorbell rings once per changed report, not on a repeat', () => {
    const seen: FrameMemo = { status: new Map(), sessions: null }
    const bell = (at: string) => ({ type: 'supervisor.sessions', runner: 'r1', changed_at: at })
    expect(frameChange(bell('2026-12-18T05:00:00Z'), seen)).toBe('sessions')
    expect(frameChange(bell('2026-12-18T05:00:00Z'), seen)).toBe('none')
    expect(frameChange(bell('2026-12-18T05:00:10Z'), seen)).toBe('sessions')
  })

  it('frameChange: a status change or a reconnect re-reads everything', () => {
    const seen: FrameMemo = { status: new Map(), sessions: null }
    expect(frameChange(runnerFrame('online'), seen)).toBe('all')
    expect(frameChange(runnerFrame('online'), seen)).toBe('none')
    expect(frameChange({ type: 'supervisor.snapshot', runners: [{ id: 'r1', status: 'online' }] }, seen)).toBe('all')
    expect(frameChange(runnerFrame('online'), seen)).toBe('none')
    expect(frameChange({ type: 'something.new' }, seen)).toBe('all')
  })

  it('says a relayed delete went unconfirmed, then takes it back once it lands', async () => {
    const { result } = renderHook(() => useIdeData('active'))
    await waitFor(() => expect(result.current.loading).toBe(false))
    // Asked long ago: the next report that still lists it calls it stuck.
    act(() => result.current.setClosing({ s1: 0 }))
    await act(async () => { await result.current.refresh() })
    expect(result.current.note).toEqual({ text: UNCONFIRMED_DELETE, error: true })
    chat.listSessions.mockResolvedValue([])
    await act(async () => { await result.current.refresh() })
    expect(result.current.note).toEqual({ text: 'Deleted', error: false })
  })

  it('replaces "Deleting…" with "Deleted" once the runner retires the row', async () => {
    const { result } = renderHook(() => useIdeData('active'))
    await waitFor(() => expect(result.current.loading).toBe(false))
    act(() => result.current.trackClose(['s1'], 'Deleting “IDE” on jj-mbp-cdp…', 'Deleted “IDE”'))
    expect(result.current.note?.text).toBe('Deleting “IDE” on jj-mbp-cdp…')
    expect(Object.keys(result.current.closing)).toEqual(['s1'])
    // Still listed: the line keeps saying it is in hand.
    await act(async () => { await result.current.refresh() })
    expect(result.current.note?.text).toBe('Deleting “IDE” on jj-mbp-cdp…')
    // The runner's report retires it: the line says so, and nothing is pending.
    chat.listSessions.mockResolvedValue([])
    await act(async () => { await result.current.refresh() })
    expect(result.current.note).toEqual({ text: 'Deleted “IDE”', error: false })
    expect(result.current.closing).toEqual({})
  })

  it('says several deletes are done only when the last of them is', async () => {
    const row = (id: string) => ({ id, status: 'active' })
    chat.listSessions.mockResolvedValue(partial([row('s1'), row('s2')]))
    const { result } = renderHook(() => useIdeData('active'))
    await waitFor(() => expect(result.current.loading).toBe(false))
    act(() => result.current.trackClose(['s1', 's2'], 'Deleting 2…', 'Deleted both'))
    chat.listSessions.mockResolvedValue(partial([row('s2')]))
    await act(async () => { await result.current.refresh() })
    expect(result.current.note?.text).toBe('Deleting 2…')
    chat.listSessions.mockResolvedValue([])
    await act(async () => { await result.current.refresh() })
    expect(result.current.note).toEqual({ text: 'Deleted both', error: false })
  })

  it('a delete the runner never confirms turns "Deleting…" into an error, not a standing line', async () => {
    const { result } = renderHook(() => useIdeData('active'))
    await waitFor(() => expect(result.current.loading).toBe(false))
    vi.useFakeTimers({ toFake: ['Date'] })
    act(() => result.current.trackClose(['s1'], 'Deleting “IDE” on jj-mbp-cdp…', 'Deleted “IDE”'))
    vi.setSystemTime(Date.now() + 46_000)
    await act(async () => { await result.current.refresh() })
    expect(result.current.note).toEqual({ text: UNCONFIRMED_DELETE, error: true })
    expect(result.current.closing).toEqual({})
  })

  it('a different line written since is left alone when the delete lands', async () => {
    const { result } = renderHook(() => useIdeData('active'))
    await waitFor(() => expect(result.current.loading).toBe(false))
    act(() => result.current.trackClose(['s1'], 'Deleting…', 'Deleted “IDE”'))
    act(() => result.current.setNote({ text: 'Archived “other”', error: false }))
    chat.listSessions.mockResolvedValue([])
    await act(async () => { await result.current.refresh() })
    expect(result.current.note).toEqual({ text: 'Archived “other”', error: false })
  })
})
