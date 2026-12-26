import { describe, expect, it, vi } from 'vitest'
import type * as AppsApi from '@/api/workspaceApps'
import { openingOf, type Opening } from './pageReport'

vi.mock(import('@/api/workspaceApps'), async (real) => ({ ...(await real()), reportAppPage: vi.fn<typeof AppsApi.reportAppPage>() }))

const at: Opening = { workspace: 'w', app: 'a', page: 'home', version: 3, isPublic: false, encrypted: false }
function opened(o: Partial<Opening> = {}) {
  const send = vi.fn(async () => undefined)
  const fault = openingOf({ ...at, ...o }, send)
  const said = () => (send.mock.calls as unknown as [string, string, boolean, { opened: boolean; error: string; line: number }][]).map((c) => c[3])
  return { fault, said }
}

describe('what leaves the browser about a page', () => {
  it('is one opening, then each error once, by a known type and a plain line', () => {
    const { fault, said } = opened()
    expect(said()).toEqual([{ page: 'home', version: 3, opened: true, error: '', line: 0 }])
    fault('TypeError', 12)
    fault('TypeError', 12)
    fault('the name of a person', 'their words')
    fault({ toString: () => 'x' }, 1.5)
    expect(said().slice(1).map((r) => [r.error, r.line])).toEqual([['TypeError', 12], ['Error', 0]])
  })

  it('has no line for an app with encrypted collections, and a limit however much the page sends', () => {
    const sealed = opened({ encrypted: true })
    for (let n = 1; n < 50; n++) sealed.fault('TypeError', n)
    expect(sealed.said().slice(1).map((r) => r.line)).toEqual([0])
    const noisy = opened()
    for (let n = 1; n < 50; n++) noisy.fault('TypeError', n)
    expect(noisy.said()).toHaveLength(6)
  })
})
