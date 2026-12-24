/// <reference types="node" />
import { readFileSync } from 'node:fs'

import { describe, expect, it } from 'vitest'

// One look for native form controls (docs/architecture/frontend.md § Which control): the box, height,
// text size and focus come from `canopy-ui/tokens/controls.css`, not from each screen's classes.
const raw = import.meta.glob('./**/*.tsx', { query: '?raw', import: 'default', eager: true }) as Record<string, string>
const sources = Object.entries(raw).filter(([path]) => !path.endsWith('.test.tsx'))

// A control that is drawn differently on purpose, with why.
const OWN_LOOK: Record<string, string> = {
  './pages/ListenPage.tsx': 'the phone recorder: one large field, read at arm’s length',
}

/** The opening tags of native fields, with their line. */
function fields(text: string): { tag: string; line: number }[] {
  return [...text.matchAll(/<(?:input|textarea|select)\b(?:=>|[^>])*>/g)].map((m) => ({
    tag: m[0],
    line: text.slice(0, m.index).split('\n').length,
  }))
}

describe('native form controls', () => {
  it('are styled by the shared kit in every page', () => {
    expect(readFileSync('src/index.css', 'utf8')).toContain('@import "canopy-ui/tokens/controls.css";')
  })

  it('take only a width or a face from the screen, never a box of their own', () => {
    // A border and a fill together is a hand-copied box. A borderless field (`border-0`,
    // `border-transparent`) inside something that already has one is not.
    const own = sources.filter(([path]) => !(path in OWN_LOOK)).flatMap(([path, text]) =>
      fields(text)
        .filter(({ tag }) => /\bborder-(?:input|border)\b(?!.*border-transparent)/.test(tag.replace(/hover:\S+/g, '').replace(/\n/g, ' ')) || /\bbg-(?:background|card|input)\b/.test(tag))
        .map(({ line }) => `${path}:${line}`),
    )
    expect(own).toEqual([])
  })

  it('has no shared string of field classes either', () => {
    const copies = sources.flatMap(([path, text]) =>
      text.split('\n').flatMap((line, i) =>
        /^\s*(?:export )?const \w+ =.*['"`].*\bborder-(?:input|border)\b.*\bbg-background\b.*\bpx-/.test(line) && /field|input|select|control/i.test(line.split('=')[0])
          ? [`${path}:${i + 1}`]
          : [],
      ),
    )
    expect(copies).toEqual([])
  })

  it('has no stale exception', () => {
    expect(Object.keys(OWN_LOOK).filter((p) => !raw[p])).toEqual([])
  })
})
