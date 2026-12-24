import { describe, expect, it } from 'vitest'

const raw = import.meta.glob('./**/*.tsx', { query: '?raw', import: 'default', eager: true }) as Record<string, string>
const sources = Object.entries(raw)
  .map(([path, text]) => [path.slice(2), text.replace(/\/\*[\s\S]*?\*\/|^\s*\/\/.*$/gm, (c) => c.replace(/[^\n]/g, ' '))] as const)
  .filter(([path]) => !path.endsWith('.test.tsx'))

describe('wide tables', () => {
  it('scans the app', () => {
    expect(sources.length).toBeGreaterThan(300)
  })

  it('lets a wide table scroll inside itself, so a phone never scrolls the whole page', () => {
    const bare = sources.flatMap(([path, text]) => [...text.matchAll(/<table\b/g)]
      .filter((m) => !/<[^<]*\boverflow-[^<]*>\s*$/.test(text.slice(0, m.index)))
      .map((m) => `${path}:${text.slice(0, m.index).split('\n').length}`))
    expect(bare).toEqual([])
  })
})
