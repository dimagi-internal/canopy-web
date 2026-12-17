import { describe, it, expect } from 'vitest'
import { joinBase, normalizeBase, readCookieFrom } from './base'

describe('normalizeBase', () => {
  it.each([
    ['strips a single trailing slash', '/canopy/', '/canopy'],
    ['reduces the root base to an empty string', '/', ''],
  ])('%s', (_, base, normalized) => {
    expect(normalizeBase(base)).toBe(normalized)
  })
})

describe('joinBase', () => {
  it.each([
    ['passes backend paths through unchanged at the root deployment', '/', '/api/system/overview', '/api/system/overview'],
    // The /canopy labs tenant: a raw "/api/..." would hit the root tenant and 404.
    ['prefixes the tenant base under a path-prefixed deployment', '/canopy/', '/api/system/overview', '/canopy/api/system/overview'],
    ['handles a base supplied without a trailing slash', '/canopy', '/api/x', '/canopy/api/x'],
  ])('%s', (_, base, path, joined) => {
    expect(joinBase(base, path)).toBe(joined)
  })
})

describe('readCookieFrom', () => {
  it.each([
    ['extracts a named cookie value from the cookie string', 'a=1; csrftoken_canopy=abc123; b=2', 'csrftoken_canopy', 'abc123'],
    ['reads a cookie at the start of the string', 'csrftoken=xyz; a=1', 'csrftoken', 'xyz'],
    // The tenant cookie name matters: reading "csrftoken" when the server set
    // "csrftoken_canopy" is exactly the /canopy write-path bug this guards.
    ['returns an empty string when the cookie is absent', 'csrftoken_canopy=abc', 'csrftoken', ''],
    ['url-decodes the value', 'csrftoken=a%2Bb', 'csrftoken', 'a+b'],
  ])('%s', (_, cookies, name, value) => {
    expect(readCookieFrom(cookies, name)).toBe(value)
  })
})
