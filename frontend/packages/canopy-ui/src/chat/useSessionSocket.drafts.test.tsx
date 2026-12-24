// @vitest-environment jsdom
import { act, renderHook } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { Draft } from './protocol'
import { DRAFT, FakeSocket, installFakeSocket, snapshot } from './testing'
import { useSessionSocket } from './useSessionSocket'

/** A person's own draft: who sees it while they type, and whether it leaves the browser. */

installFakeSocket({ fakeTimers: true })

// Stable, as a real caller's is: a new function every render re-keys `connect`
// and opens a fresh socket.
const wsUrl = () => 'wss://h/x'

// A minimal, real Storage-shaped fake — the hook reads/writes it through
// `defaultDraftStorage()` (which returns `window.localStorage`), so replacing
// the global is how a remount is proven to persist across.
function fakeLocalStorage() {
  const map = new Map<string, string>()
  return {
    getItem: (k: string) => map.get(k) ?? null,
    setItem: (k: string, v: string) => void map.set(k, v),
    removeItem: (k: string) => void map.delete(k),
    clear: () => map.clear(),
  }
}

let storage: ReturnType<typeof fakeLocalStorage>

beforeEach(() => {
  storage = fakeLocalStorage()
  vi.stubGlobal('localStorage', storage)
})

function connectedWith(presence: number[], opts: { localDrafts?: boolean } = {}) {
  const hook = renderHook(() => useSessionSocket({ sessionId: 's1', wsUrl, ...opts }))
  act(() => {
    FakeSocket.last.onopen?.()
    FakeSocket.last.receive(snapshot({ presence_user_ids: presence }))
  })
  return hook
}

const setVisibilityFrames = () => FakeSocket.last.frames('draft.set_visibility')

/** Per-person typing visibility: a person chooses how their own in-progress
 *  message appears to others (live / typing / hidden). The mode is its OWN
 *  idempotent, unversioned frame (`draft.set_visibility`) — never a field on
 *  the version-guarded `draft.update` keystroke frame, which is exactly what
 *  let a stale keystroke echo race a mode change and downgrade it
 *  server-side (canopy-ui#… "hidden->live->hidden" regression). The hook
 *  holds the choice, persists it per browser, and applies it unconditionally
 *  both ways: every explicit choice reaches the server regardless of
 *  presence or body, and a `draft.updated` echo's visibility is adopted
 *  unconditionally (only an explicit choice — here, another tab, or another
 *  device — ever changes it server-side, so last-choice-wins is simply
 *  correct). */
describe("typingVisibility", () => {
  it("defaults to live", () => {
    const hook = connectedWith([1, 2])
    expect(hook.result.current.typingVisibility).toBe("live")
  })

  it("persists the mode across a remount", () => {
    const first = connectedWith([1, 2])
    act(() => first.result.current.setTypingVisibility("hidden"))
    first.unmount()

    const second = connectedWith([1, 2])
    expect(second.result.current.typingVisibility).toBe("hidden")
  })

  it("choosing a mode sends draft.set_visibility, presence or not, body or not", () => {
    // No gate at all: it's one tiny idempotent frame, unconditional
    // server-side too — there is nothing left to gate on.
    const alone = connectedWith([1])
    act(() => alone.result.current.setTypingVisibility("hidden"))
    expect(setVisibilityFrames()).toEqual([{ action: "draft.set_visibility", data: { visibility: "hidden" } }])
  })

  it("a keystroke's draft.update never carries a visibility field", () => {
    const hook = connectedWith([1, 2])
    act(() => hook.result.current.setTypingVisibility("typing"))
    act(() => hook.result.current.updateDraft("hello"))
    act(() => vi.advanceTimersByTime(200))
    const last = FakeSocket.last.frames("draft.update").at(-1)!
    expect(last.data).toEqual({ version: 1, body: "hello" })
  })

  it("adopts a mode carried on my own draft.updated frame (other-tab sync)", () => {
    const hook = connectedWith([1, 2])
    expect(hook.result.current.typingVisibility).toBe("live")
    act(() =>
      FakeSocket.last.receive({
        event: "draft.updated",
        data: { ...DRAFT, visibility: "hidden" },
      }),
    )
    expect(hook.result.current.typingVisibility).toBe("hidden")
    expect(storage.getItem("canopy.chat.typingVisibility")).toBe("hidden")
  })

  it("adopts a LOOSENING carried on my own draft.updated frame too — last choice wins", () => {
    // The mode can only ever change server-side via an explicit choice now
    // (this tab, another tab, or another device), so a looser echo is a real
    // choice made elsewhere, not a stale race — it must be adopted exactly
    // like a tightening one.
    const hook = connectedWith([1, 2])
    act(() => hook.result.current.setTypingVisibility("hidden"))
    act(() =>
      FakeSocket.last.receive({
        event: "draft.updated",
        data: { ...DRAFT, visibility: "live" },
      }),
    )
    expect(hook.result.current.typingVisibility).toBe("live")
    expect(storage.getItem("canopy.chat.typingVisibility")).toBe("live")
  })

  // -- the connect snapshot: the SERVER's stored mode is the truth --
  //
  // A device with nothing stored (fresh phone, private window, blocked or
  // partitioned storage — the embedded widget in a third-party iframe) only
  // has a DEFAULT, and a default is not a choice: pushing it would expose
  // words its author hid from another device. Only a choice made while this
  // socket could not carry it (pending) is sent on connect.

  const ownSnapshot = (active_draft: Draft | null) => snapshot({ active_draft, presence_user_ids: [1, 2] })

  it("a fresh device adopts the server's mode off the snapshot and sends nothing", () => {
    // Nothing stored: the local value is only the "live" default.
    const hook = renderHook(() => useSessionSocket({ sessionId: "s1", wsUrl }))
    act(() => {
      FakeSocket.last.onopen?.()
      FakeSocket.last.receive(ownSnapshot({ ...DRAFT, body: "x", visibility: "hidden" }))
    })
    expect(setVisibilityFrames()).toEqual([])
    expect(hook.result.current.typingVisibility).toBe("hidden")
    expect(storage.getItem("canopy.chat.typingVisibility")).toBe("hidden")
  })

  it("a stale stored mode yields to the server's on connect, sending nothing", () => {
    storage.setItem("canopy.chat.typingVisibility", "live")
    const hook = renderHook(() => useSessionSocket({ sessionId: "s1", wsUrl }))
    act(() => {
      FakeSocket.last.onopen?.()
      FakeSocket.last.receive(ownSnapshot({ ...DRAFT, visibility: "hidden" }))
    })
    expect(setVisibilityFrames()).toEqual([])
    expect(hook.result.current.typingVisibility).toBe("hidden")
    expect(storage.getItem("canopy.chat.typingVisibility")).toBe("hidden")
  })

  it("a choice made while the socket was closed is sent once on the snapshot, then cleared", () => {
    const hook = renderHook(() => useSessionSocket({ sessionId: "s1", wsUrl }))
    FakeSocket.last.readyState = 0; // CONNECTING
    act(() => hook.result.current.setTypingVisibility("hidden"))
    expect(setVisibilityFrames()).toEqual([])
    act(() => {
      FakeSocket.last.readyState = 1
      FakeSocket.last.onopen?.()
      FakeSocket.last.receive(ownSnapshot({ ...DRAFT, visibility: "live" }))
    })
    expect(setVisibilityFrames()).toEqual([
      { action: "draft.set_visibility", data: { visibility: "hidden" } },
    ])
    expect(hook.result.current.typingVisibility).toBe("hidden")
    // Pending is spent: a later snapshot (a reconnect) sends nothing more,
    // and a server mode that disagrees then is simply adopted.
    act(() => FakeSocket.last.receive(ownSnapshot({ ...DRAFT, visibility: "hidden" })))
    expect(setVisibilityFrames()).toHaveLength(1)
  })

  it("a choice made after open but before the first snapshot is pending too", () => {
    const hook = renderHook(() => useSessionSocket({ sessionId: "s1", wsUrl }))
    act(() => FakeSocket.last.onopen?.())
    act(() => hook.result.current.setTypingVisibility("typing"))
    expect(setVisibilityFrames()).toEqual([])
    act(() => FakeSocket.last.receive(ownSnapshot({ ...DRAFT, visibility: "hidden" })))
    expect(setVisibilityFrames()).toEqual([
      { action: "draft.set_visibility", data: { visibility: "typing" } },
    ])
    expect(hook.result.current.typingVisibility).toBe("typing")
  })

  it("a choice made while connected is sent immediately and leaves nothing pending", () => {
    const hook = renderHook(() => useSessionSocket({ sessionId: "s1", wsUrl }))
    act(() => {
      FakeSocket.last.onopen?.()
      FakeSocket.last.receive(ownSnapshot({ ...DRAFT, visibility: "live" }))
    })
    act(() => hook.result.current.setTypingVisibility("hidden"))
    expect(setVisibilityFrames()).toHaveLength(1)
    act(() => FakeSocket.last.receive(ownSnapshot({ ...DRAFT, visibility: "hidden" })))
    expect(setVisibilityFrames()).toHaveLength(1)
  })

  it("a viewer or contact (no own draft) never sends set_visibility", () => {
    const hook = renderHook(() => useSessionSocket({ sessionId: "s1", wsUrl }))
    FakeSocket.last.readyState = 0
    act(() => hook.result.current.setTypingVisibility("hidden")); // pending
    act(() => {
      FakeSocket.last.readyState = 1
      FakeSocket.last.onopen?.()
      FakeSocket.last.receive(ownSnapshot(null))
    })
    act(() => hook.result.current.setTypingVisibility("typing")); // while open
    expect(setVisibilityFrames()).toEqual([])
    expect(hook.result.current.typingVisibility).toBe("typing")
  })

  it("a draft_version_mismatch never touches the mode", () => {
    const hook = connectedWith([1, 2])
    act(() => hook.result.current.setTypingVisibility("hidden"))
    act(() => hook.result.current.updateDraft("secret"))
    act(() => vi.advanceTimersByTime(200))

    act(() =>
      FakeSocket.last.receive({
        event: "session.error",
        data: {
          code: "draft_version_mismatch",
          message: "Draft changed since your last edit.",
          detail: { current_version: 2, current_body: "secret" },
        },
      }),
    )

    // No automatic resend of anything mode-related — a body conflict has
    // nothing to do with the mode any more.
    expect(hook.result.current.typingVisibility).toBe("hidden")
    expect(setVisibilityFrames()).toHaveLength(1); // only the explicit choice above
  })
})

/**
 * `localDrafts`: a conversation whose words the server must not hold (canopy's private
 * conversations) keeps its draft in the browser — no `draft.update`, even with someone
 * else present — and the text still reaches the server inside the send.
 */
describe("localDrafts", () => {
  it("never mirrors keystrokes, with someone else present; the send carries the text", () => {
    const hook = connectedWith([1, 2], { localDrafts: true })
    act(() => hook.result.current.updateDraft("patient Amina"))
    act(() => vi.advanceTimersByTime(2000))
    expect(FakeSocket.last.frames("draft.update")).toEqual([])
    act(() => hook.result.current.sendChat("patient Amina"))
    expect(FakeSocket.last.frames("chat.send")[0].data.text).toBe("patient Amina")
  })

  it("an ordinary conversation still co-edits with someone present", () => {
    const hook = connectedWith([1, 2])
    act(() => hook.result.current.updateDraft("hello"))
    act(() => vi.advanceTimersByTime(2000))
    expect(FakeSocket.last.frames("draft.update").length).toBeGreaterThan(0)
  })
})
