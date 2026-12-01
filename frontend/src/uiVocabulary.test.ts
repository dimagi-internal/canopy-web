import { describe, expect, it } from 'vitest'

/**
 * The words `docs/ui-vocabulary.md` says not to put on a member's screen stay off it.
 *
 * It reads every non-test `.tsx` file under `src/`, drops comments, and checks the text a
 * person can read: JSX text between tags, and string literals that hold prose or a label.
 * Code values (`'manual'` as a `turn_mode`, `'canopy_web_chat'` as an origin) are string
 * literals too, so the rules that would hit them only look at JSX text or capitalised labels.
 *
 * A hit fails with its file and line. Fix the word (the doc's "Say" column), or, for an
 * admin or operator screen where the doc keeps the word, add the file to `ADMIN_ONLY` with
 * the reason.
 */

// Admin and operator screens, where the doc keeps Runner, Triggers and Turn mode.
// Paths relative to `frontend/`, each with the reason.
const ADMIN_ONLY: Record<string, string> = {
  'src/pages/WorkspaceAdmissionRulesPage.tsx': 'admission rules: workspace admins; a rule action is "run in auto mode"',
  'src/pages/agents/CapabilityParts.tsx': "capability leases: operators; a lease names the turn that holds it",
  'src/pages/health/WorkspaceHealthPage.tsx': 'Health: workspace admins and owners only (AdminOnly)',
  'src/pages/health/WorkspaceAnalyticsPage.tsx': 'Analytics: workspace admins and owners only (AdminOnly)',
  'src/pages/health/WorkspaceNetworkPage.tsx': 'Network: workspace admins and owners only (AdminOnly)',
}

// One text in one file that a rule matches but that is not the retired word. Each with its reason.
const NOT_THE_WORD: { path: string; text: string; why: string }[] = [
  { path: 'src/components/chat/NewChatMenu.tsx', text: 'Auto', why: '"Run on: Auto" picks a runner, not an approval mode' },
]

interface Rule {
  name: string
  /** Which text it reads: JSX text only, or JSX text and string literals. */
  where: 'jsx' | 'any'
  test: (text: string) => boolean
}

const RULES: Rule[] = [
  { name: '"New chat" (say "New session" or "Ask <agent>")', where: 'any', test: (t) => /\bnew chat\b/i.test(t) },
  { name: '"Turn log" (say "Activity")', where: 'any', test: (t) => /\bturn log\b/i.test(t) },
  { name: '"knowledge base" (say "Knowledge")', where: 'any', test: (t) => /\bknowledge base\b/i.test(t) },
  { name: '"Turns" as a label (say "Activity" or "Runs")', where: 'any', test: (t) => t.trim() === 'Turns' },
  {
    name: '"Manual" / "Auto" as a mode label (say "Asks first" / "Acts on its own")',
    where: 'any',
    test: (t) => /^(Manual|Auto)$/.test(t.trim()),
  },
  { name: 'manual / auto as a mode label', where: 'jsx', test: (t) => /^(manual|auto)$/.test(t.trim()) },
  {
    name: 'manual / auto mode in prose (say "asks first" / "acts on its own")',
    where: 'any',
    test: (t) => /\b(manual|auto) mode\b|\bruns? (manual|auto)\b|\bno turn\b/i.test(t),
  },
  {
    name: 'a raw trigger enum (use `triggerLabel`)',
    where: 'jsx',
    test: (t) => /\b(canopy_web_chat|canopy_scheduler|ace_web|site_message)\b/.test(t),
  },
]

const raw = import.meta.glob('./**/*.tsx', { query: '?raw', import: 'default', eager: true }) as Record<string, string>
const sources = Object.entries(raw)
  .map(([key, text]) => [`src/${key.slice(2)}`, text] as const)
  .filter(([path]) => !path.endsWith('.test.tsx'))

/** Blank out comments, keeping line numbers. Good enough for this repo's sources. */
function stripComments(text: string): string {
  const blank = (m: string) => m.replace(/[^\n]/g, ' ')
  return text
    .replace(/\{\/\*[\s\S]*?\*\/\}/g, blank)
    .replace(/\/\*[\s\S]*?\*\//g, blank)
    .replace(/(^|[^:'"`\\])\/\/[^\n]*/g, (m, lead: string) => lead + blank(m.slice(lead.length)))
}

const JSX_TEXT = />([^<>{}]+)</g
const STRING = /'((?:\\.|[^'\\\n])*)'|"((?:\\.|[^"\\\n])*)"|`((?:\\.|[^`\\])*)`/g

function lineOf(text: string, index: number): number {
  return text.slice(0, index).split('\n').length
}

function hits(path: string, text: string): string[] {
  const body = stripComments(text)
  // One hit per rule per line: the same words can match as JSX text and as a string.
  const found = new Map<string, string>()
  const check = (fragment: string, index: number, kind: 'jsx' | 'string') => {
    const words = fragment.trim()
    if (NOT_THE_WORD.some((x) => x.path === path && x.text === words)) return
    const line = lineOf(body, index + fragment.search(/\S|$/))
    for (const rule of RULES) {
      if (rule.where === 'jsx' && kind !== 'jsx') continue
      const key = `${path}:${line} ${rule.name}`
      if (rule.test(fragment) && !found.has(key)) found.set(key, `${key}: ${words.slice(0, 80)}`)
    }
  }
  for (const m of body.matchAll(JSX_TEXT)) check(m[1], (m.index ?? 0) + 1, 'jsx')
  for (const m of body.matchAll(STRING)) check(m[1] ?? m[2] ?? m[3] ?? '', (m.index ?? 0) + 1, 'string')
  return [...found.values()]
}

describe('UI vocabulary (docs/ui-vocabulary.md)', () => {
  it('finds the sources it scans', () => {
    expect(sources.length).toBeGreaterThan(100)
  })

  it("puts none of the doc's retired words on a member's screen", () => {
    const found = sources.filter(([path]) => !(path in ADMIN_ONLY)).flatMap(([path, text]) => hits(path, text))
    expect(found).toEqual([])
  })

  it('lists only admin files that exist and still need it', () => {
    const paths = new Map<string, string>(sources)
    const stale = Object.keys(ADMIN_ONLY).filter((path) => !paths.has(path) || hits(path, paths.get(path)!).length === 0)
    expect(stale).toEqual([])
  })

  it('exempts only texts that are still there', () => {
    const paths = new Map<string, string>(sources)
    expect(NOT_THE_WORD.filter((x) => !paths.get(x.path)?.includes(`>${x.text}<`))).toEqual([])
  })

  it('catches the words it is meant to', () => {
    const sample = [
      `<button>New chat</button>`,
      `<Th>Turns</Th>`,
      `const LABEL = { manual: 'Manual' }`,
      `<span>auto</span>`,
      `const s = 'An editor\\'s turns always run manual'`,
      `<p>No knowledge base here</p>`,
      `<td>canopy_web_chat</td>`,
    ].join('\n')
    expect(hits('sample.tsx', sample)).toHaveLength(7)
    expect(hits('sample.tsx', `if (mode === 'manual') return <span>{label}</span>`)).toEqual([])
  })
})
