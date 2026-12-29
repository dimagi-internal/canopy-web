// @vitest-environment jsdom
import { act, renderHook, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { FakeSocket, installFakeSocket, makeMessage, snapshot } from './testing'
import { HOLD_SEND_MS } from './useSendReceipts'
import { useSessionSocket } from './useSessionSocket'

/**
 * A send must never vanish. A phone resuming from the background can hold a
 * socket that reads OPEN but delivers nothing, and without a receipt the composer
 * would clear, no line would appear, and the prompt would be simply gone.
 */

installFakeSocket()

// Stable, as a real caller's is: a new function every render re-keys `connect`
// and opens a fresh socket.
const wsUrl = () => 'wss://h/x'

type Options = Partial<Parameters<typeof useSessionSocket>[0]>

/** A signed-in person whose socket is open and has its snapshot. */
function user(resendOverHttp?: Options['resendOverHttp'], opts: Options = {}) {
  const hook = renderHook(() => useSessionSocket({ sessionId: 's1', wsUrl, resendOverHttp, ...opts }))
  act(() => {
    FakeSocket.last.onopen?.()
    FakeSocket.last.receive(snapshot())
  })
  return hook
}

function sentSend() {
  return FakeSocket.last.frames('chat.send')[0]?.data as { client_id: string; text: string }
}

/** A read-only principal — a canopy CONTACT — chats through the same hook: the
 *  message goes out over HTTP, the draft stays local, and nothing is written to
 *  the socket (which would refuse it). */
function contact(sendOverHttp = vi.fn().mockResolvedValue({})) {
  const hook = renderHook(() => useSessionSocket({ sessionId: 's1', wsUrl, sendOverHttp }))
  return { hook, sendOverHttp }
}

describe('a send carries its own text and waits for a receipt', () => {
  beforeEach(() => void vi.useFakeTimers())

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
    act(() => FakeSocket.last.receive({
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
    expect(resend).toHaveBeenCalledWith('deploy it', sentSend().client_id, expect.any(AbortSignal))
    expect(hook.result.current.state.messages.at(-1)?.status).toBe('complete')
  })

  it('a socket that closes before the receipt resends at once', async () => {
    const resend = vi.fn().mockResolvedValue({})
    const hook = user(resend)
    act(() => hook.result.current.updateDraft('deploy it'))
    act(() => hook.result.current.sendChat())
    await act(async () => {
      FakeSocket.last.onclose?.()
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
    act(() => FakeSocket.last.receive({
      event: 'draft.committed',
      data: { draft_id: 'd1', user_message_id: 'transient:abc', client_id: sentSend().client_id },
    }))
    // Reconnect: the snapshot has no row for it yet (the agent has not read it).
    act(() => FakeSocket.last.receive(snapshot()))
    expect(hook.result.current.state.messages.map((m) => m.plaintext)).toEqual([
      'queued behind a running turn',
    ])
    // And once the transcript has it, the snapshot's copy wins: one row.
    act(() => FakeSocket.last.receive(snapshot({
      messages: [makeMessage({ id: 'm9', turn_index: 90001, role: 'user', content: {}, plaintext: 'queued behind a running turn' })],
    })))
    expect(hook.result.current.state.messages).toHaveLength(1)
    expect(hook.result.current.state.messages[0].id).toBe('m9')
  })

  it('a send with a file meets its snapshot echo, attachment note and all', () => {
    const hook = user()
    act(() => hook.result.current.updateDraft('got this error: [Image #1]'))
    act(() => hook.result.current.sendChat())
    act(() => FakeSocket.last.receive({
      event: 'draft.committed',
      data: { draft_id: 'd1', user_message_id: 'transient:abc', client_id: sentSend().client_id },
    }))
    // The transcript echoes what was typed plus the runner's attachment note,
    // run together on one line; a reconnect snapshot holds that copy.
    act(() => FakeSocket.last.receive(snapshot({
      messages: [makeMessage({ id: 'm9', turn_index: 90001, role: 'user', content: {},
        plaintext: 'got this error: [Image #1]The user attached the following file. Read it with the Read tool '
          + 'before replying:- [Image #1] /tmp/1-image.png' }),
      makeMessage({ id: 'm10', turn_index: 90002, role: 'assistant', content: {}, plaintext: 'Looking at it.' })],
    })))
    // One row for the line, above its reply — not a second copy at the bottom.
    expect(hook.result.current.state.messages.map((m) => m.id)).toEqual(['m9', 'm10'])
  })

  it('a line the agent already read is not carried below its own reply', () => {
    const hook = user()
    act(() => hook.result.current.updateDraft('can you check the jj runner'))
    act(() => hook.result.current.sendChat())
    // The agent reads it: the transcript echo gives the row its durable id.
    act(() => FakeSocket.last.receive({
      event: 'chat.user_message',
      data: { message_id: 'm1', turn_index: 74688, plaintext: 'can you check the jj runner' },
    }))
    // A reconnect snapshot is only the TAIL: a long reply's tool rows pushed
    // the line above the window, so the snapshot holds just the reply.
    const reply = makeMessage({ id: 'm2', turn_index: 90048, role: 'assistant', content: {}, plaintext: 'Yes, checking now.' })
    act(() => FakeSocket.last.receive(snapshot({ messages: [reply] })))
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
    act(() => FakeSocket.last.receive({
      event: 'draft.committed',
      data: { draft_id: 'd1', user_message_id: 'transient:abc', client_id: sentSend().client_id },
    }))
    const reply = makeMessage({ id: 'm2', turn_index: 90048, role: 'assistant', content: {}, plaintext: 'Built an agent hold.' })
    act(() => FakeSocket.last.receive(snapshot({ messages: [reply], queued: [] })))
    expect(hook.result.current.state.messages.map((m) => m.id)).toEqual(['m2'])
  })

  it('a line the server still lists as waiting is kept across a reconnect', () => {
    const hook = user()
    act(() => hook.result.current.updateDraft('queued behind a running turn'))
    act(() => hook.result.current.sendChat())
    const clientId = sentSend().client_id
    act(() => FakeSocket.last.receive({
      event: 'draft.committed',
      data: { draft_id: 'd1', user_message_id: 'transient:abc', client_id: clientId },
    }))
    act(() => FakeSocket.last.receive(snapshot({
      queued: [{ turn_id: 't1', client_id: clientId, author: null, text: 'queued behind a running turn',
                 sent_at: '', state: 'queued' }],
    })))
    expect(hook.result.current.state.messages.map((m) => m.plaintext)).toEqual([
      'queued behind a running turn',
    ])
  })
})

describe('a send the server refuses with a reason', () => {
  beforeEach(() => void vi.useFakeTimers())

  it('is marked not sent with that reason at once, told to the host, and never resent', async () => {
    const resend = vi.fn().mockResolvedValue({})
    const onSendRefused = vi.fn()
    const hook = user(resend, { onSendRefused })
    act(() => hook.result.current.sendChat('look'))
    const { client_id } = sentSend()
    act(() => FakeSocket.last.receive({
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

describe('a send while canopy is updating', () => {
  beforeEach(() => void vi.useFakeTimers())

  const DOWN = Object.assign(new Error('Request failed (503)'), { status: 503 })
  const last = (hook: ReturnType<typeof user>) => hook.result.current.state.messages.at(-1)!
  /** The deploy: the socket closes, and what the page does next settles. */
  const drop = () => act(async () => { FakeSocket.last.onclose?.({ code: 1012 }) })
  const reconnect = () => act(async () => {
    await vi.advanceTimersByTimeAsync(1_600)
    FakeSocket.last.onopen?.()
    FakeSocket.last.receive(snapshot())
  })

  it.each([['a 503', DOWN], ['a network failure', new TypeError('Failed to fetch')]])(
    'after %s it is kept, says why, and goes once reconnected under the SAME client_id', async (_what, err) => {
      const resend = vi.fn().mockRejectedValueOnce(err).mockResolvedValue({})
      const hook = user(resend)
      act(() => hook.result.current.sendChat('deploy it'))
      const { client_id } = sentSend()
      await drop()
      expect(last(hook)).toMatchObject({ status: 'pending', plaintext: 'deploy it' })
      expect(last(hook).error_detail).toMatch(/Canopy is updating/)
      await reconnect()
      expect(resend.mock.calls.map((c) => c.slice(0, 2))).toEqual([['deploy it', client_id], ['deploy it', client_id]])
      expect(last(hook)).toMatchObject({ status: 'complete', error_detail: null })
      expect(hook.result.current.awaitingReply).toBe(true)
      await act(() => vi.advanceTimersByTimeAsync(120_000))
      expect(resend).toHaveBeenCalledTimes(2)      // delivered: never sent again
    })

  it('two sends arrive in the order they were written', async () => {
    const order: string[] = []
    let up = false
    const hook = user((text) => {
      if (!up) return Promise.reject(DOWN)
      order.push(text)
      return Promise.resolve({})
    })
    act(() => hook.result.current.sendChat('first'))
    act(() => hook.result.current.sendChat('second'))
    await drop()
    up = true
    await reconnect()
    expect(order).toEqual(['first', 'second'])
    expect(hook.result.current.state.messages.map((m) => m.status)).toEqual(['complete', 'complete'])
  })

  it('tries again by itself while the socket stays open, and a late receipt ends the trying', async () => {
    const resend = vi.fn().mockRejectedValue(DOWN)
    const hook = user(resend)
    act(() => hook.result.current.sendChat('hello'))
    await act(() => vi.advanceTimersByTimeAsync(10_000))
    expect(resend.mock.calls.length).toBeGreaterThan(1)
    act(() => FakeSocket.last.receive({
      event: 'draft.committed', data: { draft_id: 'd1', user_message_id: 'transient:abc', client_id: sentSend().client_id },
    }))
    const tried = resend.mock.calls.length
    await act(() => vi.advanceTimersByTimeAsync(120_000))
    expect(resend).toHaveBeenCalledTimes(tried)
    expect(last(hook).status).toBe('complete')
  })

  it('one canopy turns down once it is back is marked not sent, with its reason, and not tried again', async () => {
    const resend = vi.fn().mockRejectedValueOnce(DOWN)
      .mockRejectedValue(Object.assign(new Error('You may only read this chat'), { status: 403 }))
    const hook = user(resend)
    act(() => hook.result.current.sendChat('hello'))
    await drop()
    await reconnect()
    expect(last(hook)).toMatchObject({ status: 'error', error_detail: 'Not sent: You may only read this chat' })
    await act(() => vi.advanceTimersByTimeAsync(120_000))
    expect(resend).toHaveBeenCalledTimes(2)
  })

  it('one still kept long after is given up, not sent as a surprise', async () => {
    const resend = vi.fn().mockRejectedValue(DOWN)
    const hook = user(resend)
    act(() => hook.result.current.sendChat('hello'))
    await act(() => vi.advanceTimersByTimeAsync(HOLD_SEND_MS + 60_000))
    expect(last(hook)).toMatchObject({ status: 'error', plaintext: 'hello' })
    const tried = resend.mock.calls.length
    await reconnect()
    expect(resend).toHaveBeenCalledTimes(tried)
  })

  it("a contact's send is kept and sent again too, and its words are not also put back in the box", async () => {
    const { hook, sendOverHttp } = contact(vi.fn().mockRejectedValueOnce(DOWN).mockResolvedValue({}))
    act(() => hook.result.current.updateDraft('are we on track?'))
    await act(async () => hook.result.current.sendChat())
    expect(last(hook)).toMatchObject({ status: 'pending' })
    expect(hook.result.current.state.active_draft).toBeNull()
    await act(() => vi.advanceTimersByTimeAsync(5_000))
    expect(sendOverHttp.mock.calls[1].slice(0, 2)).toEqual(sendOverHttp.mock.calls[0].slice(0, 2))
    expect(last(hook).status).toBe('complete')
  })
})

describe('a send nobody answers', () => {
  beforeEach(() => void vi.useFakeTimers())

  const DOWN = Object.assign(new Error('Request failed (503)'), { status: 503 })
  const never = () => new Promise<unknown>(() => {})
  const rows = (hook: ReturnType<typeof user>) =>
    hook.result.current.state.messages.map((m) => [m.plaintext, m.status])

  it("a contact's second message waits for the first, still on its way", async () => {
    const answers: (() => void)[] = []
    const { hook, sendOverHttp } = contact(vi.fn(() => new Promise((ok) => { answers.push(() => ok({})) })))
    await act(async () => hook.result.current.sendChat('first'))
    await act(async () => hook.result.current.sendChat('second'))
    const sent = () => sendOverHttp.mock.calls.map((c) => c[0])
    expect(sent()).toEqual(['first'])
    await act(async () => answers[0]())
    expect(sent()).toEqual(['first', 'second'])
    await act(async () => answers[1]())
    expect(rows(hook)).toEqual([['first', 'complete'], ['second', 'complete']])
  })

  it("a contact's second message goes though the first is refused", async () => {
    const { hook, sendOverHttp } = contact(
      vi.fn().mockRejectedValueOnce(Object.assign(new Error('Too long'), { status: 413 })).mockResolvedValue({}))
    await act(async () => { hook.result.current.sendChat('first'); hook.result.current.sendChat('second') })
    expect(sendOverHttp).toHaveBeenCalledTimes(2)
    expect(rows(hook)).toEqual([['first', 'error'], ['second', 'complete']])
  })

  it('a resend that never answers is tried again under the same id, and holds up nothing for long', async () => {
    const resend = vi.fn().mockImplementationOnce(never).mockResolvedValue({})
    const hook = user(resend)
    act(() => hook.result.current.sendChat('first'))
    await act(async () => { FakeSocket.last.onclose?.({ code: 1012 }) })
    act(() => hook.result.current.sendChat('second'))
    await act(() => vi.advanceTimersByTimeAsync(60_000))
    expect(resend.mock.calls.map((c) => c[0])).toEqual(['first', 'first', 'second'])
    expect(resend.mock.calls[1][1]).toBe(resend.mock.calls[0][1])
    expect(resend.mock.calls[0][2].aborted).toBe(true)
    expect(rows(hook)).toEqual([['first', 'complete'], ['second', 'complete']])
  })

  it('the time a send is kept runs out while one hangs', async () => {
    const resend = vi.fn(never)
    const hook = user(resend)
    act(() => hook.result.current.sendChat('hello'))
    await act(() => vi.advanceTimersByTimeAsync(HOLD_SEND_MS - 1_000))
    expect(rows(hook)).toEqual([['hello', 'pending']])
    await act(() => vi.advanceTimersByTimeAsync(2_000))
    expect(rows(hook)).toEqual([['hello', 'error']])
    const tried = resend.mock.calls.length
    await act(() => vi.advanceTimersByTimeAsync(120_000))
    expect(resend).toHaveBeenCalledTimes(tried)
  })

  it.each([['a member', true], ['a contact', false]])(
    'a kept message %s takes back is gone and not sent; the one behind it goes', async (_who, member) => {
      const post = vi.fn().mockRejectedValueOnce(DOWN).mockResolvedValue({})
      const hook = member ? user(post) : contact(post).hook
      act(() => hook.result.current.sendChat('first'))
      await act(async () => { FakeSocket.last.onclose?.({ code: 1012 }) })
      expect(rows(hook)).toEqual([['first', 'pending']])
      const id = hook.result.current.state.messages[0].content.client_id as string
      act(() => hook.result.current.takeBackChat(id))
      expect(rows(hook)).toEqual([])
      expect(hook.result.current.awaitingReply).toBe(false)
      await act(() => vi.advanceTimersByTimeAsync(120_000))
      expect(post).toHaveBeenCalledTimes(1)
      await act(async () => hook.result.current.sendChat('second'))
      await act(() => vi.advanceTimersByTimeAsync(5_000))
      expect(rows(hook).map((r) => r[0])).toEqual(['second'])
    })

  it('one taken back while its resend hangs is given up at once, and the next goes', async () => {
    const post = vi.fn().mockRejectedValueOnce(DOWN).mockImplementationOnce(never).mockResolvedValue({})
    const { hook } = contact(post)
    await act(async () => hook.result.current.sendChat('first'))
    await act(async () => hook.result.current.sendChat('second'))
    expect(post).toHaveBeenCalledTimes(2)
    await act(async () => hook.result.current.takeBackChat(post.mock.calls[0][1]))
    expect(post.mock.calls[1][2].aborted).toBe(true)
    expect(post.mock.calls.map((c) => c[0])).toEqual(['first', 'first', 'second'])
    expect(rows(hook)).toEqual([['second', 'complete']])
  })

  it('one that reached canopy after all is withdrawn from its queue once taken back', async () => {
    const hook = user(vi.fn().mockRejectedValue(DOWN))
    act(() => hook.result.current.sendChat('first'))
    await act(() => vi.advanceTimersByTimeAsync(5_000))
    const { client_id } = sentSend()
    act(() => hook.result.current.takeBackChat(client_id))
    const queued = [{ turn_id: 't1', client_id, text: 'first', author: null, sent_at: '' }]
    act(() => FakeSocket.last.receive({ event: 'session.queued', data: { queued } } as never))
    expect(FakeSocket.last.frames('chat.unqueue').map((f) => f.data)).toEqual([{ turn_id: 't1' }])
  })
})

describe('sending over HTTP', () => {
  it('types into a local draft and sends it over HTTP, never the socket', async () => {
    const { hook, sendOverHttp } = contact()
    act(() => hook.result.current.updateDraft('hello ace'))
    expect(hook.result.current.state.active_draft?.body).toBe('hello ace')
    await act(async () => hook.result.current.sendChat())
    expect(sendOverHttp).toHaveBeenCalledWith('hello ace', expect.any(String), expect.any(AbortSignal))
    expect([...FakeSocket.last.frames('chat.send'), ...FakeSocket.last.frames('draft.update')]).toEqual([])
  })

  it('sends the text it is handed even when no keystroke reached the hook', async () => {
    // A contact's composer restored from storage on load never called updateDraft.
    const { hook, sendOverHttp } = contact()
    await act(async () => hook.result.current.sendChat('restored from last time'))
    expect(sendOverHttp).toHaveBeenCalledWith('restored from last time', expect.any(String), expect.any(AbortSignal))
  })

  it('shows the line and waits for the reply, as a user send does', async () => {
    const { hook } = contact()
    act(() => hook.result.current.updateDraft('are we on track?'))
    await act(async () => hook.result.current.sendChat())
    expect(hook.result.current.awaitingReply).toBe(true)
    expect(hook.result.current.state.messages.at(-1)?.plaintext).toBe('are we on track?')
    expect(hook.result.current.state.active_draft).toBeNull()
  })

  it('stamps the SAME client_id on the optimistic row and the HTTP body', async () => {
    // The server's queued-turn projection carries back whatever client_id the
    // POST sent (apps/canopy_sessions/services.py::queued_messages parses it
    // off the turn's idempotency_key). Without a matching id on this row's
    // `content`, `QueuedRows.hideClientIds` cannot recognise the two as one
    // send, and a contact's (or the widget's) own send rendered twice — once
    // as their bubble, once as an unowned "queued" placeholder, since neither
    // path gives a contact an `author.user_id` to compare against.
    const { hook, sendOverHttp } = contact()
    act(() => hook.result.current.updateDraft('please help'))
    await act(async () => hook.result.current.sendChat())
    const sentClientId = sendOverHttp.mock.calls[0][1] as string
    expect(typeof sentClientId).toBe('string')
    expect(sentClientId.length).toBeGreaterThan(0)
    expect(hook.result.current.state.messages.at(-1)?.content?.client_id).toBe(sentClientId)
  })

  it('a failed send puts the words back and says why', async () => {
    const { hook } = contact(vi.fn().mockRejectedValue(new Error('canopy said 429')))
    act(() => hook.result.current.updateDraft('keep me'))
    act(() => {
      hook.result.current.sendChat()
    })
    // The refusal lands when the POST answers, which is not the next microtask.
    await waitFor(() => expect(hook.result.current.lastError).toBe('canopy said 429'))
    expect(hook.result.current.state.active_draft?.body).toBe('keep me')
    expect(hook.result.current.awaitingReply).toBe(false)
  })

  it('does not clobber newer typing with a stale failed send', async () => {
    // A contact sends "hello" (draft clears to null), starts
    // typing "world" while the POST is still in flight, "hello"'s request
    // fails — the restore must not overwrite "world" with "hello". A restore
    // closing over "hello" at send time would always win;
    // `restoreFailedLocalDraft` only restores when nothing
    // newer has been typed since (the draft is still null/empty).
    let rejectSend!: (err: Error) => void
    const pending: Promise<unknown> = new Promise((_resolve, reject) => {
      rejectSend = reject
    })
    const sendOverHttp = vi.fn().mockReturnValue(pending)
    const { hook } = contact(sendOverHttp)

    act(() => hook.result.current.updateDraft('hello'))
    act(() => {
      hook.result.current.sendChat()
    })
    expect(hook.result.current.state.active_draft).toBeNull()

    // Typed BEFORE the request resolves — this must win.
    act(() => hook.result.current.updateDraft('world'))
    expect(hook.result.current.state.active_draft?.body).toBe('world')

    await act(async () => {
      rejectSend(new Error('network blip'))
      await pending.catch(() => undefined)
    })

    expect(hook.result.current.state.active_draft?.body).toBe('world')
  })

  it('an empty draft sends nothing', async () => {
    const { hook, sendOverHttp } = contact()
    act(() => hook.result.current.updateDraft('   '))
    await act(async () => hook.result.current.sendChat())
    expect(sendOverHttp).not.toHaveBeenCalled()
  })

  it('without it, a user sends over the socket exactly as before', async () => {
    const hook = renderHook(() => useSessionSocket({ sessionId: 's1', wsUrl }))
    act(() => hook.result.current.updateDraft('hello'))
    await act(async () => hook.result.current.sendChat())
    expect(FakeSocket.last.frames('chat.send')).toHaveLength(1)
  })
})

describe('every send goes through one pending → delivered / failed path', () => {
  function contact(sendOverHttp: (t: string, c: string) => Promise<unknown>) {
    return renderHook(() => useSessionSocket({ sessionId: 's1', wsUrl, sendOverHttp }))
  }

  it("a contact's send is pending until HTTP answers, then delivered", async () => {
    let resolve!: () => void
    const hook = contact(() => new Promise<void>((r) => { resolve = r }))
    act(() => hook.result.current.sendChat('hello'))
    expect(hook.result.current.state.messages[0].status).toBe('pending')
    await act(async () => resolve())
    expect(hook.result.current.state.messages[0].status).toBe('complete')
  })

  it("a contact's failed send is marked not sent, never left as if sent", async () => {
    const hook = contact(() => Promise.reject(new Error('canopy said 429')))
    await act(async () => {
      hook.result.current.sendChat('hello')
      await Promise.resolve()
    })
    expect(hook.result.current.state.messages[0]).toMatchObject({ status: 'error', plaintext: 'hello' })
    expect(hook.result.current.state.messages[0].error_detail).toContain('canopy said 429')
  })

  it("noteLocalSend shows a host's HTTP send as delivered, once", () => {
    const hook = renderHook(() => useSessionSocket({ sessionId: 's1', wsUrl }))
    act(() => hook.result.current.noteLocalSend('first message', 'c1'))
    act(() => hook.result.current.noteLocalSend('first message', 'c1'))
    expect(hook.result.current.state.messages).toHaveLength(1)
    expect(hook.result.current.state.messages[0]).toMatchObject({ status: 'complete', content: { client_id: 'c1' } })
    expect(hook.result.current.awaitingReply).toBe(true)
  })
})

describe('onTitleUpdated', () => {
  it('is handed the new title', () => {
    const onTitleUpdated = vi.fn()
    renderHook(() => useSessionSocket({ sessionId: 's1', wsUrl, onTitleUpdated }))
    act(() => FakeSocket.last.receive({ event: 'session.title_updated', data: { title: 'Fresh name' } }))
    expect(onTitleUpdated).toHaveBeenCalledWith('Fresh name')
  })
})

describe('prependMessages', () => {
  it('records that nothing older remains, and a reconnect keeps both rows and answer', () => {
    const hook = renderHook(() => useSessionSocket({ sessionId: 's1', wsUrl }))
    const row = (i: number) => makeMessage({ id: `r${i}`, turn_index: i, role: 'assistant', content: {}, plaintext: `${i}` })
    act(() => FakeSocket.last.receive(snapshot({ messages: [row(5), row(6)] })))
    act(() => hook.result.current.prependMessages([row(1), row(2), row(3), row(4)], { hasMoreBefore: false }))
    expect(hook.result.current.state.has_more_before).toBe(false)
    act(() => FakeSocket.last.receive(snapshot({ messages: [row(5), row(6), row(7)] })))
    expect(hook.result.current.state.messages.map((m) => m.turn_index)).toEqual([1, 2, 3, 4, 5, 6, 7])
    expect(hook.result.current.state.has_more_before).toBe(false)
  })
})

