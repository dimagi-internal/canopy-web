import { describe, expect, it } from 'vitest'

// One look for native form controls (docs/architecture/frontend.md § Dropdowns and other native controls): it comes from
// `canopy-ui/tokens/controls.css`, not from each screen's classes.
const raw = import.meta.glob('./**/*.tsx', { query: '?raw', import: 'default', eager: true }) as Record<string, string>
const css = import.meta.glob('./index.css', { query: '?raw', import: 'default', eager: true }) as Record<string, string>

describe('native form controls', () => {
  it('are styled by the shared kit in every page', () => {
    expect(css['./index.css']).toContain('@import "canopy-ui/tokens/controls.css";')
  })

  it('sit on the page, not on a grey fill: `--input` is their border colour', () => {
    const grey = Object.entries(raw).filter(([path]) => !path.endsWith('.test.tsx'))
      .flatMap(([path, text]) => text.split('\n').flatMap((line, i) => (/\bborder-input bg-input(?![/\w-])/.test(line) ? [`${path}:${i + 1}`] : [])))
    expect(grey).toEqual([])
  })
})
