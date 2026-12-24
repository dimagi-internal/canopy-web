import { describe, expect, it } from 'vitest'

import { statusWord } from './statusWords'

describe('statusWord', () => {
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
