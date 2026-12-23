import { describe, expect, it } from 'vitest'

// One control per job (docs/architecture/frontend.md § Which control). Each check finds a
// hand-built copy of something `canopy-ui/ui` or a shared component already draws; the fix is to
// use the shared one. A file that must differ is listed with why, and a stale entry fails.
const raw = import.meta.glob('./**/*.tsx', { query: '?raw', import: 'default', eager: true }) as Record<string, string>
const sources = Object.entries(raw)
  .map(([path, text]) => [path.slice(2), text.replace(/\/\*[\s\S]*?\*\/|^\s*\/\/.*$/gm, (c) => c.replace(/[^\n]/g, ' '))] as const)
  .filter(([path]) => !path.endsWith('.test.tsx'))

function found(pattern: RegExp, except: Record<string, string> = {}): string[] {
  const hits = sources.flatMap(([path, text]) =>
    [...text.matchAll(pattern)].map((m) => ({ path, at: `${path}:${text.slice(0, m.index).split('\n').length}` })))
  const stale = Object.keys(except).filter((path) => !hits.some((h) => h.path === path)).map((path) => `${path}: stale exception`)
  return [...hits.filter((h) => !(h.path in except)).map((h) => h.at), ...stale]
}

describe('shared controls', () => {
  it('scans the app', () => {
    expect(sources.length).toBeGreaterThan(300)
  })

  it('asks, tells and prompts inside the app: confirmAction, showNotice, askText', () => {
    expect(found(/\bwindow\.(?:confirm|alert|prompt)\(/g)).toEqual([])
  })

  it('draws a choice, a switch, tabs and a menu with the shared one: Segmented, Switch, ObjectTabs or ViewTabs, DropdownMenu or ContextMenu', () => {
    expect(found(/role="(?:radiogroup|switch|tablist|menu)"/g, {
      'pages/WorkspaceTaskSettingsPage.tsx': 'colour swatches, each drawn as the label it makes',
    })).toEqual([])
  })

  it('draws a filled or outlined button with Button, and a pill that is on or off with Chip', () => {
    // The opening tag of a raw <button>: a brand fill, or a border with padding on a rounded box.
    expect(found(/<button\b(?=(?:=>|[^>])*?(?:\bbg-primary (?:[^"'`]*\s)?text-primary-foreground|["'`\s]rounded(?:-md|-lg|-full)? border (?:[^"'`]*\s)?px-))(?:=>|[^>])*>/g, {
      'components/chat/SealedAttachments.tsx': 'a file row in a message, in the bubble’s own colour',
      'components/settings/SecurityCard.tsx': 'a warning you press to go to what it warns about',
      'pages/SupervisorPage.tsx': 'a warning you press to go to what it warns about',
      'components/supervisor/AgentKpiCard.tsx': 'the mode stamp on a phone card',
      'components/supervisor/RunnerStatus.tsx': 'a whole card that opens',
      'pages/topology/map/AgentCard.tsx': 'a box on the map',
      'pages/topology/map/OwnerLane.tsx': 'a box on the map',
      'pages/topology/map/RunnerChip.tsx': 'a box on the map',
    })).toEqual([])
  })

  it('goes back with BackLink', () => {
    expect(found(/<(?:Link|a)\b(?:=>|[^>])*>\s*←/g)).toEqual([])
  })
})
