import { afterAll, beforeAll, describe, expect, it, vi } from 'vitest'
import {
  DEFAULT_FILTERS,
  ANSWERED_BY_EMAIL,
  NOTHING_SAID,
  NO_RUNNER,
  buildTree,
  childLinks,
  deleteConsequence,
  folderKey,
  isNewSession,
  linkKind,
  matches,
  sessionMode,
  sessionBelow,
  sessionReference,
  sessionState,
  shortAge,
  type IdeFilters,
  type IdeSession,
} from './ideTree'

const s = (over: Partial<IdeSession>): IdeSession => ({
  id: over.id ?? Math.random().toString(36),
  title: 't',
  status: 'active',
  last_activity_at: '2026-10-16T12:00:00Z',
  ...over,
})

// "Running" is checked against last activity (sessionDisplay.runningState), so the
// clock sits at the fixtures' day.
beforeAll(() => {
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(new Date('2026-10-16T09:10:00Z'))
})
afterAll(() => {
  vi.useRealTimers()
})

// Every session, whoever's: the filters with "mine and handed to me" off.
const ALL: IdeFilters = { ...DEFAULT_FILTERS, mineOnly: false, states: { ...DEFAULT_FILTERS.states, done: true } }
const with_ = (over: Partial<IdeFilters>): IdeFilters => ({ ...ALL, ...over })

describe('sessionBelow', () => {
  const rows = [s({ id: 'a' }), s({ id: 'b' }), s({ id: 'c' })]

  it('is the next row down', () => {
    expect(sessionBelow(rows, 'a')?.id).toBe('b')
  })

  it('skips a row already being deleted', () => {
    expect(sessionBelow(rows, 'a', { b: 1 })?.id).toBe('c')
  })

  it('is nothing at the bottom, or for a row the tree does not show', () => {
    expect(sessionBelow(rows, 'c')).toBeNull()
    expect(sessionBelow(rows, 'b', { c: 1 })).toBeNull()
    expect(sessionBelow(rows, 'gone')).toBeNull()
  })
})

describe('sessionState', () => {
  it("is the server's verdict when the row carries one", () => {
    expect(sessionState(s({ attention: { move: 'yours', qualifier: 'asks' } }))).toBe('yours')
    expect(sessionState(s({ attention: { move: 'working', delayed: { kind: 'failed', why: 'last turn failed', handled_by: 'Ada' } } }))).toBe('working')
    expect(sessionState(s({ attention: { move: 'working' }, waiting_on_you: true }))).toBe('working')
    expect(sessionState(s({ attention: { move: 'done' }, running: true }))).toBe('done')
  })

  it('maps the reported tone when the row carries no verdict', () => {
    expect(sessionState(s({ waiting_on_you: true, running: true }))).toBe('yours')
    expect(sessionState(s({ running: true }))).toBe('working')
    // Never done (hidden by default) for want of a verdict.
    expect(sessionState(s({}))).toBe('yours')
    expect(sessionState(s({ running: true, runner_online: false, runner_status: 'paused' }))).toBe('working')
  })
})

describe('matches — states', () => {
  // A fault the fleet owns is `working`, with a marker: never a state of its own.
  const delayed = s({
    attention: { move: 'working', delayed: { kind: 'failed', why: 'last turn failed', handled_by: 'Ada' } },
  })
  const done = s({ attention: { move: 'done', why: 'closed' } })

  it('hides a state only when it is switched off', () => {
    expect(matches(delayed, ALL)).toBe(true)
    expect(matches(delayed, with_({ states: { ...ALL.states, working: false } }))).toBe(false)
    expect(matches(delayed, with_({ states: { ...ALL.states, yours: false } }))).toBe(true)
  })

  it('hides done sessions by default', () => {
    expect(DEFAULT_FILTERS.states.done).toBe(false)
    expect(matches(done, { ...DEFAULT_FILTERS })).toBe(false)
    expect(matches(delayed, { ...DEFAULT_FILTERS })).toBe(true)
  })

  it('shows only unseen sessions when asked', () => {
    const fresh = s({ attention: { move: 'yours', unseen: true } })
    const seen = s({ attention: { move: 'yours', unseen: false } })
    expect(matches(fresh, with_({ unseenOnly: true }))).toBe(true)
    expect(matches(seen, with_({ unseenOnly: true }))).toBe(false)
    expect(matches(seen, ALL)).toBe(true)
  })

  it('keeps an answered team email in the tree though Done is hidden, until it is closed', () => {
    const answered = s({ turn_mode: 'auto', attention: { move: 'done', why: ANSWERED_BY_EMAIL } })
    expect(matches(answered, DEFAULT_FILTERS)).toBe(true)
    expect(matches({ ...answered, status: 'archived' }, DEFAULT_FILTERS)).toBe(false)
    expect(matches(s({ turn_mode: 'auto', attention: { move: 'done', why: 'reported back' } }), DEFAULT_FILTERS)).toBe(false)
  })

  it('keeps a session you just started, nothing said yet, under its agent whatever the filters', () => {
    const fresh = s({ started_by_you: true, agent_slug: 'hal', attention: { move: 'done', why: NOTHING_SAID } })
    expect(isNewSession(fresh)).toBe(true)
    expect(matches(fresh, { ...DEFAULT_FILTERS })).toBe(true)
    expect(matches(fresh, with_({ unseenOnly: true, modes: { manual: false, auto: false, none: false } }))).toBe(true)
    expect(buildTree([fresh], { ...DEFAULT_FILTERS })[0].key).toBe('hal')
    // The filters you chose by name still apply to it.
    expect(matches(fresh, with_({ hiddenSources: ['agent:hal'] }))).toBe(false)
    expect(matches(fresh, with_({ query: 'zzz' }))).toBe(false)
    // Somebody else's empty session, or one archived, is not yours to come back to.
    expect(matches({ ...fresh, started_by_you: false }, { ...DEFAULT_FILTERS })).toBe(false)
    expect(isNewSession({ ...fresh, status: 'archived' })).toBe(false)
  })

  it('counts each state in its folder', () => {
    const tree = buildTree([{ ...delayed, emdash_project: 'p' }, { ...done, emdash_project: 'p' }], ALL)
    expect(tree[0].counts.working).toBe(1)
    expect(tree[0].counts.done).toBe(1)
    expect(tree[0].counts.yours).toBe(0)
  })
})

describe('buildTree — your move first', () => {
  const at = (iso: string, move: string, id: string) =>
    s({ id, emdash_project: 'p', last_activity_at: iso, attention: { move } })
  const rows = [
    at('2026-10-16T09:00:00Z', 'working', 'busy'),
    at('2026-10-16T08:00:00Z', 'yours', 'recent'),
    at('2026-10-15T08:00:00Z', 'yours', 'oldest'),
    at('2026-10-16T08:30:00Z', 'done', 'closed'),
  ]

  it('puts your move first, the longest-waiting on top; the rest newest first', () => {
    const tree = buildTree(rows, with_({ sort: 'yours-first' }))
    expect(tree[0].sessions.map((r) => r.id)).toEqual(['oldest', 'recent', 'busy', 'closed'])
  })

  it('keeps plain newest-first by default', () => {
    expect(buildTree(rows, ALL)[0].sessions.map((r) => r.id)).toEqual(['busy', 'closed', 'recent', 'oldest'])
  })
})

describe('sessionMode', () => {
  it('is none until a turn has been claimed', () => {
    expect(sessionMode(s({ turn_mode: '' }))).toBe('none')
    expect(sessionMode(s({ turn_mode: 'manual' }))).toBe('manual')
  })
})

describe('folderKey', () => {
  it('prefers the emdash project, then project, then the agent', () => {
    expect(folderKey(s({ emdash_project: 'canopy-web', agent_slug: 'hal' }))).toBe('canopy-web')
    expect(folderKey(s({ project: 'ace-web' }))).toBe('ace-web')
    expect(folderKey(s({ agent_slug: 'eva' }))).toBe('eva')
  })
})

describe('matches', () => {
  it('hides a switched-off runner, and files unbound sessions under NO_RUNNER', () => {
    expect(matches(s({ runner_id: 'r1' }), with_({ hiddenRunners: ['r1'] }))).toBe(false)
    expect(matches(s({ runner_id: 'r2' }), with_({ hiddenRunners: ['r1'] }))).toBe(true)
    expect(matches(s({ runner_id: null }), with_({ hiddenRunners: [NO_RUNNER] }))).toBe(false)
  })

  it('filters by state and mode independently', () => {
    const states = { working: true, yours: false, done: true }
    expect(matches(s({ waiting_on_you: true }), with_({ states }))).toBe(false)
    const modes = { manual: true, auto: false, none: true }
    expect(matches(s({ turn_mode: 'auto' }), with_({ modes }))).toBe(false)
    expect(matches(s({ turn_mode: 'manual' }), with_({ modes }))).toBe(true)
  })

  it('shows only your own sessions when asked', () => {
    expect(matches(s({ started_by_you: false }), ALL)).toBe(true)
    expect(matches(s({ started_by_you: false }), with_({ mineOnly: true }))).toBe(false)
    expect(matches(s({ started_by_you: true }), with_({ mineOnly: true }))).toBe(true)
  })

  it('hides archived sessions unless asked for', () => {
    expect(matches(s({ status: 'archived' }), ALL)).toBe(false)
    expect(matches(s({ status: 'archived' }), with_({ archived: true }))).toBe(true)
  })

  it('searches title, folder and runner', () => {
    const row = s({ title: 'fix glob', emdash_project: 'canopy-web', runner_name: 'jj-air' })
    expect(matches(row, with_({ query: 'GLOB' }))).toBe(true)
    expect(matches(row, with_({ query: 'canopy' }))).toBe(true)
    expect(matches(row, with_({ query: 'jj-air' }))).toBe(true)
    expect(matches(row, with_({ query: 'nope' }))).toBe(false)
  })
})

describe('buildTree', () => {
  it('folds into A→Z folders, unfiled last, newest activity first, with counts', () => {
    const rows = [
      s({ id: 'a', emdash_project: 'zeta', last_activity_at: '2026-10-16T10:00:00Z' }),
      s({ id: 'b', emdash_project: 'alpha', running: true, last_activity_at: '2026-10-16T09:00:00Z' }),
      s({ id: 'c', emdash_project: 'alpha', waiting_on_you: true, last_activity_at: '2026-10-16T11:00:00Z' }),
      s({ id: 'd', last_activity_at: '2026-10-16T12:00:00Z' }),
    ]
    const tree = buildTree(rows, ALL)
    expect(tree.map((f) => f.key)).toEqual(['alpha', 'zeta', ''])
    expect(tree[0].sessions.map((r) => r.id)).toEqual(['c', 'b'])
    expect(tree[0].counts).toEqual({ working: 1, yours: 1, done: 0 })
  })

  it('marks agent folders', () => {
    const tree = buildTree([s({ agent_slug: 'hal', emdash_project: 'hal' }), s({ emdash_project: 'repo' })], ALL)
    expect(tree.find((f) => f.key === 'hal')?.isAgent).toBe(true)
    expect(tree.find((f) => f.key === 'repo')?.isAgent).toBe(false)
  })

  it('keeps a fork in its own place, sorted by its own activity', () => {
    const rows = [
      s({ id: 'src', emdash_project: 'repo', last_activity_at: '2026-10-16T08:00:00Z' }),
      s({ id: 'other', emdash_project: 'repo', last_activity_at: '2026-10-16T10:00:00Z' }),
      s({ id: 'fork', emdash_project: 'repo', parent_session_id: 'src', last_activity_at: '2026-10-16T11:00:00Z' }),
    ]
    const [folder, ...rest] = buildTree(rows, ALL)
    expect(rest).toEqual([])
    expect(folder.sessions.map((r) => r.id)).toEqual(['fork', 'other', 'src'])
  })

  it('drops folders whose every session is filtered out', () => {
    const tree = buildTree([s({ emdash_project: 'x', runner_id: 'r1' })], with_({ hiddenRunners: ['r1'] }))
    expect(tree).toEqual([])
  })
})

describe('childLinks', () => {
  const rows = [
    s({ id: 'src', emdash_project: 'repo' }),
    s({ id: 'fork', emdash_project: 'repo', parent_session_id: 'src', provenance: { forked_from: 'src' }, last_activity_at: '2026-10-16T11:00:00Z' }),
    s({ id: 'job', emdash_project: 'elsewhere', runner_id: 'r1', parent_session_id: 'src', last_activity_at: '2026-10-16T12:00:00Z' }),
    s({ id: 'old', parent_session_id: 'src', status: 'archived' }),
    s({ id: 'self', parent_session_id: 'self' }),
  ]

  it('links every session started from a parent under it, newest first, wherever it lives', () => {
    expect(childLinks(rows, ALL).get('src')?.map((r) => r.id)).toEqual(['job', 'fork'])
    expect(childLinks(rows, ALL).has('self')).toBe(false)
  })

  it('still links a child whose own row the filters hide, and an archived one only when archived is shown', () => {
    expect(childLinks(rows, with_({ hiddenRunners: ['r1'] })).get('src')?.map((r) => r.id)).toContain('job')
    expect(childLinks(rows, with_({ archived: true })).get('src')?.map((r) => r.id)).toContain('old')
  })

  it('says a fork is a fork', () => {
    expect(linkKind(rows[1])).toBe('fork')
    expect(linkKind(rows[2])).toBe('started')
  })
})

describe('shortAge', () => {
  const now = new Date('2026-10-16T12:00:00Z')
  it('is compact', () => {
    expect(shortAge('2026-10-16T11:59:30Z', now)).toBe('now')
    expect(shortAge('2026-10-16T11:48:00Z', now)).toBe('12m')
    expect(shortAge('2026-10-16T09:00:00Z', now)).toBe('3h')
    expect(shortAge('2026-10-14T12:00:00Z', now)).toBe('2d')
  })
})

describe('deleteConsequence', () => {
  it('names an emdash task only when a runner reports one', () => {
    expect(deleteConsequence(s({ runner_name: 'acedimagi-mbp-cdp', runner_reported: true }))).toBe(
      'Deletes its emdash task on acedimagi-mbp-cdp.',
    )
    expect(deleteConsequence(s({ runner_name: 'cloud-ec2-2', runner_reported: false }))).toBe(
      'Cancels its turns on cloud-ec2-2 and archives it.',
    )
    expect(deleteConsequence(s({}))).toBe('Archives it (it has nothing on a runner).')
  })
})

describe('sessionReference', () => {
  it('links the session page under its workspace, titled for the people reading', () => {
    expect(sessionReference({ id: 'abc', workspace: 'dimagi' }, 'Fix the runner', 'https://canopy.test')).toBe(
      '[Fix the runner](https://canopy.test/w/dimagi/sessions/abc)',
    )
  })

  it('escapes brackets so a title cannot break the link', () => {
    expect(sessionReference({ id: 'abc', workspace: 'dimagi' }, '[wip] a]b', 'https://canopy.test')).toBe(
      '[\\[wip\\] a\\]b](https://canopy.test/w/dimagi/sessions/abc)',
    )
  })
})
