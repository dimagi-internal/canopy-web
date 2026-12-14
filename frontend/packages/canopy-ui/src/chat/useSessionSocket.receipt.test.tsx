// @vitest-environment jsdom
import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { useSessionSocket } from './useSessionSocket'

/**
 * A send must never vanish. A phone resuming from the background can hold a
 * socket that reads OPEN but delivers nothing, and without a receipt the composer
 * would clear, no line would appear, and the prompt would be simply gone.
 */

class FakeSocket {
  static OPEN = 1
  static last: FakeSocket | null = null
  sent: string[] = []
  onopen: (() => void) | null = null
  onmessage: ((e: { data: string }) => void) | null = null
  onclose: (() => void) | null = null
  onerror: (() => void) | null = null
  readyState = 1
  constructor(public url: string) {
    FakeSocket.last = this
  }
  send(data: string) {
    this.sent.push(data)
  }
  close() {}
  receive(frame: unknown) {
    this.onmessage?.({ data: JSON.stringify(frame) })
  }
}

const DRAFT = { id: 'd1', slot: 'next', status: 'open', body: '', version: 1, last_editor: 0, last_edit_at: '' }
const SNAPSHOT = {
  event: 'session.state',
  data: { messages: [], active_draft: DRAFT, participants: [], presence_user_ids: [], current_user_id: 1 },
}

beforeEach(() => {
  vi.useFakeTimers()
  vi.stubGlobal('WebSocket', FakeSocket)
})
afterEach(() => {
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

// Stable, as a real caller's is: a new function every render re-keys `connect`
// and opens a fresh socket, which would hide what the first one was sent.
const wsUrl = () => 'wss://h/x'

function user(resendOverHttp?: (text: string, clientId: string) => Promise<unknown>) {
  const hook = renderHook(() =>
    useSessionSocket({ sessionId: 's1', wsUrl, resendOverHttp }),
  )
  act(() => {
    FakeSocket.last!.onopen?.()
    FakeSocket.last!.receive(SNAPSHOT)
  })
  return hook
}

function sentSend() {
  const frame = FakeSocket.last!.sent.map((f) => JSON.parse(f)).find((f) => f.action === 'chat.send')
  return frame?.data as { client_id: string; text: string }
}

describe('a send carries its own text and waits for a receipt', () => {
  it('shows the line at once as pending, and sends the text with a client_id', () => {
    const hook = user()
    act(() => hook.result.current.updateDraft('deploy it'))
    act(() => hook.result.current.sendChat())
    const row = hook.result.current.state.messages.at(-1)!
    expect(row.plaintext).toBe('deploy it')
    expect(row.status).toBe('pending')
    expect(sentSend().text).toBe('deploy it')
    expect(sentSend().client_id).toBeTruthy()
  })

  it('sends the text it is handed even when no keystroke reached the hook', () => {
    // A composer restored from storage on load has never called updateDraft.
    const hook = user()
    act(() => hook.result.current.sendChat('restored from last time'))
    expect(sentSend().text).toBe('restored from last time')
  })

  it('the receipt confirms the SAME row rather than adding a second', () => {
    const hook = user()
    act(() => hook.result.current.updateDraft('deploy it'))
    act(() => hook.result.current.sendChat())
    act(() => FakeSocket.last!.receive({
      event: 'draft.committed',
      data: { draft_id: 'd1', user_message_id: 'transient:abc', client_id: sentSend().client_id },
    }))
    const users = hook.result.current.state.messages.filter((m) => m.role === 'user')
    expect(users).toHaveLength(1)
    expect(users[0].status).toBe('complete')
  })

  it('no receipt: resent over HTTP under the SAME client_id, so it is one turn', async () => {
    const resend = vi.fn().mockResolvedValue({})
    const hook = user(resend)
    act(() => hook.result.current.updateDraft('deploy it'))
    act(() => hook.result.current.sendChat())
    await act(async () => {
      vi.advanceTimersByTime(5_000)
      await Promise.resolve()
    })
    expect(resend).toHaveBeenCalledWith('deploy it', sentSend().client_id)
    expect(hook.result.current.state.messages.at(-1)?.status).toBe('complete')
  })

  it('a socket that closes before the receipt resends at once', async () => {
    const resend = vi.fn().mockResolvedValue({})
    const hook = user(resend)
    act(() => hook.result.current.updateDraft('deploy it'))
    act(() => hook.result.current.sendChat())
    await act(async () => {
      FakeSocket.last!.onclose?.()
      await Promise.resolve()
    })
    expect(resend).toHaveBeenCalledTimes(1)
  })

  it('if the resend fails too, the words stay on screen marked not sent', async () => {
    const hook = user(vi.fn().mockRejectedValue(new Error('offline')))
    act(() => hook.result.current.updateDraft('keep me'))
    act(() => hook.result.current.sendChat())
    await act(async () => {
      vi.advanceTimersByTime(5_000)
      await Promise.resolve()
      await Promise.resolve()
    })
    const row = hook.result.current.state.messages.at(-1)!
    expect(row.plaintext).toBe('keep me')
    expect(row.status).toBe('error')
    expect(row.error_detail).toMatch(/Not sent/)
  })

  it('a reconnect snapshot that does not hold the line yet keeps it on screen', () => {
    const hook = user()
    act(() => hook.result.current.updateDraft('queued behind a running turn'))
    act(() => hook.result.current.sendChat())
    act(() => FakeSocket.last!.receive({
      event: 'draft.committed',
      data: { draft_id: 'd1', user_message_id: 'transient:abc', client_id: sentSend().client_id },
    }))
    // Reconnect: the snapshot has no row for it yet (the agent has not read it).
    act(() => FakeSocket.last!.receive(SNAPSHOT))
    expect(hook.result.current.state.messages.map((m) => m.plaintext)).toEqual([
      'queued behind a running turn',
    ])
    // And once the transcript has it, the snapshot's copy wins: one row.
    act(() => FakeSocket.last!.receive({
      ...SNAPSHOT,
      data: {
        ...SNAPSHOT.data,
        messages: [{
          id: 'm9', turn_index: 90001, role: 'user', content: {}, plaintext: 'queued behind a running turn',
          status: 'complete', error_detail: null, started_at: null, completed_at: null, created_at: '',
        }],
      },
    }))
    expect(hook.result.current.state.messages).toHaveLength(1)
    expect(hook.result.current.state.messages[0].id).toBe('m9')
  })

  it('a send with a file meets its snapshot echo, attachment note and all', () => {
    const hook = user()
    act(() => hook.result.current.updateDraft('got this error: [Image #1]'))
    act(() => hook.result.current.sendChat())
    act(() => FakeSocket.last!.receive({
      event: 'draft.committed',
      data: { draft_id: 'd1', user_message_id: 'transient:abc', client_id: sentSend().client_id },
    }))
    // The transcript echoes what was typed plus the runner's attachment note,
    // run together on one line; a reconnect snapshot holds that copy.
    act(() => FakeSocket.last!.receive({
      ...SNAPSHOT,
      data: {
        ...SNAPSHOT.data,
        messages: [{
          id: 'm9', turn_index: 90001, role: 'user', content: {},
          plaintext: 'got this error: [Image #1]The user attached the following file. Read it with the Read tool '
            + 'before replying:- [Image #1] /tmp/1-image.png',
          status: 'complete', error_detail: null, started_at: null, completed_at: null, created_at: '',
        }, {
          id: 'm10', turn_index: 90002, role: 'assistant', content: {}, plaintext: 'Looking at it.',
          status: 'complete', error_detail: null, started_at: null, completed_at: null, created_at: '',
        }],
      },
    }))
    // One row for the line, above its reply — not a second copy at the bottom.
    expect(hook.result.current.state.messages.map((m) => m.id)).toEqual(['m9', 'm10'])
  })

  it('a line the agent already read is not carried below its own reply', () => {
    const hook = user()
    act(() => hook.result.current.updateDraft('can you check the jj runner'))
    act(() => hook.result.current.sendChat())
    // The agent reads it: the transcript echo gives the row its durable id.
    act(() => FakeSocket.last!.receive({
      event: 'chat.user_message',
      data: { message_id: 'm1', turn_index: 74688, plaintext: 'can you check the jj runner' },
    }))
    // A reconnect snapshot is only the TAIL: a long reply's tool rows pushed
    // the line above the window, so the snapshot holds just the reply.
    const reply = {
      id: 'm2', turn_index: 90048, role: 'assistant', content: {}, plaintext: 'Yes, checking now.',
      status: 'complete', error_detail: null, started_at: null, completed_at: null, created_at: '',
    }
    act(() => FakeSocket.last!.receive({ ...SNAPSHOT, data: { ...SNAPSHOT.data, messages: [reply] } }))
    expect(hook.result.current.state.messages.map((m) => m.id)).toEqual(['m2'])
  })

  it('a line the server says has landed is not carried below its reply, echo matched or not', () => {
    // This page never matched the live echo (the turn was long, or the echo
    // came while the page was elsewhere), so the row is still "unconfirmed".
    // The snapshot is only the tail and holds just the reply. Its `queued` is
    // the server's word that the line has landed: nothing is waiting.
    const hook = user()
    act(() => hook.result.current.updateDraft('stop all calls to ACE'))
    act(() => hook.result.current.sendChat())
    act(() => FakeSocket.last!.receive({
      event: 'draft.committed',
      data: { draft_id: 'd1', user_message_id: 'transient:abc', client_id: sentSend().client_id },
    }))
    const reply = {
      id: 'm2', turn_index: 90048, role: 'assistant', content: {}, plaintext: 'Built an agent hold.',
      status: 'complete', error_detail: null, started_at: null, completed_at: null, created_at: '',
    }
    act(() => FakeSocket.last!.receive({
      ...SNAPSHOT, data: { ...SNAPSHOT.data, messages: [reply], queued: [] },
    }))
    expect(hook.result.current.state.messages.map((m) => m.id)).toEqual(['m2'])
  })

  it('a line the server still lists as waiting is kept across a reconnect', () => {
    const hook = user()
    act(() => hook.result.current.updateDraft('queued behind a running turn'))
    act(() => hook.result.current.sendChat())
    const clientId = sentSend().client_id
    act(() => FakeSocket.last!.receive({
      event: 'draft.committed',
      data: { draft_id: 'd1', user_message_id: 'transient:abc', client_id: clientId },
    }))
    act(() => FakeSocket.last!.receive({
      ...SNAPSHOT,
      data: {
        ...SNAPSHOT.data,
        queued: [{ turn_id: 't1', client_id: clientId, author: null, text: 'queued behind a running turn',
                   sent_at: '', state: 'queued' }],
      },
    }))
    expect(hook.result.current.state.messages.map((m) => m.plaintext)).toEqual([
      'queued behind a running turn',
    ])
  })
})

describe('a send the server refuses with a reason', () => {
  it('is marked not sent with that reason at once, told to the host, and never resent', async () => {
    const resend = vi.fn().mockResolvedValue({})
    const onSendRefused = vi.fn()
    const hook = renderHook(() =>
      useSessionSocket({ sessionId: 's1', wsUrl, resendOverHttp: resend, onSendRefused }))
    act(() => {
      FakeSocket.last!.onopen?.()
      FakeSocket.last!.receive(SNAPSHOT)
    })
    act(() => hook.result.current.sendChat('look'))
    const { client_id } = sentSend()
    act(() => FakeSocket.last!.receive({
      event: 'session.error', data: { code: 'caller_conversation', message: "this is Otto's", detail: { client_id } },
    }))
    await act(async () => {
      vi.advanceTimersByTime(10_000)
      await Promise.resolve()
    })
    expect(resend).not.toHaveBeenCalled()
    const row = hook.result.current.state.messages.at(-1)!
    expect([row.status, row.error_detail]).toEqual(['error', "Not sent: this is Otto's"])
    expect(onSendRefused).toHaveBeenCalledWith({ code: 'caller_conversation', text: 'look', clientId: client_id })
  })
})
