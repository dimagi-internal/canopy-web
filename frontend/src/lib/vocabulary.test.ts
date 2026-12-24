import { describe, expect, it } from 'vitest'

import { runsInLabel, triggerLabel } from './vocabulary'

describe('triggerLabel', () => {
  it('shows an origin it does not know as itself, and nothing as a dash', () => {
    expect(triggerLabel('new_source')).toBe('new_source')
    expect(triggerLabel('')).toBe('—')
    expect(triggerLabel(null)).toBe('—')
  })
})

describe('runsInLabel', () => {
  it('is empty when nothing runs it yet', () => {
    expect(runsInLabel(null, 'x')).toBe('')
  })
})
