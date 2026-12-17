// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'

import { parseOrigins } from './hostSites/parse'

/**
 * The URL box is the field this page exists for, and the one nobody gets right
 * first time: people paste from an address bar (trailing slash), paste several
 * at once (commas), and press enter between them (newlines). Refusing any of
 * those would be pedantry that reads as "the site would not connect".
 */
describe('reading the URLs someone actually pastes', () => {
  it.each([
    ['takes one per line', 'https://a.test\nhttps://b.test', ['https://a.test', 'https://b.test']],
    ['takes commas too', 'https://a.test, https://b.test', ['https://a.test', 'https://b.test']],
    // `https://host/` is not a valid `frame-ancestors` entry, and it is exactly
    // what a copy-paste produces.
    ['trims the trailing slash an address bar gives you', 'https://a.test/', ['https://a.test']],
    ['ignores blank lines rather than sending empty strings', '\n\nhttps://a.test\n\n', ['https://a.test']],
    ['is empty for empty input, so the server sees an explicit no-URLs', '   ', []],
  ])('%s', (_, pasted, origins) => {
    expect(parseOrigins(pasted)).toEqual(origins)
  })
})

import { parseKeys } from './hostSites/parse'

/**
 * Several keys at once is the normal state during a rotation — publish the new
 * one beside the old, switch the signer, remove the old — so the box has to
 * take more than one without being fussy about how they are separated.
 */
describe('reading pasted signing keys', () => {
  const A = '-----BEGIN PUBLIC KEY-----\nAAAA\n-----END PUBLIC KEY-----'
  const B = '-----BEGIN PUBLIC KEY-----\nBBBB\n-----END PUBLIC KEY-----'

  it.each([
    ['takes one', A, [A]],
    ['takes two pasted back to back', `${A}\n${B}`, [A, B]],
    ['tolerates the surrounding whitespace a paste brings', `\n\n  ${A}  \n\n`, [A]],
    ['is empty for empty input, so the server sees an explicit none', '   ', []],
    ['ignores trailing junk that is not a key', `${A}\nthanks!`, [A]],
  ])('%s', (_, pasted, keys) => {
    expect(parseKeys(pasted)).toEqual(keys)
  })
})
