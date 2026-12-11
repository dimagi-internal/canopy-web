import { describe, expect, it, vi } from 'vitest'

import { NEEDS_CLICK } from './connectionCalls'
import { checkHostEmit, MAX_HOST_PAYLOAD_BYTES, type AppHost } from './hostEvents'
import { NO_HOST } from './protocol'

const host: AppHost = { events: ['start-run'], emit: vi.fn() }

describe('canopy.host.emit, as the canopy page checks it', () => {
  it('sends a declared event from a click, as plain JSON', () => {
    expect(checkHostEmit(host, 'start-run', { program_id: 'p1', when: undefined }, true))
      .toEqual({ name: 'start-run', payload: { program_id: 'p1' } })
    expect(checkHostEmit(host, 'start-run', undefined, true)).toEqual({ name: 'start-run', payload: null })
  })

  it('refuses with a sentence when no site frames the page (canopy itself)', () => {
    expect(checkHostEmit(undefined, 'start-run', {}, true)).toBe(NO_HOST)
  })

  it('refuses a name the app does not declare', () => {
    expect(checkHostEmit(host, 'delete-everything', {}, true)).toMatch(/declares no host event "delete-everything"/)
    expect(checkHostEmit(host, 42, {}, true)).toMatch(/declares no host event/)
  })

  it('refuses without a click, like a write', () => {
    expect(checkHostEmit(host, 'start-run', {}, false)).toBe(NEEDS_CLICK)
  })

  it('refuses a payload over 1 MiB, or one that is not JSON', () => {
    const big = 'x'.repeat(MAX_HOST_PAYLOAD_BYTES)
    expect(checkHostEmit(host, 'start-run', { big }, true)).toMatch(/at most 1 MiB/)
    expect(checkHostEmit(host, 'start-run', 'x'.repeat(MAX_HOST_PAYLOAD_BYTES - 2), true)).not.toBeTypeOf('string')
    const loop: Record<string, unknown> = {}
    loop.self = loop
    expect(checkHostEmit(host, 'start-run', loop, true)).toMatch(/plain JSON/)
    expect(checkHostEmit(host, 'start-run', () => 1, true)).toMatch(/plain JSON/)
  })
})
