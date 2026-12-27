import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { MAX_READS, MAX_READS_CHARS, currentReads, noteRead, onReadsChanged } from './pageReads'

let path = ''
let visit = 0

beforeEach(() => {
  vi.useFakeTimers()
  path = `/w/acme/page-${++visit}`
  vi.stubGlobal('window', { location: { get pathname() { return path } } })
})

afterEach(() => {
  vi.runAllTimers()
  vi.useRealTimers()
  vi.unstubAllGlobals()
})

describe('what the page has read', () => {
  it('keeps each address once, and only this page’s', () => {
    noteRead('/api/w/acme/agents/hal/')
    noteRead('/api/w/acme/agents/hal/')
    noteRead('/api/alerts/?agent=hal')
    noteRead('/accounts/login/')
    expect(currentReads()).toEqual(['/api/w/acme/agents/hal/', '/api/alerts/?agent=hal'])
    path = '/w/acme/elsewhere'
    expect(currentReads()).toEqual([])
    noteRead('/api/labels/')
    expect(currentReads()).toEqual(['/api/labels/'])
  })

  it('stays small, keeping the newest', () => {
    for (let i = 0; i < MAX_READS + 5; i++) noteRead(`/api/x/${i}`)
    expect(currentReads()).toHaveLength(MAX_READS)
    expect(currentReads().at(-1)).toBe(`/api/x/${MAX_READS + 4}`)
    for (let i = 0; i < 5; i++) noteRead(`/api/y/${i}?q=${'z'.repeat(900)}`)
    expect(currentReads().join('').length).toBeLessThanOrEqual(MAX_READS_CHARS)
    expect(currentReads().at(-1)).toContain('/api/y/4')
  })

  it('says a burst of reads once', () => {
    const heard = vi.fn()
    const stop = onReadsChanged(heard)
    noteRead('/api/a/')
    noteRead('/api/b/')
    vi.runAllTimers()
    expect(heard).toHaveBeenCalledTimes(1)
    noteRead('/api/a/') // a poll: nothing new
    vi.runAllTimers()
    expect(heard).toHaveBeenCalledTimes(1)
    stop()
  })
})
