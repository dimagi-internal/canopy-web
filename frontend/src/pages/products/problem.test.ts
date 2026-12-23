import { describe, expect, it } from 'vitest'

import { shortType, trend } from './problem'

const NOW = new Date('2026-12-22T10:00:00Z')

describe('trend', () => {
  it('has one number per whole day, oldest first, and leaves out today', () => {
    expect(trend({ '2026-12-19': 3, '2026-12-21': 9, '2026-12-22': 1, '2026-11-01': 5 }, [], NOW, 4)).toEqual([0, 3, 0, 9])
  })

  it('has no number for a day the product was silent for part of', () => {
    expect(trend({ '2026-12-19': 3, '2026-12-20': 1 }, ['2026-12-20', '2026-12-21'], NOW, 4)).toEqual([0, 3, null, null])
  })
})

it('names a type without its module', () => {
  expect(shortType('a.b.CError')).toBe('CError')
})
