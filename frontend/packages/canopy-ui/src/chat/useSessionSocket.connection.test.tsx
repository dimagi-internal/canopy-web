// @vitest-environment jsdom
import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { FakeSocket, installFakeSocket, snapshot } from './testing'
import { RECONNECT_DELAYS_MS, STALE_SOCKET_MS, useSessionSocket, withAguiProtocol } from './useSessionSocket'

/** Opening, refusing, dropping and reopening the socket, and the URL it really opens. */

installFakeSocket({ fakeTimers: true })

// Stable, as a real caller's is: a new function every render re-keys `connect`
// and opens a fresh socket.
const wsUrl = () => 'wss://h/x'

describe('synced', () => {
  it('is false from open until the snapshot lands, then true', () => {
    const hook = renderHook(() => useSessionSocket({ sessionId: 's1', wsUrl }))
    const ws = FakeSocket.last
    act(() => ws.onopen?.())
    expect(hook.result.current.connected).toBe(true)
    expect(hook.result.current.synced).toBe(false)
    act(() => ws.receive(snapshot()))
    expect(hook.result.current.synced).toBe(true)
  })
})

describe('a refused connection', () => {
  // A close canopy MEANS (4003 not yours to open, 4004 no such conversation) is an
  // answer, not a dropped line: the hook stops asking and says so, instead of a
  // chat that reads "Reconnecting…" over an empty transcript forever.

  it.each([4003, 4004])('stops reconnecting on %i and reports it', async (code) => {
    const { result } = renderHook(() => useSessionSocket({ sessionId: 's1', wsUrl }))
    expect(result.current.refused).toBeNull()
    await act(async () => {
      FakeSocket.opened[0].onclose?.({ code })
      await vi.runAllTimersAsync()
    })
    expect(FakeSocket.opened).toHaveLength(1)
    expect(result.current.refused).toEqual({ code, reason: '' })
    expect(result.current.connected).toBe(false)
  })

  it("carries the server's reason when it said one before closing", async () => {
    const { result } = renderHook(() => useSessionSocket({ sessionId: 's1', wsUrl }))
    await act(async () => {
      const ws = FakeSocket.opened[0]
      ws.onopen?.()
      ws.receive({ event: 'session.error', data: { code: 'needs_key', message: 'ask for the key' } })
      ws.onclose?.({ code: 4003 })
      await vi.runAllTimersAsync()
    })
    expect(result.current.refused).toEqual({ code: 4003, reason: 'ask for the key' })
  })

  it('still reconnects after an ordinary drop', async () => {
    const { result } = renderHook(() => useSessionSocket({ sessionId: 's1', wsUrl }))
    await act(async () => {
      FakeSocket.opened[0].onclose?.({ code: 1006 })
      await vi.runAllTimersAsync()
    })
    expect(FakeSocket.opened).toHaveLength(2)
    expect(result.current.refused).toBeNull()
  })
})

describe('reconnect backoff', () => {
  // A socket that keeps failing before it opens (the server answers the handshake
  // with a 500, which the browser reports as 1006) backs off to a minute, so one
  // broken conversation in an open tab cannot hammer the server on its own. A
  // socket that opened and then dropped starts the climb again from the bottom.
  // The middle of the ±50% jitter band: each wait is exactly its ladder step.
  beforeEach(() => void vi.spyOn(Math, 'random').mockReturnValue(0.5))
  afterEach(() => void vi.restoreAllMocks())

  /** Fail the newest socket before it opens, and report how long the hook waited. */
  async function failAndMeasure(): Promise<number> {
    const before = FakeSocket.opened.length
    await act(async () => {
      FakeSocket.opened[before - 1].onclose?.({ code: 1006 })
    })
    let waited = 0
    while (FakeSocket.opened.length === before) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1_000)
      })
      waited += 1_000
      if (waited > 120_000) throw new Error('never reconnected')
    }
    return waited
  }

  it('climbs to a minute while the handshake keeps failing, and stays there', async () => {
    renderHook(() => useSessionSocket({ sessionId: 's1', wsUrl }))
    const waits: number[] = []
    for (let i = 0; i < RECONNECT_DELAYS_MS.length + 2; i++) waits.push(await failAndMeasure())
    expect(waits).toEqual([...RECONNECT_DELAYS_MS, 60_000, 60_000])
    // Five minutes of a broken conversation is a handful of attempts, not dozens.
    expect(Math.max(...waits)).toBe(60_000)
  })

  it('starts again from a second once a socket has opened', async () => {
    renderHook(() => useSessionSocket({ sessionId: 's1', wsUrl }))
    for (let i = 0; i < 4; i++) await failAndMeasure()
    await act(async () => {
      FakeSocket.opened[FakeSocket.opened.length - 1].onopen?.()
    })
    expect(await failAndMeasure()).toBe(1_000)
  })
})

describe('an async socket URL', () => {
  // An async URL builder: a fresh one-time ticket per connection, so a token
  // never rides the socket URL (URLs land in access logs). A ticket works once,
  // so a reconnect must ask again rather than reuse the first URL.

  it('opens the socket once the ticket arrives, and asks again on reconnect', async () => {
    let n = 0
    const wsUrl = vi.fn(async () => `wss://h/ws/canopy-sessions/s1/?ticket=t${++n}`)
    renderHook(() => useSessionSocket({ sessionId: 's1', wsUrl }))
    await act(async () => { await Promise.resolve() })
    expect(FakeSocket.opened.map((s) => s.url)).toEqual(['wss://h/ws/canopy-sessions/s1/?ticket=t1'])

    await act(async () => {
      FakeSocket.opened[0].onclose?.()
      await vi.runAllTimersAsync()
    })
    expect(FakeSocket.opened.map((s) => s.url)).toEqual([
      'wss://h/ws/canopy-sessions/s1/?ticket=t1',
      'wss://h/ws/canopy-sessions/s1/?ticket=t2',
    ])
  })

  it('opens nothing for a session it has already left', async () => {
    let release: (url: string) => void = () => {}
    const wsUrl = () => new Promise<string>((resolve) => { release = resolve })
    const { unmount } = renderHook(() => useSessionSocket({ sessionId: 's1', wsUrl }))
    unmount()
    await act(async () => { release('wss://h/late'); await Promise.resolve() })
    expect(FakeSocket.opened).toHaveLength(0)
  })

  it('retries when fetching the ticket fails', async () => {
    let calls = 0
    const wsUrl = async () => {
      calls += 1
      if (calls === 1) throw new Error('network')
      return 'wss://h/ok'
    }
    renderHook(() => useSessionSocket({ sessionId: 's1', wsUrl }))
    await act(async () => { await vi.runAllTimersAsync() })
    expect(FakeSocket.opened.map((s) => s.url)).toEqual(['wss://h/ok'])
  })
})

describe('a socket that may have died without closing', () => {
  // A socket can stay open in name only — a window hidden for a while, a machine
  // that slept — with no close ever firing. The chat then kept its last state
  // ("Thinking…" over a finished reply). Coming back from that, the hook opens a
  // fresh socket, whose snapshot is the server's truth.
  let hidden = false
  function setHidden(value: boolean) {
    hidden = value
    document.dispatchEvent(new Event('visibilitychange'))
  }
  beforeEach(() => {
    hidden = false
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden })
  })

  function open() {
    renderHook(() => useSessionSocket({ sessionId: 's1', wsUrl }))
    act(() => FakeSocket.last.onopen?.())
  }

  it('is replaced when the page comes back after being hidden a while', () => {
    open()
    act(() => {
      setHidden(true)
      vi.setSystemTime(Date.now() + STALE_SOCKET_MS + 1000)
      setHidden(false)
    })
    expect(FakeSocket.opened).toHaveLength(2)
    expect(FakeSocket.opened[0].closed).toBe(true)
    // Its late close is ignored: no third socket from the old one's onclose.
    expect(FakeSocket.opened[0].onclose).toBeNull()
  })

  it('is kept across a short glance away', () => {
    open()
    act(() => {
      setHidden(true)
      vi.setSystemTime(Date.now() + 2000)
      setHidden(false)
    })
    expect(FakeSocket.opened).toHaveLength(1)
  })

  it('is replaced when the page’s timers stalled (the machine slept)', () => {
    open()
    act(() => {
      // The heartbeat fires once, then the next one comes a sleep later.
      vi.advanceTimersByTime(20_000)
      vi.setSystemTime(Date.now() + STALE_SOCKET_MS + 1000)
      vi.advanceTimersByTime(20_000)
    })
    expect(FakeSocket.opened).toHaveLength(2)
  })

  it('is replaced when the network comes back', () => {
    open()
    act(() => { window.dispatchEvent(new Event('online')) })
    expect(FakeSocket.opened).toHaveLength(2)
  })
})

// These open a socket and read its URL: the hook puts the flag on the PATH it
// hands the caller's URL builder, and some builders ignore their path.
describe('the flag survives whatever URL the caller builds', () => {
  it('with a builder that uses the path it is given', () => {
    renderHook(() =>
      useSessionSocket({ sessionId: 's1', wsUrl: (p) => `wss://h/${p}`, protocol: 'ag-ui' }),
    )
    expect(FakeSocket.last.url).toBe('wss://h/ws/canopy-sessions/s1/?protocol=ag-ui')
  })

  it('with a builder that IGNORES its path — canopy-web’s widget', () => {
    // `() => client.sessionSocketUrl(sessionId)`: the widget's real shape.
    renderHook(() =>
      useSessionSocket({ sessionId: 's1', wsUrl: () => 'wss://h/ws/canopy-sessions/s1/', protocol: 'ag-ui' }),
    )
    expect(FakeSocket.last.url).toContain('protocol=ag-ui')
  })

  it('with a builder that carries its own token — ace-web', () => {
    // `buildCanopyWsUrl(base, id)` puts a token in the query, so the flag has
    // to JOIN the query rather than start a second one.
    renderHook(() =>
      useSessionSocket({ sessionId: 's1', wsUrl: () => 'wss://h/ws/canopy-sessions/s1/?token=abc', protocol: 'ag-ui' }),
    )
    expect(FakeSocket.last.url).toBe('wss://h/ws/canopy-sessions/s1/?token=abc&protocol=ag-ui')
  })

  it('asks for nothing when the caller asks for nothing', () => {
    // The default is canopy's own frames, which is what an un-upgraded consumer
    // must keep getting.
    renderHook(() => useSessionSocket({ sessionId: 's1', wsUrl: () => 'wss://h/x/?token=abc' }))
    expect(FakeSocket.last.url).toBe('wss://h/x/?token=abc')
  })
})

describe('withAguiProtocol', () => {
  it('does not add the flag twice', () => {
    expect(withAguiProtocol('wss://h/x/?protocol=ag-ui')).toBe('wss://h/x/?protocol=ag-ui')
  })

  it('leaves an empty URL empty — the caller’s "not yet"', () => {
    expect(withAguiProtocol('')).toBe('')
  })
})

describe('a server that answers in canopy frames anyway', () => {
  it('is understood, not decoded to nothing', () => {
    // Asked for AG-UI, got native: an old server, or a flag lost on the way.
    // Decoding these as AG-UI yields zero frames — a blank chat with no error.
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {})
    const onTitleUpdated = vi.fn()
    renderHook(() =>
      useSessionSocket({ sessionId: 's1', wsUrl: (p) => `wss://h/${p}`, protocol: 'ag-ui', onTitleUpdated }),
    )

    act(() => {
      FakeSocket.last.receive({
        event: 'session.title_updated',
        data: { title: 'Still readable' },
      })
    })

    expect(onTitleUpdated).toHaveBeenCalledTimes(1)
    expect(warn).toHaveBeenCalledTimes(1)
    warn.mockRestore()
  })

  it('still decodes real AG-UI events as AG-UI', () => {
    const onTitleUpdated = vi.fn()
    renderHook(() =>
      useSessionSocket({ sessionId: 's1', wsUrl: (p) => `wss://h/${p}`, protocol: 'ag-ui', onTitleUpdated }),
    )

    act(() => {
      FakeSocket.last.receive({
        type: 'STATE_DELTA',
        delta: [{ op: 'replace', path: '/title', value: 'Via AG-UI' }],
      })
    })

    expect(onTitleUpdated).toHaveBeenCalledTimes(1)
  })
})
