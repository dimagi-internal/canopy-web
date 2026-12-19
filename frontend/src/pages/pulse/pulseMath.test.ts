import { describe, expect, it } from 'vitest'

import { changeTone, formatChange, formatValue, headline, headlineIndex, weekLabel } from './pulseMath'

const week = (start: string, partial = false) => ({ start, end: start, partial })

describe('pulse arithmetic', () => {
  it('reads each unit the way it is said', () => {
    expect(formatValue(1234, 'count')).toBe((1234).toLocaleString())
    expect(formatValue(12.5, 'percent')).toBe('12.5%')
    expect(formatValue(3, 'days')).toBe('3 d')
    expect(formatValue(2.5, 'ratio')).toBe('2.5×')
    expect(formatValue(null, 'count')).toBe('—')
  })

  it('says a change in a share in points, and no change as such', () => {
    expect(formatChange(-1.5, 'percent')).toBe('−1.5 pts')
    expect(formatChange(3, 'count')).toBe('+3')
    expect(formatChange(0, 'count')).toBe('no change')
    expect(formatChange(null, 'count')).toBe('')
  })

  it('calls a change good or bad by the direction the measure wants', () => {
    expect(changeTone(2, 'up')).toBe('success')
    expect(changeTone(2, 'down')).toBe('destructive')
    expect(changeTone(-2, 'down')).toBe('success')
    expect(changeTone(5, '')).toBe('neutral')         // activity is neither
    expect(changeTone(null, 'up')).toBe('neutral')
  })

  it('reads the headline from the newest week that is over, never the one still growing', () => {
    const weeks = [week('2026-12-01'), week('2026-12-08'), week('2026-12-15', true)]
    expect(headlineIndex(weeks)).toBe(1)
    expect(headline([4, 10, 2], 1)).toEqual({ value: 10, previous: 4, delta: 6 })
    expect(headline([null, 10, 2], 1).delta).toBeNull()
    expect(headlineIndex([week('2026-12-15', true)])).toBe(0)
  })

  it('names a week by its Monday and Sunday', () => {
    expect(weekLabel(week('2026-12-07'))).toMatch(/7.*13/)
    expect(weekLabel(week('2026-11-30'))).toMatch(/30.*6/)
  })
})
