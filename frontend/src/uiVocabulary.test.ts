import ts from 'typescript'
import { describe, expect, it } from 'vitest'

/**
 * The words `docs/ui-vocabulary.md` says not to put on a member's screen stay off it.
 *
 * It parses every non-test `.ts` and `.tsx` file under `src/` (the TypeScript compiler's syntax
 * tree, so comments and code between tags are never read as text) and checks the text a person
 * can read: JSX text, string literals, and a raw `{x.status}` / `{x.origin}` rendered as a JSX
 * child. Code values (`'manual'` as a `turn_mode`,
 * `'canopy_web_chat'` as an origin, `'turn'` as a key) are string literals too, so a rule that
 * would hit them reads only JSX text, prose (a string with a space in it), or a whole
 * capitalised label.
 *
 * A hit fails with its file, line and rule. Fix the word (the doc's "Say" column). Where the
 * doc keeps the word (an admin or operator screen), or the text is not the retired word, add an
 * `EXEMPT` entry: the file, the rule, the line's text when it is one line (omit it only when
 * the whole screen keeps the word), and the reason.
 */

type Where = 'jsx' | 'prose' | 'any'

interface Rule {
  id: string
  name: string
  /**
   * Which text it reads: `jsx` JSX text only; `prose` JSX text and strings with a space in
   * them (a sentence, not a key or a test id); `any` every string too.
   */
  where: Where
  test: (text: string) => boolean
}

/**
 * "turn" the verb, not the unit of work: "turn it on", "turn Microphone on", "turns it into
 * words", "to turn", "in turn". Also "Turn mode", which the doc keeps on admin screens.
 */
const TURN_VERB = /\b(?:turns?|turned|turning) (?!is\b|was\b|has\b|ran\b|runs\b)(?:[\w’']+ ){0,4}?(?:on|off|into)\b|\b(?:turns?|turned|turning) (?:it|them|this|that|out|up|green|red|back|around|over|amber|private|public)\b|\b(?:in|to) turn\b|\bturn[- ]modes?\b/gi

const RULES: Rule[] = [
  { id: 'new-chat', name: '"New chat" (say "New session" or "Ask <agent>")', where: 'any', test: (t) => /\bnew chat\b/i.test(t) },
  { id: 'turn-log', name: '"Turn log" (say "Activity")', where: 'any', test: (t) => /\bturn log\b/i.test(t) },
  { id: 'knowledge-base', name: '"knowledge base" (say "Knowledge")', where: 'any', test: (t) => /\bknowledge base\b/i.test(t) },
  { id: 'turn-label', name: '"Turn" / "Turns" as a label (say "Run" / "Runs", or "Activity")', where: 'any', test: (t) => /^Turns?$/.test(t.trim()) },
  {
    id: 'turn-prose',
    name: '"turn" in prose (say "run")',
    where: 'prose',
    test: (t) => /\bturns?\b|\bturn['’]s\b/i.test(t.replace(TURN_VERB, '')),
  },
  {
    id: 'chat-label',
    name: '"Chat" / "Conversation" as a label or heading (say "Session")',
    where: 'any',
    test: (t) => /^(?:Chats?|Conversations?)$/.test(t.trim()),
  },
  {
    id: 'mode-label',
    name: '"Manual" / "Auto" as a mode label (say "Asks first" / "Acts on its own")',
    where: 'any',
    test: (t) => /^(Manual|Auto)$/.test(t.trim()),
  },
  { id: 'mode-label-lower', name: 'manual / auto as a mode label', where: 'jsx', test: (t) => /^(manual|auto)$/.test(t.trim()) },
  {
    id: 'mode-prose',
    name: 'manual / auto mode in prose (say "asks first" / "acts on its own")',
    where: 'any',
    test: (t) => /\b(manual|auto) mode\b|\bruns? (manual|auto)\b|\bno turn\b/i.test(t),
  },
  {
    id: 'guest',
    name: '"guest" for someone in only a workspace\'s apps (say "app member")',
    where: 'any',
    test: (t) => /\bguests?\b/i.test(t),
  },
  {
    id: 'trigger-enum',
    name: 'a raw trigger enum (use `triggerLabel`)',
    where: 'jsx',
    test: (t) => /\b(canopy_web_chat|canopy_scheduler|ace_web|site_message)\b/.test(t),
  },
]

/** Not a word rule: `{x.status}` or `{x.origin}` rendered as a JSX child shows the enum. */
const RAW_ENUM = {
  id: 'raw-enum',
  name: 'a raw status / origin as JSX text (use `StatusChip` / `statusWord`, or `triggerLabel`)',
}

interface Exemption {
  path: string
  rule: string
  /** Text the hit's line contains. Omitted: the whole file keeps the word for this rule. */
  line?: string
  why: string
}

// Where the doc keeps a word, or a rule hits text that is not the retired word. Paths relative
// to `frontend/`. Each names one rule, and one line unless the whole screen is the point.
const EXEMPT: Exemption[] = [
  { path: 'src/api/guests.ts', rule: 'guest', line: '/api/workspaces/guest-of', why: 'an API path, not text on a screen' },
  { path: 'src/components/AppLayout/AppLayout.tsx', rule: 'guest', line: '@/api/guests', why: 'an import path' },
  { path: 'src/workspace/WorkspaceProvider.tsx', rule: 'guest', line: '../api/guests', why: 'an import path' },
  { path: 'src/lib/workspaceRoles.ts', rule: 'guest', line: "role === 'guest'", why: 'the stored role, accepted as an alias of app_member' },
  // Admin and operator screens, where the doc keeps Runner, Triggers and Turn mode.
  { path: 'src/pages/WorkspaceAdmissionRulesPage.tsx', rule: 'mode-prose', line: 'run in auto mode', why: 'admission rules: workspace admins; the rule action is named "run in auto mode"' },
  { path: 'src/pages/agents/CapabilityParts.tsx', rule: 'turn-prose', line: 'l.turn_id ?', why: 'capability leases: operators; a lease names the turn id that holds it' },
  { path: 'src/components/chat/NewChatMenu.tsx', rule: 'mode-label', line: '>Auto<', why: '"Run on: Auto" picks a runner, not an approval mode' },
  { path: 'src/components/work/viewState.ts', rule: 'mode-label', line: "label: 'Manual'", why: 'a task sort: your own manual order, not an approval mode' },
  { path: 'src/pages/health/WorkspaceHealthPage.tsx', rule: 'mode-label', line: "'Auto'", why: 'Health (admins only) shows an agent\'s Turn mode, which the doc keeps on admin screens' },
  { path: 'src/pages/memory/SearchHistory.tsx', rule: 'turn-prose', line: 'const TURN_START', why: 'the purpose string the server stamps on a look-up (apps/contacts/people.py), matched, not shown' },
]

/**
 * Screens that still say a retired word, by rule, with how many lines do: operator and admin
 * screens (runners, the supervisor, Health, admission rules, retention), statuses from other
 * domains not yet put into words, and Session info's runner row. Not exemptions: the list only
 * shrinks. More lines than listed in one of these files fails like any other hit; a count that
 * drops should be lowered, and an entry with nothing left fails until it is removed.
 */
const NOT_YET: { path: string; rule: string; lines: number }[] = [
  { path: 'src/components/agents/AgentRouting.tsx', rule: 'turn-prose', lines: 3 },
  { path: 'src/components/chat/SessionInfoPanel.tsx', rule: 'turn-prose', lines: 1 },
  { path: 'src/components/ddd/NarrativeLanding.tsx', rule: 'raw-enum', lines: 1 },
  { path: 'src/components/projects/ProposalCard.tsx', rule: 'raw-enum', lines: 1 },
  { path: 'src/components/runners/RunnersTable.tsx', rule: 'raw-enum', lines: 2 },
  { path: 'src/components/runners/RunnersTable.tsx', rule: 'turn-prose', lines: 2 },
  { path: 'src/components/supervisor/HoldStopPanel.tsx', rule: 'turn-prose', lines: 3 },
  { path: 'src/components/supervisor/QueuedTurns.tsx', rule: 'turn-prose', lines: 3 },
  { path: 'src/components/supervisor/RunnerCredentials.tsx', rule: 'turn-prose', lines: 1 },
  { path: 'src/components/supervisor/RunnerDirected.tsx', rule: 'turn-prose', lines: 1 },
  { path: 'src/components/supervisor/RunnerDrills.tsx', rule: 'turn-label', lines: 1 },
  { path: 'src/components/supervisor/RunnerDrills.tsx', rule: 'turn-prose', lines: 1 },
  { path: 'src/components/supervisor/RunnerFlags.tsx', rule: 'turn-prose', lines: 1 },
  { path: 'src/components/supervisor/RunnerSessions.tsx', rule: 'turn-prose', lines: 1 },
  { path: 'src/components/supervisor/RunnerStatus.tsx', rule: 'turn-prose', lines: 1 },
  { path: 'src/components/supervisor/SessionFeed.tsx', rule: 'turn-prose', lines: 4 },
  { path: 'src/components/vault/SecretSealCard.tsx', rule: 'raw-enum', lines: 1 },
  { path: 'src/components/vault/VaultLog.tsx', rule: 'turn-prose', lines: 1 },
  { path: 'src/pages/BetaRequestsPage.tsx', rule: 'raw-enum', lines: 1 },
  { path: 'src/pages/RunnerInvitationApprovePage.tsx', rule: 'raw-enum', lines: 1 },
  { path: 'src/pages/RunnerInvitationApprovePage.tsx', rule: 'turn-prose', lines: 2 },
  { path: 'src/pages/SettingsPage.tsx', rule: 'raw-enum', lines: 1 },
  { path: 'src/pages/WorkspaceAdmissionRulesPage.tsx', rule: 'turn-prose', lines: 7 },
  { path: 'src/pages/WorkspaceAppCustomizePage.tsx', rule: 'raw-enum', lines: 1 },
  { path: 'src/pages/WorkspaceRetentionPage.tsx', rule: 'turn-prose', lines: 5 },
  { path: 'src/pages/WorkspaceRunnersPage.tsx', rule: 'turn-prose', lines: 4 },
  { path: 'src/pages/agentTopology.ts', rule: 'mode-prose', lines: 1 },
  { path: 'src/pages/agentTopology.ts', rule: 'turn-prose', lines: 1 },
  { path: 'src/pages/agents/AgentCredentialAlertsSection.tsx', rule: 'turn-prose', lines: 2 },
  { path: 'src/pages/agents/AgentDefinitionSection.tsx', rule: 'raw-enum', lines: 2 },
  { path: 'src/pages/agents/CapabilityParts.tsx', rule: 'mode-prose', lines: 1 },
  { path: 'src/pages/agents/CapabilityParts.tsx', rule: 'raw-enum', lines: 1 },
  { path: 'src/pages/agents/CheckinParts.tsx', rule: 'raw-enum', lines: 1 },
  { path: 'src/pages/health/RelationsView.tsx', rule: 'raw-enum', lines: 1 },
  { path: 'src/pages/health/WorkspaceAnalyticsPage.tsx', rule: 'chat-label', lines: 2 },
  { path: 'src/pages/health/WorkspaceAnalyticsPage.tsx', rule: 'turn-label', lines: 4 },
  { path: 'src/pages/health/WorkspaceAnalyticsPage.tsx', rule: 'turn-prose', lines: 9 },
  { path: 'src/pages/health/WorkspaceHealthPage.tsx', rule: 'turn-prose', lines: 5 },
  { path: 'src/pages/health/WorkspaceNetworkPage.tsx', rule: 'turn-label', lines: 2 },
  { path: 'src/pages/health/WorkspaceNetworkPage.tsx', rule: 'turn-prose', lines: 4 },
  { path: 'src/pages/hostSites/ConnectionTester.tsx', rule: 'raw-enum', lines: 1 },
  { path: 'src/pages/projects/KnowledgeBasePage.tsx', rule: 'raw-enum', lines: 1 },
  { path: 'src/pages/runner/RunnerOverview.tsx', rule: 'turn-prose', lines: 1 },
  { path: 'src/pages/topology/panels/AgentPanel.tsx', rule: 'turn-prose', lines: 1 },
  { path: 'src/pages/topology/panels/RunnerPanel.tsx', rule: 'raw-enum', lines: 1 },
  { path: 'src/pages/vault/VaultPage.tsx', rule: 'turn-prose', lines: 1 },
]

const raw = import.meta.glob('./**/*.{ts,tsx}', { query: '?raw', import: 'default', eager: true }) as Record<string, string>
const sources = Object.entries(raw)
  .map(([key, text]) => [`src/${key.slice(2)}`, text] as const)
  .filter(([path]) => !/\.test\.tsx?$/.test(path) && !path.endsWith('.d.ts') && !path.endsWith('generated.ts') && !path.includes('/testing'))

interface Hit {
  path: string
  line: number
  rule: string
  /** The source line, for an exemption's `line` to match. */
  source: string
  text: string
}

type Shown = { kind: 'jsx' | 'string' | 'enum'; prose: boolean; line: number; text: string }

/**
 * Every piece of a file a person can read, from its syntax tree: JSX text, string literals
 * (and template pieces; prose when given to a JSX attribute or holding a space), and a
 * `{a.b.status}` / `{a.b.origin}` JSX child. Comments are not in the tree.
 */
function shownText(path: string, code: string): Shown[] {
  // No parent pointers (a third of the parse): the visit passes each node's parent itself.
  const src = ts.createSourceFile(path, code, ts.ScriptTarget.Latest, false, path.endsWith('x') ? ts.ScriptKind.TSX : ts.ScriptKind.TS)
  const out: Shown[] = []
  const at = (n: ts.Node) => src.getLineAndCharacterOfPosition(n.getStart(src)).line + 1
  const visit = (n: ts.Node, parent: ts.Node | undefined) => {
    if (n.kind === ts.SyntaxKind.JsxText) {
      const text = (n as ts.JsxText).text
      // A multi-line text: report the line its words start on.
      const lead = text.length - text.trimStart().length
      if (text.trim()) out.push({ kind: 'jsx', prose: true, line: src.getLineAndCharacterOfPosition(n.getStart(src) + lead).line + 1, text })
    } else if (ts.isStringLiteral(n) || ts.isNoSubstitutionTemplateLiteral(n) || ts.isTemplateHead(n) || ts.isTemplateMiddle(n) || ts.isTemplateTail(n)) {
      const text = (n as ts.LiteralLikeNode).text
      // A one-word string is a key, a test id or a class, not a sentence.
      const prose = /\s/.test(text.trim())
      if (text.trim()) out.push({ kind: 'string', prose, line: at(n), text })
    } else if (ts.isJsxExpression(n) && n.expression && ts.isPropertyAccessExpression(n.expression)
      && ['status', 'origin'].includes(n.expression.name.text) && parent && (ts.isJsxElement(parent) || ts.isJsxFragment(parent))) {
      out.push({ kind: 'enum', prose: false, line: at(n), text: n.getText(src) })
    }
    ts.forEachChild(n, (child) => visit(child, n))
  }
  visit(src, undefined)
  return out
}

const ESCAPED: Record<string, string> = { n: '\n', t: '\t', r: '\r', b: '\b', f: '\f', v: '\v' }

/** The file with every escape sequence read the way a string literal (or an identifier) reads it,
 *  so each literal's value, each piece of JSX text and each property name is a substring of either
 *  the raw file or this. */
function unescaped(code: string): string {
  return code.replace(/\\(?:u\{([0-9a-fA-F]+)\}|u([0-9a-fA-F]{4})|x([0-9a-fA-F]{2})|([0-3][0-7]{0,2}|[4-7][0-7]?)|\r?\n|([\s\S]))/g,
    (_m, u1?: string, u2?: string, x?: string, octal?: string, ch?: string) => {
      const hex = u1 ?? u2 ?? x
      if (hex) return String.fromCodePoint(parseInt(hex, 16))
      if (octal) return String.fromCharCode(parseInt(octal, 8))
      return ch === undefined ? '' : ESCAPED[ch] ?? ch
    })
}

/**
 * Every word a rule can match, as one pattern built once. Each rule's match in a piece of text
 * contains one of these with the same word boundaries, and the text sits in the file between
 * delimiters that are not word characters (quotes, backticks, `>`, `<`, `{`, `}`), so the file
 * (raw, or with its escapes read) contains it too. `TURN_VERB` only removes text, at word
 * boundaries, so what is left still matches `\bturns?\b` where the original did.
 *
 * The labels are a whole text (`^Chat$`, `^Auto$` once trimmed), so their word is followed by
 * nothing but white space and the end of the text: a closing quote or backtick, a `${`, or the
 * `<` / `{` that ends a JSX text. "manual mode" and "runs auto" are the prose forms.
 */
const RULE_WORDS = new RegExp([
  String.raw`\bnew chat\b`, String.raw`\bturns?\b`, String.raw`\bknowledge base\b`, String.raw`\bguests?\b`,
  String.raw`\b(?:chats?|conversations?|manual|auto)\s*(?:['"\x60<{$]|mode\b)`, String.raw`\bruns? (?:manual|auto)\b`,
  'canopy_web_chat', 'canopy_scheduler', 'ace_web', 'site_message',
].join('|'), 'i')
/** `{x.status}` / `{x.origin}` needs JSX, so a `.tsx` file, and the property name in the code
 *  right before the `}` that closes the expression (white space or a comment between). */
const ENUM_NAMES = /\b(?:status|origin)\s*(?:\}|\/[/*])/

/** Could any rule hit in this file? A cheap superset of `readHits`, so only the files that might
 *  are parsed (parsing is nearly all of this test's time). The self-test below proves it on
 *  escapes, line continuations, case and every kind of text the scan reads. */
function mayHit(path: string, code: string): boolean {
  return [code, unescaped(code)].some((t) => RULE_WORDS.test(t) || (path.endsWith('x') && ENUM_NAMES.test(t)))
}

const parsed = new Map<string, Hit[]>()

/** Every rule a file's text breaks, before exemptions. One hit per rule per line. */
function rawHits(path: string, code: string): Hit[] {
  const key = `${path}\0${code}`
  if (!parsed.has(key)) parsed.set(key, readHits(path, code))
  return parsed.get(key)!
}

function readHits(path: string, code: string, { prefilter = true } = {}): Hit[] {
  if (prefilter && !mayHit(path, code)) return []
  const lines = code.split('\n')
  const found = new Map<string, Hit>()
  const add = (rule: string, line: number, words: string) => {
    const key = `${line} ${rule}`
    if (!found.has(key)) found.set(key, { path, line, rule, source: lines[line - 1] ?? '', text: words.trim().slice(0, 80) })
  }
  for (const t of shownText(path, code)) {
    if (t.kind === 'enum') {
      add(RAW_ENUM.id, t.line, t.text)
      continue
    }
    for (const rule of RULES) {
      if (rule.where === 'jsx' && t.kind !== 'jsx') continue
      if (rule.where === 'prose' && !t.prose) continue
      if (rule.test(t.text)) add(rule.id, t.line, t.text)
    }
  }
  return [...found.values()].sort((a, b) => a.line - b.line)
}

const exempts = (x: Exemption, h: Hit) => x.path === h.path && x.rule === h.rule && (x.line === undefined || h.source.includes(x.line))

function hits(path: string, text: string): Hit[] {
  return rawHits(path, text).filter((h) => !EXEMPT.some((x) => exempts(x, h)))
}

/** Hits left once each `NOT_YET` file's known count is taken off, and the entries whose count is wrong. */
function outstanding(found: Hit[]): { left: Hit[]; wrong: string[] } {
  const by = new Map<string, Hit[]>()
  for (const h of found) by.set(`${h.path} ${h.rule}`, [...(by.get(`${h.path} ${h.rule}`) ?? []), h])
  const wrong: string[] = []
  for (const x of NOT_YET) {
    const key = `${x.path} ${x.rule}`
    const n = by.get(key)?.length ?? 0
    // More lines than listed is a new hit. Fewer is lines fixed (perhaps by another change in
    // flight), so it does not fail; none at all means the entry goes.
    if (n === 0 || n > x.lines) wrong.push(`${key}: listed ${x.lines}, found ${n}`)
    else by.delete(key)
  }
  return { left: [...by.values()].flat(), wrong }
}

const ruleName = (id: string) => (id === RAW_ENUM.id ? RAW_ENUM.name : RULES.find((r) => r.id === id)?.name ?? id)
const show = (h: Hit) => `${h.path}:${h.line} ${ruleName(h.rule)}: ${h.text}`

describe('UI vocabulary (docs/ui-vocabulary.md)', () => {
  it('finds the sources it scans, .ts and .tsx', () => {
    expect(sources.filter(([p]) => p.endsWith('.tsx')).length).toBeGreaterThan(100)
    expect(sources.filter(([p]) => p.endsWith('.ts')).length).toBeGreaterThan(100)
  })

  it("puts none of the doc's retired words on a member's screen", () => {
    const { left, wrong } = outstanding(sources.flatMap(([path, text]) => hits(path, text)))
    expect(left.map(show)).toEqual([])
    // A NOT_YET file with more lines than listed has a new hit: fix that line. One with none
    // left: remove its entry.
    expect(wrong).toEqual([])
  }, 60_000)

  it('exempts only texts that are still there, under a rule that still hits them', () => {
    const paths = new Map<string, string>(sources)
    const ids = new Set([...RULES.map((r) => r.id), RAW_ENUM.id])
    const stale = EXEMPT.filter((x) => {
      const text = paths.get(x.path)
      return !text || !ids.has(x.rule) || !rawHits(x.path, text).some((h) => exempts(x, h))
    })
    expect(stale).toEqual([])
  }, 60_000)

  it('exempts one rule at a time, never a whole file for every rule', () => {
    expect(EXEMPT.filter((x) => !x.rule || !x.why)).toEqual([])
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
      `<p>Its content is hidden: you may not read this turn's prompt.</p>`,
      `<h2>Chat</h2>`,
      `<span className="x">{t.status}</span>`,
      `<span>{turn.origin} · {who}</span>`,
    ].join(';\n')
    expect(hits('sample.tsx', sample).map((h) => h.rule)).toEqual([
      'new-chat', 'turn-label', 'turn-prose', 'mode-label', 'mode-label-lower', 'turn-prose', 'mode-prose',
      'knowledge-base', 'trigger-enum', 'turn-prose', 'chat-label', 'raw-enum', 'raw-enum',
    ])
    // A .ts file has no JSX: its prose strings are read, its keys are not.
    expect(hits('sample.ts', `throw new Error('Could not load what a turn here may do.')`).map((h) => h.rule)).toEqual(['turn-prose'])
  })

  it('leaves code values, verbs and attributes alone', () => {
    const fine = [
      `if (mode === 'manual') return <span>{label}</span>`,
      `const kind = 'turn'`,
      `const url = '/api/turns/'`,
      `<p>Tap and talk. Your laptop turns it into words.</p>`,
      `<p>Turn it on in Settings.</p>`,
      `<span title={t.status} data-status={t.status}>{statusWord('run', t.status).label}</span>`,
      'const s = `${t.status}`',
      `if (t.status === 'done') { return null }`,
    ].join(';\n')
    expect(hits('fine.tsx', fine).map(show)).toEqual([])
  })

  it('exempts by rule and by line, not the whole file', () => {
    // NewChatMenu keeps `>Auto<` (its runner picker) under one rule: another line with the
    // word, and another rule in the same file, are still caught.
    const text = ['<SelectItem value="auto">Auto</SelectItem>', "const MODE = { auto: 'Auto' }", '<p>this turn</p>'].join(';\n')
    expect(hits('src/components/chat/NewChatMenu.tsx', text).map((h) => `${h.line} ${h.rule}`)).toEqual(['2 mode-label', '3 turn-prose'])
  })
  it('parses only files a rule could hit, and skips none it would hit (escapes, case, every kind of text)', () => {
    const skipped = sources.filter(([path, code]) => !mayHit(path, code)).length
    // The point of the prefilter: a good share of the sources are never parsed.
    expect(skipped).toBeGreaterThan(sources.length / 2)

    // Texts each rule hits, at the edges of the text and inside it, in several cases.
    const texts = [
      'New chat', 'start a new chat here', 'Turn log', 'the turn log', 'Turn', 'Turns', 'this turn ran', "this turn's prompt", 'turns',
      'No knowledge base', 'Chat', 'Chats', 'Conversation', 'Conversations', 'Manual', 'Auto', 'manual', 'auto', ' Auto ',
      'runs in manual mode', 'it runs auto', 'it runs auto, then stops', 'run manual, always', 'no turn yet', 'a guest here', 'guests', 'canopy_web_chat', 'via site_message',
      'turn it on, then this turn', 'in turn the turns', 'Manual\\t', 'Chat\\n ', 'auto\\u0020', 'Turn\\x20',
    ]
    const variants = (t: string) => [t, t.toUpperCase(), t.toLowerCase(), t[0].toUpperCase() + t.slice(1)]
    // Ways to spell a text in a literal that the raw file does not show, one character at a time.
    const spellings = (t: string): string[] => {
      const out = [t]
      for (let i = 0; i < t.length; i++) {
        const code = t.charCodeAt(i)
        const hex = code.toString(16).padStart(4, '0')
        for (const esc of [`\\u${hex}`, `\\u{${code.toString(16)}}`, `\\x${hex.slice(2)}`, `\\${code.toString(8)}`, `\\\n${t[i]}`, `\\${t[i]}`]) {
          out.push(t.slice(0, i) + esc + t.slice(i + 1))
        }
      }
      return out
    }
    // Where a text can sit. `spell`: also spelled with escapes (a quoted string, a template's
    // head and tail; the other string forms read escapes the same way).
    const wraps: [string, (t: string) => string, boolean][] = [
      ['a.ts', (t) => `export const s = '${t}'`, true],
      ['a.ts', (t) => `export const s = "${t}"`, false],
      ['a.ts', (t) => `export const s = \`${t}\``, false],
      ['a.ts', (t) => `export const s = \`${t}\${x}tail\``, true],
      ['a.ts', (t) => `export const s = \`head\${x}${t}\${y}tail\``, false],
      ['a.ts', (t) => `export const s = \`head\${x}${t}\``, true],
      // JSX text and JSX attributes take no escapes.
      ['a.tsx', (t) => `export const A = () => <p>${t}</p>`, false],
      ['a.tsx', (t) => `export const A = () => <p>{x}${t}<b /></p>`, false],
      ['a.tsx', (t) => `export const A = () => <p>${t}{x}</p>`, false],
      ['a.tsx', (t) => `export const A = () => <p title="${t}" />`, false],
    ]
    // Every form, one per statement, in one file per kind (one parse each, not one per form).
    const forms: Record<string, { code: string; line: number }[]> = { 'a.ts': [], 'a.tsx': [] }
    for (const base of texts) {
      for (const text of variants(base)) {
        for (const [path, wrap, spell] of wraps) {
          // Case and escapes are independent: every case as it is, every escape in the doc's own case.
          for (const form of spell && text === base ? spellings(text) : [text]) {
            const list = forms[path]
            const prev = list[list.length - 1]
            list.push({ code: wrap(form), line: prev ? prev.line + prev.code.split('\n').length : 1 })
          }
        }
      }
    }
    let hitting = 0
    const missed: string[] = []
    for (const [path, list] of Object.entries(forms)) {
      const hitLines = new Set(readHits(path, list.map((f) => f.code).join('\n'), { prefilter: false }).map((h) => h.line))
      for (const f of list) {
        if (!hitLines.has(f.line)) continue
        hitting++
        if (!mayHit(path, f.code)) missed.push(`${path}: ${f.code}`)
      }
    }
    expect(missed).toEqual([])
    expect(hitting).toBeGreaterThan(2000)

    // The raw status / origin, with the property name escaped or split from its dot.
    for (const code of ['<p>{t.status}</p>', '<p>{t.st\\u0061tus}</p>', '<p>{t.\n  origin /* why */}</p>', '<p>{a.b.\\u{6f}rigin}</p>',
      '<p>{t.status // the raw value\n}</p>', '<>{t.origin\n}</>']) {
      const tsx = `export const A = () => ${code}`
      expect(readHits('a.tsx', tsx, { prefilter: false }).map((h) => h.rule), code).toEqual(['raw-enum'])
      expect(mayHit('a.tsx', tsx), code).toBe(true)
    }
    // And a file with none of the words is skipped, not parsed.
    expect(mayHit('a.tsx', "export const A = () => <p title='Run it'>{x.state} returned · autoFocus · turnId · chatId</p>")).toBe(false)
  })
})
