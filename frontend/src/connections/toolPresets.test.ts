import { describe, expect, it } from 'vitest'
import { presetOf, presetsFor } from './toolPresets'

describe('presets', () => {
  it('offers sending and sharing only where a tool can do it', () => {
    expect(presetsFor('google').map((p) => p.label)).toContain('Everything except sending or sharing')
    expect(presetsFor('salesforce').map((p) => p.label)).toEqual(['Read only', 'Read and change', 'Read, change and delete'])
  })

  it('names a Salesforce lend that was stored with every class', () => {
    expect(presetOf('salesforce', ['read', 'change', 'delete', 'reach'])).toBe(2)
    expect(presetOf('google', ['read', 'change', 'delete', 'reach'])).toBe(3)
    expect(presetOf('salesforce', ['read', 'reach'])).toBe(-1)
    expect(presetOf('google', ['reach'])).toBe(-1)
  })
})
