import { describe, expect, it } from 'vitest'

import type { ProductProblemsOut } from '@/api/products'
import { reporting } from './reporting'

const NOW = new Date('2026-12-22T12:00:00Z')
const HOUR_AGO = '2026-12-22T11:00:00Z'
const DAYS_AGO = '2026-12-19T12:00:00Z'
type Part = ProductProblemsOut['parts'][number]
const part = (source: string, state: Part['state'], at = DAYS_AGO): Part =>
  ({ source: source as Part['source'], state, last_report_at: at })

const say = (over: Partial<ProductProblemsOut> = {}) => reporting({
  state: 'reporting', parts: [], built_in: false, last_report_at: HOUR_AGO, last_test_at: null, release: '', ...over,
}, NOW)

describe('reporting', () => {
  it('says when the last report came, and from which release', () => {
    expect(say({ release: '0123456789abcdef' })).toEqual({
      tone: 'success', badge: 'Reporting', emptyTitle: 'No open problems.',
      sentence: 'Last report 1 h ago, from release 0123456789ab.',
    })
  })

  it('never calls a stopped product healthy, however short its list', () => {
    const said = say({ state: 'stopped', last_report_at: DAYS_AGO, parts: [part('web', 'stopped')] })
    expect(said).toMatchObject({ tone: 'destructive', badge: 'Stopped reporting' })
    expect(said.sentence).toBe('Canopy last heard from this product 3 days ago. What is listed may be out of date.')
    expect(said.emptyTitle).not.toContain('No open problems')
  })

  it('names the one part that stopped while the rest reports', () => {
    const said = say({ parts: [part('web', 'reporting', HOUR_AGO), part('worker', 'stopped')] })
    expect(said).toMatchObject({
      tone: 'destructive', badge: 'The background worker stopped reporting',
      emptyTitle: 'Nothing listed, but the background worker stopped reporting.',
    })
    expect(said.sentence).toContain('Canopy last heard from the background worker 3 days ago.')
  })

  it('counts several silent parts, and names each in the sentence, known or not', () => {
    const said = say({ parts: [part('installed', 'stopped'), part('cron', 'stopped')] })
    expect(said.badge).toBe('2 parts stopped reporting')
    expect(said.sentence).toContain('from the installed copy 3 days ago')
    expect(said.sentence).toContain('from the “cron” part 3 days ago')
  })

  it('says an empty list means nothing before the first report, and when a test error arrived', () => {
    const said = say({ state: 'never', last_report_at: null, last_test_at: HOUR_AGO })
    expect(said).toMatchObject({ tone: 'neutral', badge: 'Not connected', emptyTitle: 'Not connected yet.' })
    expect(said.sentence).toContain('never reported')
    expect(said.sentence).toContain('A test error arrived 1 h ago.')
  })

  it('does not ask anybody to connect Canopy itself', () => {
    const said = say({ state: 'never', built_in: true, last_report_at: null })
    expect(`${said.badge} ${said.sentence} ${said.emptyTitle}`).not.toMatch(/connect/i)
  })
})
