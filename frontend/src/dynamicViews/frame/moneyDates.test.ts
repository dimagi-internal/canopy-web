import { describe, expect, it } from 'vitest'
import { dates } from './dates'
import { money } from './money'

describe('money', () => {
  it('adds without floating point', () => {
    expect(money.add(0.1, 0.2)).toBe('0.3')
    expect(money.add('0.10', '0.20', null, '')).toBe('0.30')
    expect(money.sum(Array.from({ length: 1000 }, () => ({ a: 0.1 })), (r) => r.a)).toBe('100.0')
    expect(money.add('90071992547409.93', '0.01')).toBe('90071992547409.94')
    expect(money.subtract('1.00', '1.10')).toBe('-0.10')
  })
  it('reads a number that ordinary arithmetic spoiled as the decimal it stands for', () => {
    expect(money.parse(0.1 + 0.2)).toBe('0.3')
    expect(money.parse(0.1 + 0.7)).toBe('0.8')
  })
  it.each([['1,234.50', '1234.50'], ['$1,234.50', '1234.50'], ['-$5', '-5'], ['$-5', '-5'], ['(12.30)', '-12.30'], ['12.30-', '-12.30'],
    ['−4.50', '-4.50'], ['.5', '0.5'], [' 7 ', '7'], [1e6, '1000000'], ['', null], [null, null]])('reads %j as %j', (v, want) => {
    expect(money.parse(v)).toBe(want)
  })
  it.each(['12,34', '1.234,50', 'abc', '1e5', '--5', '(-5)', '1 234', NaN, Infinity, 2 ** 60])('refuses %j', (v) => {
    expect(() => money.parse(v)).toThrow(/is not an amount/)
  })
  it('rounds a half away from zero, both ways', () => {
    expect([money.round('1.005'), money.round('-1.005'), money.round('1.004'), money.round(2, 2)]).toEqual(['1.01', '-1.01', '1.00', '2.00'])
    expect(money.round(money.times('19.99', '0.0825'))).toBe('1.65')
    expect([money.divide(10, 3), money.divide(-10, 3), money.divide('0.05', '0.10', 1)]).toEqual(['3.33', '-3.33', '0.5'])
    expect(() => money.divide(1, 0)).toThrow(/zero/)
  })
  it('splits into shares that add up', () => {
    expect(money.split('100', 3)).toEqual(['33.34', '33.33', '33.33'])
    expect(money.split('-0.05', 2)).toEqual(['-0.03', '-0.02'])
    expect(money.add(...money.split('1234.56', 7))).toBe('1234.56')
  })
  it('compares by value, not as text', () => {
    expect([money.compare('100', '20'), money.compare('1.0', 1), money.compare(-1, 0)]).toEqual([1, 0, -1])
  })
  it('gives a number only when it is exact', () => {
    expect(money.number('1234.50')).toBe(1234.5)
    expect(() => money.number('90071992547409.937')).toThrow(/store it as text/)
  })
  it('formats for a person, keeping every digit and the sign of a small amount', () => {
    expect(money.format('1234.5', { currency: 'USD' })).toBe('$1,234.50')
    expect(money.format('-0.5', { currency: 'USD' })).toBe('-$0.50')
    expect(money.format('90071992547409931.25')).toBe('90,071,992,547,409,931.25')
    expect(money.format('1234.5', { currency: 'JPY' })).toBe('¥1,235')
    expect(money.format(null)).toBe('')
    expect(money.format('-0.001')).toBe('0.00')
  })
})

describe('dates', () => {
  it('shows a day as that day, whatever the zone', () => {
    expect(dates.format('2026-03-05')).toBe('Mar 5, 2026')
    expect(dates.format('2026-03-05', 'month')).toBe('March 2026')
    expect(dates.format('')).toBe('')
  })
  it('moves by days, months and years without running over', () => {
    expect(dates.add('2026-01-31', { months: 1 })).toBe('2026-02-28')
    expect(dates.add('2024-02-29', { years: 1 })).toBe('2025-02-28')
    expect(dates.add('2026-01-01', { days: -1 })).toBe('2025-12-31')
    expect(dates.add('2026-03-31', { months: -13, weeks: 1 })).toBe('2025-03-07')
    expect(dates.daysBetween('2026-03-01', '2026-04-01')).toBe(31)
    expect([dates.startOfMonth('2028-02-10'), dates.endOfMonth('2028-02-10')]).toEqual(['2028-02-01', '2028-02-29'])
  })
  it('knows a real day', () => {
    expect([dates.isDay('2026-02-28'), dates.isDay('2026-02-30'), dates.isDay('3/5/2026'), dates.isDay(null)]).toEqual([true, false, false, false])
    expect(() => dates.add('2026-02-30', { days: 1 })).toThrow(/not a day/)
    expect(dates.dayOf(new Date(2026, 2, 5, 23, 59))).toBe('2026-03-05')
  })
})
