// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest'
import { passkeyOpenedHere } from './userKey'

const KEY = 'canopy.vault.passkeyOpenedHere'
const DAY = 24 * 3600 * 1000

describe('passkeyOpenedHere', () => {
  afterEach(() => localStorage.clear())

  it('is true only for the same person, within 30 days', () => {
    const now = Date.now()
    localStorage.setItem(KEY, JSON.stringify({ user: '7', at: now - DAY }))
    expect(passkeyOpenedHere('7', now)).toBe(true)
    expect(passkeyOpenedHere(7, now)).toBe(true)
    expect(passkeyOpenedHere('8', now)).toBe(false)
    expect(passkeyOpenedHere('7', now + 30 * DAY)).toBe(false)
  })

  it('is false with nothing remembered, no person, or a value it cannot read', () => {
    expect(passkeyOpenedHere('7')).toBe(false)
    localStorage.setItem(KEY, JSON.stringify({ user: '7', at: Date.now() }))
    expect(passkeyOpenedHere(undefined)).toBe(false)
    localStorage.setItem(KEY, '{not json')
    expect(passkeyOpenedHere('7')).toBe(false)
  })
})
