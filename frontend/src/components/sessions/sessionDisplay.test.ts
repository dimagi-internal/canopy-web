import { describe, expect, it } from 'vitest'
import { sessionDisplay, delayedWords, investigationPath } from './sessionDisplay'

describe('sessionDisplay — status', () => {
  it('puts a parked runner first, naming why', () => {
    expect(
      sessionDisplay({ running: true, waiting_on_you: true, runner_online: false, runner_status: 'paused' }),
    ).toMatchObject({ tone: 'held', label: 'runner paused' })
    expect(sessionDisplay({ running: true, runner_online: false, runner_status: 'disconnected' })).toMatchObject({
      tone: 'held',
      label: 'runner offline',
    })
  })

  it('then a question waiting on you, over running', () => {
    expect(sessionDisplay({ running: true, waiting_on_you: true, runner_online: true })).toMatchObject({
      tone: 'asking',
      label: 'waiting on you',
    })
  })

  it('then running, then idle', () => {
    expect(sessionDisplay({ running: true, runner_online: true })).toMatchObject({ tone: 'running', label: 'running' })
    expect(sessionDisplay({})).toMatchObject({ tone: 'idle', label: 'idle' })
  })

  it('checks a running claim against its last activity: stalled after 30m quiet, idle after a day', () => {
    const now = Date.parse('2026-12-01T12:00:00Z')
    const at = (iso: string) => sessionDisplay({ running: true, runner_online: true, last_activity_at: iso }, now)
    expect(at('2026-12-01T11:50:00Z')).toMatchObject({ tone: 'running', label: 'running' })
    expect(at('2026-12-01T11:00:00Z')).toMatchObject({ tone: 'held', label: 'stalled' })
    // An engine flag a week old on a live runner is not a run.
    expect(at('2026-11-24T13:49:12Z')).toMatchObject({ tone: 'idle', label: 'idle' })
    // No subagents claimed once it is not running.
    expect(sessionDisplay({ running: true, subagents_running: 2, last_activity_at: '2026-11-24T00:00:00Z' }, now).subagents).toBe(0)
    // A question still outranks the staleness check.
    expect(sessionDisplay({ running: true, waiting_on_you: true, last_activity_at: '2026-11-24T00:00:00Z' }, now).tone).toBe('asking')
  })

  it('never stalls a run in flight, however long its tool call has been quiet', () => {
    const now = Date.parse('2026-12-01T12:00:00Z')
    const quiet = { running: true, turn_in_flight: true, runner_online: true }
    expect(sessionDisplay({ ...quiet, last_activity_at: '2026-12-01T11:00:00Z' }, now)).toMatchObject({
      tone: 'running',
      label: 'running',
    })
    expect(sessionDisplay({ ...quiet, last_activity_at: '2026-11-24T00:00:00Z' }, now).tone).toBe('running')
    // Not in flight: the engine's flag alone is checked against its quiet.
    expect(sessionDisplay({ ...quiet, turn_in_flight: false, last_activity_at: '2026-12-01T11:00:00Z' }, now).label).toBe(
      'stalled',
    )
  })

  it('does not hold an unbound session: it has no runner to be offline', () => {
    expect(sessionDisplay({ running: true, runner_online: null }).tone).toBe('running')
  })
})

describe('sessionDisplay — runner', () => {
  it("names the bound runner, else the last turn's, else the requested one", () => {
    expect(sessionDisplay({ runner_name: 'a', turn_runner_name: 'b', requested_runner_name: 'c' })).toMatchObject({
      runner: 'a',
      runnerRequested: false,
    })
    expect(sessionDisplay({ turn_runner_name: 'b', requested_runner_name: 'c' })).toMatchObject({
      runner: 'b',
      runnerRequested: false,
    })
    expect(sessionDisplay({ requested_runner_name: 'c' })).toMatchObject({ runner: '→ c', runnerRequested: true })
  })

  it('is null with no runner at all', () => {
    expect(sessionDisplay({ runner_name: null })).toMatchObject({ runner: null, runnerRequested: false })
  })
})

describe('sessionDisplay — what kind of running', () => {
  it('counts subagents only while running, and says so in words', () => {
    const d = sessionDisplay({ running: true, runner_online: true, subagents_running: 2, queued_turns: 1 })
    expect(d).toMatchObject({ tone: 'running', subagents: 2, queued: 1 })
    expect(d.detail).toBe('running · 2 subagents · 1 message queued')
    expect(sessionDisplay({ running: false, subagents_running: 3 }).subagents).toBe(0)
  })

  it('a message no runner has taken is waiting to start, never idle', () => {
    const d = sessionDisplay({ queued_turns: 2 })
    expect(d).toMatchObject({ tone: 'held', queued: 2, detail: 'waiting to start · 2 messages queued' })
    expect(sessionDisplay({ queued_turns: 1, running: true, runner_online: true }).label).toBe('running')
    expect(sessionDisplay({ queued_turns: 1, waiting_on_you: true }).label).toBe('waiting on you')
  })

  it('a plain status has no extras', () => {
    expect(sessionDisplay({ running: true, runner_online: true }).detail).toBe('running')
  })
})

describe("sessionDisplay — the server's whose-move verdict", () => {
  const at = (attention: Record<string, unknown>) => sessionDisplay({ attention: attention as never })

  it('words each move, and never guesses "finished"', () => {
    expect(at({ move: 'yours', qualifier: 'asks' })).toMatchObject({ tone: 'asking', label: 'your move · asks', move: 'yours' })
    expect(at({ move: 'yours', qualifier: 'finished' }).label).toBe('your move · finished')
    expect(at({ move: 'yours', qualifier: '' }).label).toBe('your move')
    expect(at({ move: 'yours', blocking: true, qualifier: 'asks' }).label).toBe('waiting on you')
    expect(at({ move: 'working', running: true })).toMatchObject({ tone: 'running', label: 'working' })
    expect(at({ move: 'working', why: 'queued' }).label).toBe('queued')
    expect(at({ move: 'done', why: 'closed' })).toMatchObject({ tone: 'idle', label: 'done' })
  })

  it('carries a fault as a delayed marker on working, never a move of its own', () => {
    const delayed = { kind: 'failed', why: 'last turn failed', handled_by: 'Ada', investigation_id: 7 }
    const d = at({ move: 'working', delayed })
    expect(d).toMatchObject({ tone: 'held', label: 'working', move: 'working', delayed })
    expect(delayedWords(delayed)).toBe('delayed: last turn failed — with Ada')
    expect(delayedWords({ ...delayed, handled_by: 'canopy' })).toBe('delayed: last turn failed — nobody is on it yet')
    expect(investigationPath('connect', delayed)).toBe('/w/connect/investigations/7')
    expect(investigationPath('connect', { ...delayed, investigation_id: null })).toBeNull()
  })

  it('shows running only when the server says something is', () => {
    for (const why of ['queued', 'waiting for jj-laptop', 'picking up where it stopped']) {
      expect(at({ move: 'working', running: false, why }).tone).toBe('held')
    }
    expect(at({ move: 'working', running: true, why: '1 managed session running' }).tone).toBe('running')
  })

  it('tells the person when their work stopped partway', () => {
    expect(at({ move: 'yours', why: 'stopped partway: send a message to continue' }))
      .toMatchObject({ tone: 'asking', label: 'your move', why: 'stopped partway: send a message to continue' })
    expect(at({ move: 'yours', blocking: true, why: 'waiting on your answer' }).why).toBe('')
  })

  it('says what a working session waits for, and what to clear for a held prompt', () => {
    expect(at({ move: 'working', why: 'waiting for jj-laptop' })).toMatchObject({ why: 'waiting for jj-laptop', delayed: null })
    const held = at({ move: 'yours', blocking: true, why: "your message is held: send or clear the text in this session's prompt box" })
    expect(held).toMatchObject({ label: 'waiting on you', move: 'yours' })
    expect(held.why).toContain('send or clear')
  })

  it('outranks the runner-and-dialog reading', () => {
    // A paused runner with nothing held up there: the server says it is just your move.
    expect(sessionDisplay({ runner_online: false, runner_status: 'paused', attention: { move: 'yours' } }).label).toBe('your move')
  })

  it('carries unseen through', () => {
    expect(at({ move: 'yours', unseen: true }).unseen).toBe(true)
    expect(sessionDisplay({}).unseen).toBe(false)
    expect(sessionDisplay({}).move).toBeNull()
  })
})
