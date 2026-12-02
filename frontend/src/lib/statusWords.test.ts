import { describe, expect, it } from 'vitest'

import { statusWord } from './statusWords'

describe('statusWord', () => {
  it("words every run status a person can meet, never the enum", () => {
    for (const s of ['queued', 'claimed', 'running', 'needs_human', 'done', 'failed', 'missed', 'lost', 'cancelled']) {
      const w = statusWord('run', s)
      expect(w.label).not.toBe(s)
      expect(w.label.charAt(0)).toBe(w.label.charAt(0).toUpperCase())
    }
    expect(statusWord('run', 'done')).toEqual({ label: 'Done', tone: 'success' })
    expect(statusWord('run', 'failed')).toEqual({ label: 'Failed', tone: 'destructive' })
    expect(statusWord('run', 'needs_human').label).toBe('Waiting on you')
  })

  it("words each of sessionDisplay's labels, stalled included", () => {
    expect(statusWord('session', 'waiting on you').label).toBe('Waiting on you')
    expect(statusWord('session', 'running').label).toBe('Running')
    expect(statusWord('session', 'stalled')).toEqual({ label: 'Stalled', tone: 'warning' })
    expect(statusWord('session', 'idle').label).toBe('Idle')
    expect(statusWord('session', 'runner offline').label).toBe('Computer offline')
  })

  it('says the same word for the same state on sessions and runs', () => {
    expect(statusWord('session', 'running')).toEqual(statusWord('run', 'running'))
    expect(statusWord('session', 'waiting on you')).toEqual(statusWord('run', 'needs_human'))
  })

  it("uses a task's category name, renamed when the workspace renamed it", () => {
    expect(statusWord('task', 'in_progress')).toEqual({ label: 'In progress', tone: 'primary' })
    expect(statusWord('task', 'todo', { unstarted: 'Up next' }).label).toBe('Up next')
  })

  it('still shows a status it does not know, capitalised and neutral', () => {
    expect(statusWord('run', 'brand_new')).toEqual({ label: 'Brand new', tone: 'neutral' })
  })
})
