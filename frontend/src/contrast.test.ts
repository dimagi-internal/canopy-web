/// <reference types="node" />
import { readFileSync } from 'node:fs'

import { describe, expect, it } from 'vitest'

// Every text colour of both themes reads: WCAG AA, 4.5:1, wherever the app puts it.
const css = readFileSync('packages/canopy-ui/src/tokens/tokens.css', 'utf8')
const at = css.indexOf('.dark {')
const THEMES = { light: css.slice(0, at), dark: css.slice(at) }

type Rgb = [number, number, number]

function rgb(L: number, C: number, H: number): Rgb {
  const a = C * Math.cos((H * Math.PI) / 180)
  const b = C * Math.sin((H * Math.PI) / 180)
  const l = (L + 0.3963377774 * a + 0.2158037573 * b) ** 3
  const m = (L - 0.1055613458 * a - 0.0638541728 * b) ** 3
  const s = (L - 0.0894841775 * a - 1.291485548 * b) ** 3
  const out = [
    4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
    -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
    -0.0041960863 * l - 0.7034186147 * m + 1.707614701 * s,
  ]
  return out.map((x) => {
    const c = Math.min(1, Math.max(0, x))
    return c <= 0.0031308 ? 12.92 * c : 1.055 * c ** (1 / 2.4) - 0.055
  }) as Rgb
}

function luminance(c: Rgb): number {
  const [r, g, b] = c.map((x) => (x <= 0.04045 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4))
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}

function ratio(a: Rgb, b: Rgb): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x)
  return (hi + 0.05) / (lo + 0.05)
}

/** `top` at 10% over `under`: what `bg-warning/10` behind `text-warning` is. */
const tint = (top: Rgb, under: Rgb) => top.map((x, i) => x * 0.1 + under[i] * 0.9) as Rgb

const TONES = ['primary', 'destructive', 'success', 'warning', 'info', 'special']
const GREYS = ['foreground', 'foreground-secondary', 'muted-foreground', 'foreground-subtle']

describe.each(Object.entries(THEMES))('%s theme', (_name, block) => {
  const token = Object.fromEntries(
    [...block.matchAll(/--([\w-]+):\s*oklch\(([\d.]+) ([\d.]+) ([\d.]+)\)/g)].map((m) => [m[1], rgb(+m[2], +m[3], +m[4])]),
  )
  it.each([...GREYS, ...TONES])('%s reads on the page and on a card', (name) => {
    expect(ratio(token[name], token.background)).toBeGreaterThanOrEqual(4.5)
    expect(ratio(token[name], token.card)).toBeGreaterThanOrEqual(4.5)
  })
  it.each(TONES)('%s reads on its own tint, and what is on its fill reads', (name) => {
    expect(ratio(token[name], tint(token[name], token.background))).toBeGreaterThanOrEqual(4.5)
    expect(ratio(token[name], tint(token[name], token.card))).toBeGreaterThanOrEqual(4.5)
    expect(ratio(token[`${name}-foreground`], token[name])).toBeGreaterThanOrEqual(4.5)
  })
  it('captions read on a muted surface', () => {
    expect(ratio(token['muted-foreground'], token.muted)).toBeGreaterThanOrEqual(4.5)
  })
})
