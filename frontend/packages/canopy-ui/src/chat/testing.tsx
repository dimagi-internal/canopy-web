/**
 * What the chat tests share: a socket they drive by hand, and whole rows for a
 * transcript. Only tests import this.
 */
import { cleanup, render } from '@testing-library/react'
import { afterEach, beforeEach, vi } from 'vitest'

import { ChatPanel, type ChatPanelProps } from './ChatPanel'
import type { Draft, Message, SessionState, TurnStatus } from './protocol'

/** A WebSocket that does nothing until the test makes it. */
export class FakeSocket {
  static OPEN = 1
  static opened: FakeSocket[] = []
  /** The newest socket the hook opened. */
  static get last(): FakeSocket {
    const ws = FakeSocket.opened.at(-1)
    if (!ws) throw new Error('no socket has been opened')
    return ws
  }

  sent: string[] = []
  closed = false
  onopen: (() => void) | null = null
  onmessage: ((e: { data: string }) => void) | null = null
  onclose: ((e?: { code?: number }) => void) | null = null
  onerror: (() => void) | null = null
  readyState = 1
  constructor(public url: string) {
    FakeSocket.opened.push(this)
  }
  send(data: string) {
    this.sent.push(data)
  }
  close() {
    this.closed = true
  }
  receive(frame: unknown) {
    this.onmessage?.({ data: JSON.stringify(frame) })
  }
  /** The frames sent with this action, oldest first. */
  frames(action: string) {
    return this.sent.map((f) => JSON.parse(f)).filter((f) => f.action === action)
  }
}

/** Put `FakeSocket` in the browser's place for every test in the file or block. */
export function installFakeSocket({ fakeTimers = false }: { fakeTimers?: boolean } = {}) {
  beforeEach(() => {
    FakeSocket.opened = []
    vi.stubGlobal('WebSocket', FakeSocket)
    if (fakeTimers) vi.useFakeTimers()
  })
  afterEach(() => {
    cleanup()
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })
}

export const ME = 1

export const DRAFT: Draft = {
  id: 'd1', slot: 'next', status: 'open', body: '', version: 1, last_editor: ME, last_edit_at: '',
}

export function makeState(over: Partial<SessionState> = {}): SessionState {
  return {
    messages: [], active_draft: DRAFT, participants: [], presence_user_ids: [ME], current_user_id: ME, ...over,
  }
}

/** The frame a socket sends on connect. */
export const snapshot = (over: Partial<SessionState> = {}) => ({ event: 'session.state', data: makeState(over) })

let n = 0

/** One transcript row, later than every row made before it. */
export function makeMessage(over: Partial<Message> = {}): Message {
  n += 1
  return {
    id: `m${n}`, turn_index: n, role: 'assistant', content: {}, plaintext: '', status: 'complete',
    error_detail: null, started_at: null, completed_at: null, created_at: '2026-10-24T10:00:00Z', ...over,
  }
}

/** A tool call, with its result unless it is still running. */
export function makeCall(name: string, input: Record<string, unknown> = {}, done = true, at?: string): Message[] {
  const id = `t${(n += 1)}`
  const when = at ? { created_at: at } : {}
  const use = makeMessage({ role: 'tool_use', content: { id, name, input, ...(done ? {} : { status: 'pending' }) }, ...when })
  if (!done) return [use]
  return [use, makeMessage({ role: 'tool_result', content: { tool_use_id: id }, plaintext: `${name} output`, ...when })]
}

/** A runner is working on it, unless the test says otherwise. */
export function makeTurnStatus(over: Partial<TurnStatus> = {}): TurnStatus {
  return {
    state: 'working', agent_slug: 'hal', runners: ['jj-mbp'], claimed_by: 'jj-mbp', pinned: false,
    cloud_runner: null, cloud_runner_id: null, last_seen_at: null, menu_pending: false,
    settled: false, stuck: false, ...over,
  }
}

/** The panel as this conversation's owner sees it, connected. */
export function Panel(props: Partial<ChatPanelProps>) {
  return (
    <ChatPanel
      state={makeState()} connected currentUserId={ME}
      onSend={vi.fn()} onStop={vi.fn()} onUpdateDraft={vi.fn()} onDiscard={vi.fn()}
      {...props}
    />
  )
}

export const renderPanel = (props: Partial<ChatPanelProps> = {}) => render(<Panel {...props} />)
