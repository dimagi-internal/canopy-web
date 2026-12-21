import { describe, expect, it } from 'vitest'
import {
  CLOSE_CONFIRM_TIMEOUT_MS,
  closeDestination,
  closeFailure,
  closeIntent,
  closeResultMessage,
  settleClosing,
} from './closeAction'

const base = {
  status: 'active',
  running: false,
  runner_online: true,
  runner_status: 'online',
  runner_name: 'jj-mbp',
} as const

describe('closeIntent', () => {
  it('is ready without confirmation for an idle session', () => {
    expect(closeIntent(base)).toEqual({ kind: 'ready', confirm: false })
  })

  it('asks first when the agent is mid-turn', () => {
    expect(closeIntent({ ...base, running: true })).toEqual({ kind: 'ready', confirm: true })
  })

  it('blocks when the bound runner is gone, naming the box and why', () => {
    const intent = closeIntent({ ...base, runner_online: false, runner_status: 'stale' })
    expect(intent.kind).toBe('blocked')
    expect(intent.kind === 'blocked' && intent.why).toContain("jj-mbp")
    expect(intent.kind === 'blocked' && intent.why).toContain("stale")
  })

  it('lets a session on a paused or degraded runner close, as the server does', () => {
    // A box paused at its Claude usage cap still polls and drains closes
    // (`Runner.is_reachable`); the button must not refuse what the API accepts.
    for (const runner_status of ['paused', 'degraded'] as const) {
      expect(closeIntent({ ...base, runner_online: false, runner_status }))
        .toEqual({ kind: 'ready', confirm: false })
    }
  })

  it('blocks an already-closed session', () => {
    expect(closeIntent({ ...base, status: 'archived' }).kind).toBe('blocked')
  })

  it('FAILS OPEN when liveness is merely unknown', () => {
    // runner_online: null means unbound — a cloud session or a web chat that has
    // never sent. Those close server-side and always work. Blocking them would
    // disable the button on exactly the sessions closing is guaranteed to fix.
    expect(closeIntent({ ...base, runner_online: null, runner_status: null }))
      .toEqual({ kind: 'ready', confirm: false })
  })
})

describe('closeResultMessage', () => {
  it('says nothing on success', () => {
    expect(closeResultMessage({ ok: true, closing: true, reason: '' }, base)).toBeNull()
  })

  it('treats an already-closed race as done, not as an error', () => {
    // Double-tap, or someone else closed it first. The row is going away either
    // way; an error toast would be noise about a wish that came true.
    expect(closeResultMessage({ ok: false, closing: false, reason: 'already_closed' }, base))
      .toBeNull()
  })

  it('explains an unreachable runner in terms of the box', () => {
    const msg = closeResultMessage({ ok: false, closing: false, reason: 'unavailable' }, base)
    expect(msg).toContain('jj-mbp')
  })
})

describe('closeDestination', () => {
  it('goes back when the previous entry is a page of this app', () => {
    expect(closeDestination(3, 'dimagi')).toBe(-1)
  })

  it('falls back to the chat list when the chat was opened directly', () => {
    expect(closeDestination(0, 'dimagi')).toBe('/w/dimagi/sessions')
    expect(closeDestination(undefined, 'dimagi')).toBe('/w/dimagi/sessions')
  })
})

describe('settleClosing — a relayed close is watched to the end', () => {
  const active = (id: string) => ({ id, status: 'active' })

  it('keeps waiting while the runner has not retired the session yet', () => {
    const r = settleClosing({ a: 1_000 }, [active('a')], 5_000)
    expect(r).toEqual({ pending: { a: 1_000 }, done: [], stuck: [], failed: [] })
  })

  it('is done once the session leaves the listing, or is no longer active', () => {
    expect(settleClosing({ a: 1_000 }, [], 5_000).done).toEqual(['a'])
    expect(settleClosing({ a: 1_000 }, [{ id: 'a', status: 'archived' }], 5_000).done).toEqual(['a'])
  })

  it('says so, rather than waiting forever, when the runner never confirms', () => {
    const r = settleClosing({ a: 0 }, [active('a')], CLOSE_CONFIRM_TIMEOUT_MS + 1)
    expect(r.stuck).toEqual(['a'])
    expect(r.pending).toEqual({})
  })

  it('stops waiting once the runner reports the close FAILED — the row says why', () => {
    const r = settleClosing({ a: 1_000 }, [{ id: 'a', status: 'active', close_error: 'emdash unreachable over CDP' }], 5_000)
    expect(r).toEqual({ pending: {}, done: [], stuck: [], failed: ['a'] })
  })
})

describe('closeFailure', () => {
  it("is the runner's reason while the session is still open", () => {
    expect(closeFailure({ status: 'active', close_error: 'emdash unreachable over CDP' }))
      .toBe('emdash unreachable over CDP')
  })

  it('is nothing when no close failed, or the session closed after all', () => {
    expect(closeFailure({ status: 'active', close_error: '' })).toBeNull()
    expect(closeFailure({ status: 'archived', close_error: 'x' })).toBeNull()
  })
})
