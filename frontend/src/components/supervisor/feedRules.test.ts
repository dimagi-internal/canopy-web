import { describe, expect, it } from 'vitest'
import type { ChatSession } from '@/api/chat'
import { makeSession } from '@/testing/factories'
import { feedCards, feedSessions, parkedByRunner } from './feedRules'

const s = (id: string, fields: Partial<ChatSession> = {}): ChatSession =>
  makeSession({
    id,
    title: id,
    feed_status: 'waiting',
    last_activity_at: '2026-10-03T10:00:00Z',
    ...fields,
  })

// WHICH sessions are on the feed is the server's call (apps/canopy_sessions/feed.py,
// pinned in tests/test_supervisor_feed.py); this only sorts and counts its verdict.
describe('feedSessions', () => {
  it('lists the waiting ones newest first', () => {
    const { feed } = feedSessions([
      s('old', { last_activity_at: '2026-10-01T00:00:00Z' }),
      s('new', { last_activity_at: '2026-10-03T00:00:00Z' }),
      s('dialog', { last_activity_at: '2026-10-04T00:00:00Z' }),
      s('busy', { feed_status: '' }),
    ])
    expect(feed.map((x) => x.id)).toEqual(['dialog', 'new', 'old'])
  })

  it('holds back parked sessions and counts them', () => {
    const { feed, parked } = feedSessions([s('live'), s('dead', { feed_status: 'parked' })])
    expect(feed.map((x) => x.id)).toEqual(['live'])
    expect(parked).toBe(1)
  })

  it("drops someone else's runner sessions without counting them", () => {
    const { feed, parked } = feedSessions([s('mine'), s('sarvesh', { feed_status: 'not_yours' })])
    expect(feed.map((x) => x.id)).toEqual(['mine'])
    expect(parked).toBe(0)
  })

  it('shows what the server put on the feed, however the session started', () => {
    const rows = [s('chat'), s('cron', { turn_mode: 'auto' }), s('done', { feed_status: '' })]
    expect(feedSessions(rows).feed.map((x) => x.id).sort()).toEqual(['chat', 'cron'])
  })
})

describe('parkedByRunner', () => {
  const fleet = [
    { id: 'r1', name: 'box', status_note: 'heartbeat lost', ready_note: 'cdp down', paused_note: 'gone fishing' },
    { id: 'r2', name: 'other', status_note: '', ready_note: 'emdash CDP unreachable', paused_note: '' },
  ]
  it('groups parked sessions by runner, busiest first, with the runner\'s own note', () => {
    const groups = parkedByRunner(
      [
        s('live'),
        s('a', { feed_status: 'parked', runner_name: 'other', runner_status: 'degraded' }),
        s('b', { feed_status: 'parked', runner_name: 'box', runner_status: 'stale' }),
        s('c', { feed_status: 'parked', runner_name: 'other', runner_status: 'degraded', waiting_on_you: true }),
      ],
      fleet,
    )
    expect(groups.map((g) => [g.runnerName, g.count, g.waiting, g.queued, g.reason, g.note, g.runner?.id])).toEqual([
      ['other', 2, 1, 1, 'offline', 'emdash CDP unreachable', 'r2'],
      ['box', 1, 0, 1, 'offline', 'heartbeat lost', 'r1'],
    ])
  })

  it('ignores idle sessions on a paused runner — the server does not park them', () => {
    const groups = parkedByRunner(
      [
        s('i1', { feed_status: '', runner_name: 'box', runner_status: 'paused' }),
        s('i2', { feed_status: '', runner_name: 'box', runner_status: 'paused' }),
      ],
      fleet,
    )
    expect(groups).toEqual([])
  })

  it('collects why sessions stayed on a laptop at its usage cap, and only there', () => {
    const capped = [{ id: 'r3', name: 'lap', kind: 'emdash', paused_note: 'Claude usage cap — resumes soon',
      unpause_at: '2026-12-21T23:00:00Z' }]
    const rows = [
      s('a', { feed_status: 'parked', runner_name: 'lap', runner_status: 'paused', held_why: 'pinned' }),
      s('b', { feed_status: 'parked', runner_name: 'lap', runner_status: 'paused', held_why: 'pinned' }),
      s('c', { feed_status: 'parked', runner_name: 'lap', runner_status: 'paused', waiting_on_you: true }),
      s('d', { feed_status: 'parked', runner_name: 'lap', runner_status: 'paused' }),
    ]
    expect(parkedByRunner(rows, capped)[0].stayed).toEqual([
      { why: 'pinned', count: 2 },
      { why: 'it is waiting for an answer in a dialog on lap', count: 1 },
    ])
    // A person's pause (no unpause_at) and a cloud box at its cap collect nothing.
    expect(parkedByRunner(rows, [{ ...capped[0], unpause_at: null }])[0].stayed).toEqual([])
    expect(parkedByRunner(rows, [{ ...capped[0], kind: 'cloud' }])[0].stayed).toEqual([])
  })

  it('reads the pause note for a paused runner, and survives a runner the fleet does not list', () => {
    const groups = parkedByRunner(
      [
        s('a', { feed_status: 'parked', runner_name: 'box', runner_status: 'paused' }),
        s('b', { feed_status: 'parked', runner_name: 'retired-box', runner_status: 'stale' }),
      ],
      fleet,
    )
    expect(groups.find((g) => g.runnerName === 'box')).toMatchObject({ reason: 'paused', note: 'gone fishing' })
    expect(groups.find((g) => g.runnerName === 'retired-box')).toMatchObject({ runner: null, note: '' })
  })
})

// One card per conversation: /ide's managed-child rule (`collapsedWhere`), on the feed.
describe('feedCards', () => {
  const all = (...xs: ChatSession[]) => xs
  const everyone = () => true

  it("folds a waiting managed child into its parent's card, even when the parent is not waiting", () => {
    const parent = s('ada', { feed_status: '', last_activity_at: '2026-10-01T00:00:00Z' })
    const kid = s('hal', { ownership: 'managed', parent_session_id: 'ada', last_activity_at: '2026-10-05T00:00:00Z' })
    const other = s('other', { last_activity_at: '2026-10-03T00:00:00Z' })
    const { cards, hosting } = feedCards(all(parent, kid, other), [kid, other], everyone)
    // The host sorts by its child's activity: the child is what just happened.
    expect(cards.map((c) => c.id)).toEqual(['ada', 'other'])
    expect(hosting.get('ada')?.map((c) => c.id)).toEqual(['hal'])
  })

  it('folds a whole chain of managed sessions into the card at its top', () => {
    const top = s('ada', { feed_status: '' })
    const kid = s('hal', { feed_status: '', ownership: 'managed', parent_session_id: 'ada' })
    const grandkid = s('ace', { ownership: 'managed', parent_session_id: 'hal' })
    const { cards, hosting } = feedCards(all(top, kid, grandkid), [grandkid], everyone)
    expect(cards.map((c) => c.id)).toEqual(['ada'])
    expect(hosting.get('ada')?.map((c) => c.id)).toEqual(['ace'])
  })

  it('keeps a handoff child on a card of its own', () => {
    const parent = s('ada', { feed_status: '' })
    const kid = s('hal', { ownership: 'handoff', parent_session_id: 'ada' })
    expect(feedCards(all(parent, kid), [kid], everyone).cards.map((c) => c.id)).toEqual(['hal'])
  })

  it('never loses a waiting managed child: a parent the viewer lacks or filtered out leaves it a card', () => {
    const orphan = s('hal', { ownership: 'managed', parent_session_id: 'gone' })
    expect(feedCards(all(orphan), [orphan], everyone).cards.map((c) => c.id)).toEqual(['hal'])
    const parent = s('ada', { feed_status: '' })
    const kid = s('hal2', { ownership: 'managed', parent_session_id: 'ada' })
    const notAda = (x: ChatSession) => x.id !== 'ada'
    expect(feedCards(all(parent, kid), [kid], notAda).cards.map((c) => c.id)).toEqual(['hal2'])
  })

  it('shows a parent once, whether it waits itself or hosts several children', () => {
    const parent = s('ada')
    const a = s('a', { ownership: 'managed', parent_session_id: 'ada' })
    const b = s('b', { ownership: 'managed', parent_session_id: 'ada' })
    const { cards, hosting } = feedCards(all(parent, a, b), [parent, a, b], everyone)
    expect(cards.map((c) => c.id)).toEqual(['ada'])
    expect(hosting.get('ada')?.map((c) => c.id).sort()).toEqual(['a', 'b'])
  })
})
