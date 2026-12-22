import { describe, expect, it } from 'vitest'

import { formatChange, formatValue, headlineIndex, trendDelta, weekLabel, weekStart } from './pulseMath'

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

  it('says a trend as the change between the two averages the server compared', () => {
    expect(trendDelta({ verdict: 'rising', tone: 'good', recent: 6.1, before: 4, span: 3 })).toBe(2.1)
  })

  it('reads the headline from the newest week that is over, never the one still growing', () => {
    const weeks = [week('2026-12-01'), week('2026-12-08'), week('2026-12-15', true)]
    expect(headlineIndex(weeks)).toBe(1)
    expect(headlineIndex([week('2026-12-15', true)])).toBe(0)
  })

  it('names a week by its Monday and Sunday', () => {
    expect(weekLabel(week('2026-12-07'))).toMatch(/7.*13/)
    expect(weekLabel(week('2026-11-30'))).toMatch(/30.*6/)
    expect(weekStart(week('2026-11-30'))).toMatch(/30/)
  })
})
