// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { SCROLL_TOP, foldedKey, isAppPagePath, nextAway, readFolded, setAppChrome, writeFolded } from './appChrome'

function memoryStorage(): Storage {
  const m = new Map<string, string>()
  return {
    get length() { return m.size },
    clear: () => m.clear(),
    getItem: (k) => m.get(k) ?? null,
    key: (i) => [...m.keys()][i] ?? null,
    removeItem: (k) => { m.delete(k) },
    setItem: (k, v) => { m.set(k, String(v)) },
  }
}

beforeEach(() => { vi.stubGlobal('localStorage', memoryStorage()) })

afterEach(() => {
  vi.unstubAllGlobals()
  setAppChrome(null)
})

describe('nextAway', () => {
  it('always shows the bar near the top', () => {
    expect(nextAway(true, 500, SCROLL_TOP)).toBe(false)
    expect(nextAway(true, 10, 0)).toBe(false)
  })

  it('hides it scrolling down and brings it back scrolling up', () => {
    expect(nextAway(false, 100, 200)).toBe(true)
    expect(nextAway(true, 400, 300)).toBe(false)
  })

  it('a move within the slop changes nothing', () => {
    expect(nextAway(true, 300, 297)).toBe(true)
    expect(nextAway(false, 300, 303)).toBe(false)
  })
})

describe('isAppPagePath', () => {
  it.each([
    ['/w/dimagi/apps/sales', true],
    ['/w/dimagi/apps/sales/today', true],
    ['/w/dimagi/apps/sales/today/', true],
    ['/w/dimagi/apps', false],
    ['/w/dimagi/apps/store', false],
    ['/w/dimagi/apps/personal/notes', false],
    ['/w/dimagi/apps/personal/review/4', false],
    ['/w/dimagi/apps/sales/customize', false],
    ['/w/dimagi/views/3', false],
  ])('%s → %s', (path, want) => {
    expect(isAppPagePath(path)).toBe(want)
  })
})

describe('the toggle is remembered per app', () => {
  it('reads back what was written, for that app only', () => {
    expect(readFolded('dimagi', 'sales')).toBe(false)
    writeFolded('dimagi', 'sales', true)
    expect(window.localStorage.getItem(foldedKey('dimagi', 'sales'))).toBe('1')
    expect(readFolded('dimagi', 'sales')).toBe(true)
    expect(readFolded('dimagi', 'hiring')).toBe(false)
    writeFolded('dimagi', 'sales', false)
    expect(readFolded('dimagi', 'sales')).toBe(false)
  })
})
