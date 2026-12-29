// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { readStoredDraft, SendBox, writeStoredDraft } from 'canopy-ui/chat'
import { renderWithRouter } from '@/testing/render'
import type { ChatSession } from '@/api/chat'
import { CLOSE_POLL_MS } from '@/components/chat/closeAction'
import { passTime } from '@/testing/timers'
import { openMenu } from '@/testing/interact'
import { makeAgent, makeSession } from '@/testing/factories'

const listSessions = vi.fn<typeof ChatApi.listSessions>()
const sendMessage = vi.fn<typeof ChatApi.sendMessage>()
const closeSession = vi.fn<typeof ChatApi.closeSession>()
vi.mock(import('@/api/chat'), () => ({
  listSessions: (...a) => listSessions(...a),
  sendMessage: (...a) => sendMessage(...a),
  closeSession: (...a) => closeSession(...a),
}))

// The New chat menu loads the fleet's runners (their repos) on mount; nothing
// here exercises it.
vi.mock(import('@/api/harness'), async (importOriginal) => ({
  ...(await importOriginal()),
  listRunners: () => Promise.resolve([]),
}))

import { SessionFeed } from './SessionFeed'
import type * as ChatApi from '@/api/chat'
import { partial } from '@/testing/partial'

const s = (id: string, fields: Partial<ChatSession> = {}): ChatSession =>
  makeSession({
    id,
    title: `title ${id}`,
    agent_spoke_last: true,
    last_reply: `**Reply** from ${id}`,
    last_activity_at: '2026-10-03T10:00:00Z',
    runner_online: true,
    runner_status: 'online',
    runner_name: 'jj-mbp',
    feed_status: 'waiting',
    ...fields,
  })

const renderFeed = () =>
  renderWithRouter(<SessionFeed agents={[makeAgent()]} />)

// jsdom here exposes a `localStorage` whose methods are missing (see
// NoteComposer.test.tsx), so a plain map stands in, fresh for every test.
let store: Map<string, string>

beforeEach(() => {
  vi.stubGlobal('crypto', { randomUUID: () => 'client-1' })
  store = new Map()
  vi.stubGlobal('localStorage', {
    getItem: (k: string) => store.get(k) ?? null,
    setItem: (k: string, v: string) => void store.set(k, v),
    removeItem: (k: string) => void store.delete(k),
  })
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  vi.useRealTimers()
})

describe('SessionFeed', () => {
  it("says why a close failed, in the runner's words, and Retry closes again", async () => {
    listSessions.mockResolvedValue([s('a', { close_error: 'emdash unreachable over CDP' })])
    closeSession.mockResolvedValue({ ok: true, closing: true, reason: '' })
    renderFeed()
    const note = await screen.findByTestId('feed-close-failed-a')
    expect(note.textContent).toContain('Close failed:')
    expect(note.textContent).toContain('emdash unreachable over CDP')
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await waitFor(() => expect(closeSession).toHaveBeenCalledWith('a'))
  })

  it('offers Open in Slack on the card of a session in a Slack thread, and on no other', async () => {
    const slack = { channel: 'C1', channel_name: 'support', is_dm: false, thread_ts: '1.2', shared: false,
      url: 'https://app.slack.com/x', app_url: 'slack://channel?team=T1&id=C1' }
    listSessions.mockResolvedValue([s('a', { slack }), s('b')])
    renderFeed()
    const card = await screen.findByTestId('feed-card-a')
    expect(within(card).getByRole('button', { name: 'Open in Slack' })).toBeTruthy()
    expect(within(card).getByTestId('slack-reply-note').textContent).toContain('Slack thread (#support)')
    expect(within(screen.getByTestId('feed-card-b')).queryByRole('button', { name: 'Open in Slack' })).toBeNull()
    expect(within(screen.getByTestId('feed-card-b')).queryByTestId('slack-reply-note')).toBeNull()
  })

  it('tells the agent panel what is on the feed, and hands it those sessions to review', async () => {
    const { currentPageState } = await import('@/widget/pageState')
    const { runPageAction } = await import('@/widget/pageActions')
    listSessions.mockResolvedValue([s('a'), s('b', { feed_status: 'not_yours' })])
    renderFeed()
    await screen.findByText('title a')
    // The page's state is written after the cards are drawn.
    await waitFor(() => expect(currentPageState()).toMatchObject({ backing_tool: 'page_reviewCloseCandidates', visible_ids: ['a'] }))
    const out = await runPageAction('reviewCloseCandidates', {})
    expect(JSON.stringify(out)).toContain('**Reply** from a')
    expect(JSON.stringify(out)).not.toContain('title b')
  })

  it('asks the list for replies, and shows only sessions waiting on you', async () => {
    listSessions.mockResolvedValue([s('done'), s('busy', { running: true, feed_status: '' }), s('answered', { agent_spoke_last: false, feed_status: '' })])
    renderFeed()
    expect(await screen.findByTestId('feed-card-done')).toBeTruthy()
    expect(listSessions).toHaveBeenCalledWith('active', { reply: true })
    expect(screen.queryByTestId('feed-card-busy')).toBeNull()
    expect(screen.queryByTestId('feed-card-answered')).toBeNull()
    // The reply is rendered as markdown, not shown raw.
    expect(screen.getByText('Reply').tagName).toBe('STRONG')
    // The agent leads the card, ahead of the title, with the runner beside it.
    expect(screen.getByTestId('feed-source-done').textContent).toBe('Hal')
    expect(screen.getByText(/^jj-mbp ·/)).toBeTruthy()
  })

  it("shows a managed child under its parent's card, not as a card, and links to it", async () => {
    listSessions.mockResolvedValue([
      s('ada', { feed_status: '', agent_spoke_last: false, running: true }),
      s('hal', { ownership: 'managed', owner_agent_slug: 'ada', parent_session_id: 'ada' }),
    ])
    renderFeed()
    expect(await screen.findByTestId('feed-card-ada')).toBeTruthy()
    expect(screen.queryByTestId('feed-card-hal')).toBeNull()
    const link = screen.getByTestId('feed-link-ada-hal')
    expect(link.getAttribute('href')).toContain('/sessions/hal')
    // The child is the one waiting, and the link says so.
    expect(link.textContent).toContain('turn done')
  })

  it('sends the next prompt in place and drops the card', async () => {
    listSessions.mockResolvedValue([s('a')])
    sendMessage.mockResolvedValue(partial({ turn_id: 't1' }))
    renderFeed()
    const box = await screen.findByLabelText('Reply to title a')
    fireEvent.change(box, { target: { value: 'ship it' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await waitFor(() => expect(screen.queryByTestId('feed-card-a')).toBeNull())
    expect(sendMessage).toHaveBeenCalledWith('a', 'ship it', 'client-1', undefined, false)
  })

  // The chat's composer restores from this store on mount, so what is typed on
  // the card is there when the session opens, by any of the card's links.
  it("shares its unsent text with the session's own chat box, both ways", async () => {
    listSessions.mockResolvedValue([s('a'), s('b')])
    writeStoredDraft(localStorage, 'b', 'started in the chat')
    renderFeed()
    const box = await screen.findByLabelText('Reply to title a')
    expect((screen.getByLabelText('Reply to title b') as HTMLTextAreaElement).value).toBe('started in the chat')
    fireEvent.change(box, { target: { value: 'half a thought' } })
    cleanup()
    render(
      <SendBox
        draft={null} connected isStreaming={false} streamingMessageId={null} persistKey="a"
        onUpdate={() => undefined} onSend={() => undefined} onStop={() => undefined}
      />,
    )
    expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).toBe('half a thought')
  })

  it('leaves nothing behind in the chat box once the text is sent', async () => {
    listSessions.mockResolvedValue([s('a')])
    sendMessage.mockResolvedValue(partial({ turn_id: 't1' }))
    renderFeed()
    fireEvent.change(await screen.findByLabelText('Reply to title a'), { target: { value: 'ship it' } })
    expect(readStoredDraft(localStorage, 'a')).toBe('ship it')
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await waitFor(() => expect(screen.queryByTestId('feed-card-a')).toBeNull())
    expect(readStoredDraft(localStorage, 'a')).toBeNull()
  })

  // No standing "Clear & send": the card offers to discard leftover prompt text
  // only once a send was blocked by it (`prompt_blocked`).
  it('shows no discard-and-send button on an ordinary card', async () => {
    listSessions.mockResolvedValue([s('a')])
    renderFeed()
    await screen.findByTestId('feed-card-a')
    expect(screen.queryByTestId('feed-clear-send-a')).toBeNull()
    expect(screen.queryByTestId('feed-prompt-blocked-a')).toBeNull()
  })

  // Away from the runner's box, nobody can answer its "session busy" dialog about
  // leftover text in the prompt — so once a send hit it, the card offers to clear it.
  it('after a blocked send, says why and sends with the prompt cleared first', async () => {
    listSessions.mockResolvedValue([s('a', { prompt_blocked: true })])
    sendMessage.mockResolvedValue(partial({ turn_id: 't1' }))
    renderFeed()
    expect((await screen.findByTestId('feed-prompt-blocked-a')).textContent).toContain(
      'jj-mbp has unsent text in this session',
    )
    const box = screen.getByLabelText('Reply to title a')
    fireEvent.change(box, { target: { value: 'ship it' } })
    fireEvent.click(screen.getByTestId('feed-clear-send-a'))
    await waitFor(() => expect(screen.queryByTestId('feed-card-a')).toBeNull())
    expect(sendMessage).toHaveBeenCalledWith('a', 'ship it', 'client-1', undefined, true)
  })

  // Close must END the session, not archive it: an archived runner session is
  // un-archived by the runner's next report while its emdash task is still open,
  // so the card came straight back.
  it('Close closes the session, stays marked until emdash confirms, then leaves', async () => {
    // Still listed after the relay (the runner has not reported yet), then gone —
    // the runner deleted the emdash task.
    listSessions
      .mockResolvedValueOnce([s('a', { status: 'active' })])
      .mockResolvedValueOnce([s('a', { status: 'active' })])
      .mockResolvedValue([])
    closeSession.mockResolvedValue({ ok: true, closing: true, reason: '' })
    vi.useFakeTimers()
    renderFeed()
    await passTime(0)
    fireEvent.click(screen.getByTestId('feed-done-a'))
    await passTime(0)
    expect(closeSession).toHaveBeenCalledWith('a')
    // Not hidden on faith: it stays, marked, until the runner confirms.
    expect(screen.getByTestId('feed-done-a').textContent).toBe('Closing in emdash…')
    // The close poll re-reads until the runner has deleted the task.
    await passTime(CLOSE_POLL_MS)
    await passTime(CLOSE_POLL_MS)
    expect(screen.queryByTestId('feed-card-a')).toBeNull()
    expect(screen.getByTestId('feed-empty')).toBeTruthy()
  })

  it('a refused close keeps the card and says why', async () => {
    listSessions.mockResolvedValue([s('a', { status: 'active' })])
    closeSession.mockResolvedValue({ ok: false, closing: false, reason: 'unavailable' })
    renderFeed()
    fireEvent.click(await screen.findByTestId('feed-done-a'))
    expect(await screen.findByText('Could not close — jj-mbp is online')).toBeTruthy()
    expect(screen.getByTestId('feed-card-a')).toBeTruthy()
  })

  it('a failed send keeps the card and the draft, and says why', async () => {
    listSessions.mockResolvedValue([s('a')])
    sendMessage.mockRejectedValue(new Error('runner offline'))
    renderFeed()
    const box = (await screen.findByLabelText('Reply to title a')) as HTMLTextAreaElement
    fireEvent.change(box, { target: { value: 'ship it' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    expect(await screen.findByText('runner offline')).toBeTruthy()
    expect(screen.getByTestId('feed-card-a')).toBeTruthy()
    expect(box.value).toBe('ship it')
  })

  it('flags a session blocked on a dialog and points at the chat to answer it', async () => {
    listSessions.mockResolvedValue([s('q', { waiting_on_you: true, running: true })])
    renderFeed()
    expect(await screen.findByText('needs an answer')).toBeTruthy()
    expect(screen.getByRole('link', { name: /Answer it in the chat/ }).getAttribute('href')).toBe('/w/dimagi/sessions/q')
  })

  it('a single-workspace feed names no workspace, and lists agents in the filter only when there are several', async () => {
    listSessions.mockResolvedValue([s('a'), s('b')])
    renderFeed()
    await screen.findByTestId('feed-card-a')
    expect(screen.queryByText(/· dimagi/)).toBeNull()
    await openMenu(screen.getByTestId('feed-filters'))
    expect(screen.queryByText('Agents & repos')).toBeNull()
  })

  it('filters by agent with the same menu as /ide, and names each workspace when the feed spans several', async () => {
    listSessions.mockResolvedValue([
      s('h1'), s('h2'),
      s('a1', { agent_slug: 'ace', workspace: 'connect' }),
      s('p1', { agent_slug: null, project: 'canopy-web' }),
    ])
    renderFeed()
    await screen.findByTestId('feed-card-a1')
    expect(screen.getAllByText(/^connect(?: ·|$)/).length).toBe(1)
    await openMenu(screen.getByTestId('feed-filters'))
    expect(screen.getByTestId('feed-source-agent:hal').textContent).toContain('Hal')
    // "only" is the touch twin of Alt-click: one tap shows just that agent.
    fireEvent.click(screen.getByTestId('feed-source-agent:hal-only'))
    await waitFor(() => expect(screen.queryByTestId('feed-card-a1')).toBeNull())
    expect(screen.queryByTestId('feed-card-p1')).toBeNull()
    expect(screen.getByTestId('feed-card-h1')).toBeTruthy()
    expect(screen.getByTestId('feed-filters').getAttribute('aria-label')).toBe('Filters, 2 off')
    // Remembered for this viewer, apart from /ide's filters.
    expect(JSON.parse(store.get('canopy.supervisor.feed.filters.v1') ?? '{}').hiddenSources).toEqual(
      ['agent:ace', 'project:canopy-web'])
  })

  it('narrows by the search box', async () => {
    listSessions.mockResolvedValue([s('a', { title: 'deploy fix' }), s('b', { title: 'weekly review' })])
    renderFeed()
    await screen.findByTestId('feed-card-a')
    fireEvent.change(screen.getByTestId('feed-search'), { target: { value: 'weekly' } })
    expect(screen.queryByTestId('feed-card-a')).toBeNull()
    expect(screen.getByTestId('feed-card-b')).toBeTruthy()
  })

  it('folded away, the filters still apply and a line says so', async () => {
    store.set('canopy.supervisor.feed.filters.v1', JSON.stringify({ hiddenSources: ['agent:ace'] }))
    listSessions.mockResolvedValue([s('h1'), s('a1', { agent_slug: 'ace' })])
    renderWithRouter(<SessionFeed agents={[makeAgent()]} toolbar={false} />)
    await screen.findByTestId('feed-card-h1')
    expect(screen.queryByTestId('feed-card-a1')).toBeNull()
    expect(screen.queryByTestId('feed-filter-bar')).toBeNull()
    expect(screen.getByTestId('feed-filtered-note').textContent).toBe('1 session hidden by your filters.')
  })

  it('names the runner holding sessions back, why, and links to it', async () => {
    listSessions.mockResolvedValue([
      s('a'),
      s('d1', { runner_online: false, runner_status: 'degraded', runner_name: 'haldimagi-mbp-cdp', feed_status: 'parked' }),
      s('d2', { runner_online: false, runner_status: 'degraded', runner_name: 'haldimagi-mbp-cdp', feed_status: 'parked', waiting_on_you: true }),
    ])
    renderWithRouter(
      <SessionFeed
        agents={[{ slug: 'hal', name: 'Hal' } as never]}
        runners={[{ id: 'r-1', name: 'haldimagi-mbp-cdp', workspace: 'dimagi', status_note: '', ready_note: 'emdash CDP unreachable on :9224 — not claiming', paused_note: '' }]}
      />,
    )
    const line = await screen.findByTestId('feed-parked-haldimagi-mbp-cdp')
    // Says WHAT is held up — a dialog, a queued turn — never a bare "waiting".
    expect(line.textContent).toContain('haldimagi-mbp-cdp is offline — 2 sessions wait on it')
    expect(line.textContent).not.toContain('waiting')
    expect(line.textContent).toContain('emdash CDP unreachable on :9224')
    expect(line.querySelector('a')?.getAttribute('href')).toBe('/w/dimagi/runners/r-1')
    // Still held back from the cards themselves: a reply would only queue.
    expect(screen.queryByTestId('feed-card-d1')).toBeNull()
  })

  it('tells a person a cloud fleet machine is canopy\'s to bring back, and a laptop is theirs to wake', async () => {
    listSessions.mockResolvedValue([
      s('f1', { runner_online: false, runner_status: 'stale', runner_name: 'dimagi-fleet-1-0c9d', feed_status: 'parked' }),
      s('l1', { runner_online: false, runner_status: 'stale', runner_name: 'jj-mbp-cdp', feed_status: 'parked' }),
    ])
    renderWithRouter(
      <SessionFeed
        agents={[{ slug: 'hal', name: 'Hal' } as never]}
        runners={[
          { id: 'r-f', name: 'dimagi-fleet-1-0c9d', workspace: 'dimagi', kind: 'cloud', fleet_name: 'dimagi-fleet-1' },
          { id: 'r-l', name: 'jj-mbp-cdp', workspace: 'dimagi', kind: 'emdash' },
        ]}
      />,
    )
    const fleet = await screen.findByTestId('feed-parked-dimagi-fleet-1-0c9d')
    expect(fleet.textContent).toContain('cloud machine of dimagi-fleet-1')
    expect(fleet.textContent).toContain('Nothing for you to do')
    expect(fleet.textContent).toContain('See the machine')
    const laptop = screen.getByTestId('feed-parked-jj-mbp-cdp')
    expect(laptop.textContent).toContain('wake it, or start its runner')
    expect(laptop.textContent).toContain('Open the runner')
  })

  it('says a pause that lifts by itself needs nothing from you, and never offers Resume', async () => {
    listSessions.mockResolvedValue([
      s('c1', { runner_online: false, runner_status: 'paused', runner_name: 'jj-mbp-cdp', feed_status: 'parked', waiting_on_you: true }),
    ])
    renderWithRouter(
      <SessionFeed
        agents={[{ slug: 'hal', name: 'Hal' } as never]}
        runners={[{ id: 'r-l', name: 'jj-mbp-cdp', workspace: 'dimagi', kind: 'emdash',
          paused_note: 'Claude usage cap', unpause_at: '2026-12-21T23:00:00Z' }]}
      />,
    )
    const line = await screen.findByTestId('feed-parked-jj-mbp-cdp')
    expect(line.textContent).toContain('Claude usage cap')
    expect(line.textContent).toContain('resumes by itself')
    expect(line.textContent).toContain('Nothing for you to do')
    expect(line.textContent).not.toContain('Resume it')
  })

  it('for a laptop at its usage cap, names only what could not move, and why', async () => {
    // What the pause held up moved (apps/canopy_sessions/cap_pause.py): what is left
    // parked here stayed, with the server's reason, or is moving right now.
    listSessions.mockResolvedValue([
      s('k1', { runner_online: false, runner_status: 'paused', runner_name: 'jj-mbp-cdp', feed_status: 'parked',
        held_why: 'a sensitive conversation is never moved off its machine for a usage cap' }),
      s('k2', { runner_online: false, runner_status: 'paused', runner_name: 'jj-mbp-cdp', feed_status: 'parked' }),
    ])
    renderWithRouter(
      <SessionFeed
        agents={[{ slug: 'hal', name: 'Hal' } as never]}
        runners={[{ id: 'r-l', name: 'jj-mbp-cdp', workspace: 'dimagi', kind: 'emdash',
          paused_note: 'Claude usage cap — resumes 2026-12-21T23:00Z', unpause_at: '2026-12-21T23:00:00Z' }]}
      />,
    )
    const line = await screen.findByTestId('feed-parked-jj-mbp-cdp')
    expect(line.textContent).toContain('jj-mbp-cdp hit its Claude usage cap')
    expect(line.textContent).toContain('1 session could not move off it: a sensitive conversation is never moved')
    expect(line.textContent).toContain('1 session is moving to another runner now')
    expect(line.textContent).not.toContain('wait on it')
    expect(line.textContent).not.toContain('Resume it')
  })

  it('says a paused runner is paused, and still names an unknown one', async () => {
    listSessions.mockResolvedValue([
      s('p', { runner_online: false, runner_status: 'paused', runner_name: 'jj-mbp-cdp', feed_status: 'parked', waiting_on_you: true }),
      s('q', { runner_online: false, runner_status: 'paused', runner_name: 'jj-mbp-cdp', feed_status: 'parked', waiting_on_you: true }),
    ])
    renderFeed()
    const line = await screen.findByTestId('feed-parked-jj-mbp-cdp')
    expect(line.textContent).toContain('jj-mbp-cdp is paused — 2 sessions wait on it')
    expect(line.textContent).toContain('Resume it from the runner')
  })

  it('shows no banner for idle sessions on a paused runner', async () => {
    // The server does not park them (no dialog, nothing queued): feed_status is ''.
    // They must not read "4 sessions are waiting on …, which is paused"
    // about a box its owner paused on purpose.
    listSessions.mockResolvedValue([
      s('i1', { runner_online: false, runner_status: 'paused', runner_name: 'jj-mbp-cdp', feed_status: '' }),
      s('i2', { runner_online: false, runner_status: 'paused', runner_name: 'jj-mbp-cdp', feed_status: '' }),
    ])
    renderFeed()
    expect(await screen.findByTestId('feed-empty')).toBeTruthy()
    expect(screen.queryByTestId('feed-parked')).toBeNull()
  })

  it('offers New session right on the feed', async () => {
    listSessions.mockResolvedValue([])
    renderFeed()
    expect(await screen.findByTestId('feed-empty')).toBeTruthy()
    expect(screen.getByTestId('new-chat').textContent).toContain('New session')
  })

  it('shows what is your move however it started: auto is a chip, not a hold', async () => {
    listSessions.mockResolvedValue([
      s('chat', { turn_mode: 'auto', turn_origin: 'canopy_web_chat' }),
      s('cron', { turn_mode: 'auto', turn_origin: 'canopy_scheduler',
                  attention: { move: 'yours', why: '', qualifier: 'asks', blocking: false, running: false, unseen: true } }),
      s('settled', { turn_mode: 'auto', feed_status: '',
                     attention: { move: 'done', why: 'settled', qualifier: '', blocking: false, running: false, unseen: false } }),
    ])
    renderFeed()
    expect(await screen.findByTestId('feed-card-chat')).toBeTruthy()
    expect(screen.getByTestId('feed-card-cron')).toBeTruthy()
    expect(screen.queryByTestId('feed-card-settled')).toBeNull()
    expect(screen.queryByTestId('feed-show-auto')).toBeNull()
  })
})

describe('SessionFeed names a session the way /ide does', () => {
  it('reads a generated name as words, and an empty one as "Untitled session"', async () => {
    listSessions.mockResolvedValue([
      s('g', { title: 'c-alarm-labs-canopy-web-target-ade7' }),
      s('u', { title: '' }),
    ])
    renderFeed()
    const card = await screen.findByTestId('feed-card-g')
    expect(card.textContent).toContain('Alarm labs canopy web target')
    expect(card.textContent).not.toContain('c-alarm')
    expect(screen.getByTestId('feed-card-u').textContent).toContain('Untitled session')
  })
})

describe('a team email', () => {
  const bundle = { key: 'k1', address: 'virtual-board@dimagi.ai', team: 'Virtual board' }

  it('has no card once answered, and an agent of it that needs you has its own', async () => {
    listSessions.mockResolvedValue([
      s('ben', { bundle, agent_slug: 'ben', title: 'Fwd: Q3', feed_status: '',
        attention: { move: 'done', why: 'answered by email' } as ChatSession['attention'] }),
      s('eric', { bundle, agent_slug: 'eric', title: 'Fwd: Q3', waiting_on_you: true }),
    ])
    renderFeed()
    expect(await screen.findByTestId('feed-card-eric')).toBeTruthy()
    expect(screen.queryByTestId('feed-card-ben')).toBeNull()
    expect(screen.queryByTestId('feed-bundle:k1')).toBeNull()
  })
})
