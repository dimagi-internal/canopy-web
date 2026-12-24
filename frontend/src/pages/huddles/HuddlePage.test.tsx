// @vitest-environment jsdom
import { cleanup, fireEvent, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type * as HuddlesApi from '@/api/huddles'
import type { Huddle } from '@/api/huddles'
import type * as ThreadsApi from '@/api/threads'
import type { AgentThread } from '@/api/threads'
import { partial, type DeepPartial } from '@/testing/partial'
import { renderWithRouter } from '@/testing/render'
import { threads } from './__fixtures__/agreementThreads'
import finished from './__fixtures__/work-fleet-20261006.json'
import { HuddlePage } from './HuddlePage'

const api = vi.hoisted(() => ({
  getHuddle: vi.fn<typeof HuddlesApi.getHuddle>(),
  getHuddleThreads: vi.fn<typeof ThreadsApi.getHuddleThreads>(),
}))
vi.mock(import('@/api/huddles'), () => ({ getHuddle: api.getHuddle }))
vi.mock(import('@/api/threads'), () => ({ getHuddleThreads: api.getHuddleThreads }))
vi.mock('@/components/activity/TurnTranscript', () => ({ TurnTranscript: () => <div>transcript</div> }))
afterEach(cleanup)

function open(huddle: Huddle, search = '', conversations: AgentThread[] = []) {
  api.getHuddle.mockResolvedValue(huddle)
  api.getHuddleThreads.mockResolvedValue(conversations)
  return renderWithRouter(<HuddlePage />, { at: `/w/connect/huddles/${huddle.id}${search}`, path: '/w/:workspace/huddles/:id' })
}

/** Open a huddle's page and wait for what it decided. */
async function show(...args: Parameters<typeof open>) {
  const view = open(...args)
  await screen.findByText('What was decided')
  return view
}

describe('a running huddle, as a diagram', () => {
  // A fixture huddle: two members × three rounds, one joint proposal per co-sign
  // state (co-signed / amended / declined / still pending), one in-flight cell, one
  // hidden cell and one finished turn whose transcript has aged out.
  const running = partial<Huddle>({
    id: 'work-fleet-20261006', type: 'work', team: 'fleet', leader: 'ada', members: ['eva', 'echo', 'hal'],
    anchor_turn_id: 'a', created_at: new Date().toISOString(), finished: false, summary: '',
    deadline_at: null, outcome_count: 1, rounds_dispatched: 4,
    cells: [
      { member: 'eva', round: 1, attempt: 1, turn_id: 't1', status: 'done', created_at: '', finished_at: '',
        content_hidden: false, prompt: 'report', reply_source: 'closeout', reply_error: '', has_transcript: true,
        block: { huddle: 'work-fleet-20261006', round: 1, member: 'eva', worked_on: ['Shipped the Gates trip roster'],
                 priorities: ['Connect funder pipeline'] } },
      { member: 'echo', round: 1, attempt: 1, turn_id: 't2', status: 'running', created_at: '', finished_at: null,
        content_hidden: false, prompt: 'report', reply_source: 'none', reply_error: '', has_transcript: false, block: null },
      { member: 'hal', round: 1, attempt: 1, turn_id: 't5', status: 'done', created_at: '', finished_at: '',
        content_hidden: true, prompt: '', reply_source: 'none', reply_error: '', has_transcript: false, block: null },
      { member: 'eva', round: 2, attempt: 2, turn_id: 't4', status: 'done', created_at: '', finished_at: '',
        content_hidden: false, prompt: "ada's questions for you:\nIs Q4 realistic?\n\nPropose", reply_source: 'transcript',
        reply_error: '', has_transcript: true,
        block: { huddle: 'work-fleet-20261006', round: 2, member: 'eva', proposals: [
          { title: 'Joint Q4 brief', lead: 'eva', with: ['echo'], priority: 'Connect funder pipeline', effort: 'M',
            confidence: 0.8, why: 'three funders asked', plan: ['draft', 'review'] },
          { title: 'Pipeline sheet', lead: 'eva', with: ['hal'] },
          { title: 'Funder map', lead: 'eva', with: ['echo'] },
          { title: 'Board digest', lead: 'eva', with: ['hal'] },
        ] } },
      { member: 'echo', round: 2, attempt: 1, turn_id: 't6', status: 'done', created_at: '', finished_at: '',
        content_hidden: false, prompt: '', reply_source: 'none', reply_error: 'block names huddle "h0" round 2',
        has_transcript: false, block: null },
      { member: 'echo', round: 3, attempt: 1, turn_id: 't3', status: 'done', created_at: '', finished_at: '',
        content_hidden: false, prompt: '', reply_source: 'closeout', reply_error: '', has_transcript: false,
        block: { huddle: 'work-fleet-20261006', round: 3, member: 'echo',
                 answers: [{ title: 'Joint Q4 brief', lead: 'eva', answer: 'co-sign', note: '' },
                           { title: 'Funder map', lead: 'eva', answer: 'decline', note: 'no capacity' }] } },
      { member: 'hal', round: 3, attempt: 1, turn_id: 't7', status: 'done', created_at: '', finished_at: '',
        content_hidden: false, prompt: '', reply_source: 'closeout', reply_error: '', has_transcript: false,
        block: { huddle: 'work-fleet-20261006', round: 3, member: 'hal',
                 answers: [{ title: 'Pipeline sheet', lead: 'eva', answer: 'amend', note: 'weekly, not daily' }] } },
      { member: 'eva', round: 4, attempt: 1, turn_id: 't8', status: 'done', created_at: '', finished_at: '',
        content_hidden: false, prompt: '', reply_source: 'closeout', reply_error: '', has_transcript: false,
        block: { huddle: 'work-fleet-20261006', round: 4, member: 'eva',
                 resolutions: [{ title: 'Pipeline sheet', lead: 'eva', resolution: 'accept', note: 'weekly works',
                                 proposal: { title: 'Pipeline sheet', lead: 'eva', with: ['hal'], why: 'weekly cadence' } }] } },
    ],
    outputs: [{ agent: 'eva', task_id: 1, ext_id: 'T41', title: 'Joint Q4 brief', status: 'suggested',
                assigned: 'eva', project: 'P3', url: '/w/connect/agents/eva/work' }],
  })

  const row = (c: HTMLElement, key: string) => c.querySelector(`[data-message="${key}"]`) as HTMLElement
  const expand = (c: HTMLElement, key: string) => {
    fireEvent.click(row(c, key).querySelector('button') as HTMLElement)
    return row(c, key).querySelector('[data-detail]') as HTMLElement
  }

  it('leads with the outcome, then the diagram: one plain line per message', async () => {
    const { container } = await show(running, '?view=map')
    expect(screen.getByRole('radio', { name: 'Diagram' }).getAttribute('aria-checked')).toBe('true')
    expect(row(container, 'ask-1').textContent).toContain('Ada · To everyone: What are you working on?')
    expect(row(container, 'reply-eva-1').textContent).toContain('Eva → Ada · Top priority: Connect funder pipeline')
    expect(screen.queryByText('Shipped the Gates trip roster')).toBeNull()
    fireEvent.click(screen.getByRole('radio', { name: 'Story' }))
    expect(container.querySelector('[data-sequence]')).toBeNull()
    expect(container.querySelector('[data-story]')).toBeTruthy()
  })

  it('opens one message in place, and closes it again', async () => {
    const { container } = await show(running, '?view=map')
    expand(container, 'reply-eva-1')
    expect(screen.getByText('Shipped the Gates trip roster')).toBeTruthy()
    expect(container.querySelectorAll('[data-detail]').length).toBe(1)
    fireEvent.click(row(container, 'reply-eva-1').querySelector('button') as HTMLElement)
    expect(screen.queryByText('Shipped the Gates trip roster')).toBeNull()
  })

  it("the leader's ask carries the questions it put to each member", async () => {
    const { container } = await show(running, '?view=map')
    expect(row(container, 'ask-2').textContent).toContain('plus 1 question of her own')
    const d = expand(container, 'ask-2')
    expect(d.textContent).toContain('To Eva')
    expect(d.textContent).toContain('Is Q4 realistic?')
  })

  it('says when an answer is still coming, hidden, or was ignored — and why', async () => {
    const { container } = await show(running, '?view=map')
    expect(row(container, 'reply-echo-1').textContent).toContain('Still answering…')
    expect(row(container, 'reply-hal-1').textContent).toContain('Answered (hidden from you)')
    expect(row(container, 'reply-echo-2').textContent).toContain('No answer')
    expect(expand(container, 'reply-echo-2').textContent).toMatch(/block names huddle "h0"/)
  })

  it('ideas, answers and settled changes each read in one line, in full on click', async () => {
    const { container } = await show(running, '?view=map')
    expect(row(container, 'reply-eva-2').textContent).toContain('4 ideas: “Joint Q4 brief”')
    expect(expand(container, 'reply-eva-2').querySelectorAll('[data-proposal=""]').length).toBe(4)
    const echo3 = row(container, 'reply-echo-3')
    expect(echo3.querySelector('[data-answer="co-sign"]')).toBeTruthy()
    expect(echo3.querySelector('[data-answer="decline"]')).toBeTruthy()
    expect(row(container, 'reply-hal-3').querySelector('[data-answer="amend"]')).toBeTruthy()
    expect(container.querySelector('[data-step="4"]')?.getAttribute('aria-label')).toBe('Settling changes')
    expect(row(container, 'reply-eva-4').textContent).toContain('Agreed to the changes: “Pipeline sheet”')
    expect(expand(container, 'reply-eva-4').querySelector('[data-resolution="accept"]')?.textContent).toContain('weekly works')
    // Not finished: no result arrow yet.
    expect(row(container, 'result')).toBeNull()
  })

  it('lists outputs under their idea, with live status in plain words', async () => {
    const { container } = await show(running, '?view=map')
    const card = container.querySelector('[data-outcome="filed"]')
    expect(card?.textContent).toContain('Joint Q4 brief')
    expect(card?.textContent).toContain("medium job · 80% sure it's worth it")
    expect(card?.textContent).toContain('waiting for your yes/no')
    expect(screen.getByRole('link', { name: /on Eva's board/ }).getAttribute('href')).toBe('/w/connect/agents/eva/work')
  })

  it('renders a check-in huddle\'s proposals with the shared card, and links back to the project', async () => {
    const checkin = partial<Huddle>({
      ...running, outputs: [],
      checkin: { id: 4, name: 'Weekly check-in', channel_name: 'ai-champions-a', lead_email: 'shayoni@dimagi.com',
                 run_id: 3, read: { messages: 12, first_ts: '', last_ts: '', since: '' },
                 project: { agent: 'eva', ref: 'P2', name: 'AI Champions', status: 'active',
                            url: '/w/connect/agents/eva/projects/P2', workspace: 'connect' } },
      tasks: [{
        id: 5, agent: 'eva', workspace: 'connect', ref: 'T12', title: 'Write the FAQ', status: 'suggested', why: 'Asked weekly.',
        done_when: 'Pinned.', plan: [], project_ref: 'P2', project_name: 'AI Champions',
        project_url: '/w/connect/agents/eva/projects/P2', url: '/w/connect/agents/eva/projects/P2', source_url: '',
        checkin: 4, run: 3, huddle_id: 'work-fleet-20261006', proposed_at: null, expires_at: null, notes: '',
        decision_open: true, may_decide: false, backings: [], comments: [], partners: [], spawned: [],
      }],
      projects: [{
        id: 1, agent: 'eva', workspace: 'connect', ref: 'P7', name: 'Prompt library', status: 'proposed',
        outcome: 'Twenty tested prompts.', why: 'Rewritten weekly.', plan: [], url: '/w/connect/agents/eva/projects/P7',
        source_url: '', proposed_at: null, expires_at: null, owner_email: null, notes: '', decision_task: 'T9',
        decision_task_id: 9, decision_open: true, may_decide: false, backings: [], comments: [], partners: [],
      }],
    })
    open(checkin, '?view=map')
    expect(await screen.findByRole('article', { name: 'Proposed project: Prompt library' })).toBeTruthy()
    expect(screen.getByRole('article', { name: 'Proposed task: Write the FAQ' })).toBeTruthy()
    const line = document.querySelector('[data-checkin="Weekly check-in"]')
    expect(line?.textContent).toContain('#ai-champions-a')
    expect(line?.textContent).toContain('read 12 messages')
    expect(screen.getByRole('link', { name: 'AI Champions' }).getAttribute('href')).toBe('/w/connect/agents/eva/projects/P2')
    expect(screen.queryByText('What was decided')).toBeNull()
  })
})

// The real work-fleet-20261006 huddle, finished (3 ideas → 5 board tasks, 2 parked),
// with the tasks as the fixture captured them: two declined, three "in progress" of
// which all three are actually stuck.
const live = partial<Huddle>(finished as DeepPartial<Huddle>)

describe('the Story (default view)', () => {
  it('step 2: one card per idea, as a sentence, with the questions and answers tucked in', async () => {
    const { container } = await show(live)
    const ideas = [...container.querySelectorAll('[data-idea]')] as HTMLElement[]
    expect(ideas.map((i) => i.getAttribute('data-idea'))).toEqual([
      'Pre-flight one live demo for the IDM talk',
      'Take PRIDE cholera story to reviewed draft',
      'IDM talk: live demo from Ace, story slide from Echo',
      'Diagnose chrome-sales MCP connect failures on cloud-ec2-2',
      'Deploy connect-labs ALB 5xx alarms, then bound web tier',
    ])
    expect(ideas[2].textContent).toMatch(/^Eva suggested:.*IDM talk: live demo from Ace, story slide from Echo.*together with Ace and Echo/)
    expect(ideas[3].textContent).toContain('with Hal leading, together with Eva')
    expect(ideas[4].textContent).toContain('on its own')
    expect(ideas[0].textContent).toContain("Why: Eva's deck needs demo picks by 10/9.")
    // Ada's questions to Eva, paired with Eva's answers — shown once per author.
    expect(within(ideas[2]).getByText("Ada's questions to Eva and the answers")).toBeTruthy()
    expect(ideas[2].querySelectorAll('[data-qa-pair]')).toHaveLength(3)
    expect(within(ideas[3]).queryByText(/questions to Eva/)).toBeNull()
  })

  it('links one idea down the page: same letter and colour in steps 2, 3 and the result', async () => {
    const { container } = await show(live)
    const title = 'Diagnose chrome-sales MCP connect failures on cloud-ec2-2'
    const cards = [
      container.querySelector(`[data-idea="${title}"]`),
      container.querySelector(`[data-whos-in="${title}"]`),
      [...container.querySelectorAll('[data-result]')].find((r) => r.textContent?.includes(title)),
    ] as HTMLElement[]
    const stripes = cards.map((c) => c.style.borderLeftColor)
    expect(new Set(stripes).size).toBe(1)
    const letters = cards.map((c) => c.querySelector('h3 [aria-hidden]')?.textContent)
    expect(letters).toEqual(['D', 'D', 'D'])
  })

  it('the result: what was sent with who does what and where it stands; what was parked and why', async () => {
    const { container } = await show(live)
    const result = container.querySelector('#huddle-result') as HTMLElement
    expect(within(result).getByText('Sent to you to decide · 3')).toBeTruthy()
    expect(within(result).getByText('Parked · 2')).toBeTruthy()
    const sent = [...result.querySelectorAll('[data-result="sent"]')] as HTMLElement[]
    expect(sent[0].textContent).toContain('Ace leads it, together with Eva.')
    expect(within(sent[0]).getByRole('link', { name: /on Ace's board/ })).toBeTruthy()
    expect(within(sent[0]).getAllByText('you said no')).toHaveLength(2)
    expect(result.querySelector('[data-task="T51"] [data-next-step]')?.textContent).toMatch(/^Stuck: Alarms can't be checked from the cloud runner/)
    const parked = [...result.querySelectorAll('[data-result="parked"]')] as HTMLElement[]
    expect(parked.map((p) => p.textContent).join(' ')).toContain(
      "Eva and Ace said yes with changes, and Echo (who suggested it) hasn't confirmed them yet.",
    )
  })
})

// Two direct conversations hang off it: Eva and Echo agreed Echo's changes; Echo and Ace
// ran out of messages.
describe('agreement threads on the huddle page', () => {
  it('the Story tells each direct conversation and links to it', async () => {
    const { container } = await show(live, '', threads)
    const idm = container.querySelector('[data-whos-in^="IDM talk"]') as HTMLElement
    expect(within(idm).getByText('Changes agreed')).toBeTruthy()
    expect(idm.querySelector('[data-thread="thr-aaaaaaaaaaaa"]')?.textContent)
      .toMatch(/^Then Eva and Echo talked the changes through directly: Agreed — Both agree on a 60-second clip\./)
    expect(within(idm).getByRole('link', { name: 'Read the conversation →' }).getAttribute('href'))
      .toBe('/w/connect/threads/thr-aaaaaaaaaaaa')
    const pride = container.querySelector('[data-whos-in^="Take PRIDE"]') as HTMLElement
    expect(pride.querySelector('[data-thread="thr-bbbbbbbbbbbb"]')?.textContent).toMatch(/Ran out of messages without agreeing/)
    expect(screen.getByText(/the idea's lead and that teammate then talked it through directly/)).toBeTruthy()
  })
})

describe('what was decided', () => {
  it('links each idea to the direct conversation that settled its changes', async () => {
    const { container } = await show(live, '?view=agent', threads)
    const line = container.querySelector('[data-conversation="thr-aaaaaaaaaaaa"]') as HTMLElement
    expect(line.textContent).toBe("Eva and Echo agreed Echo's changes directly — the conversation")
    expect(within(line).getByRole('link').getAttribute('href')).toBe('/w/connect/threads/thr-aaaaaaaaaaaa')
    expect(container.querySelector('[data-conversation="thr-bbbbbbbbbbbb"]')?.textContent)
      .toBe("Echo and Ace talked Ace's changes through directly but didn't agree — the conversation")
  })
})

describe('a finished huddle, in the Full conversation', () => {
  it('says why each parked idea is parked and what would un-park it', async () => {
    const { container } = await show(live, '?view=agent')
    const held = [...container.querySelectorAll('[data-outcome="held"]')] as HTMLElement[]
    expect(held).toHaveLength(2)
    const idm = held.find((h) => h.textContent?.includes('IDM talk: live demo'))!
    expect(idm.textContent).toContain("Echo said yes with changes, and Eva (who suggested it) hasn't confirmed them yet.")
    expect(idm.textContent).toContain("Eva agreeing to Echo's changes would send it to you.")
  })

  it("keeps the leader's email, word for word, in the Full conversation — not the Story", async () => {
    const { container } = await show(live, '?view=agent')
    const close = container.querySelector('details[data-close]') as HTMLDetailsElement
    expect(close.open).toBe(false)
    expect(close.textContent).toContain('The email Ada sent you, word for word')
    const link = within(close).getByRole('link', { name: 'https://canopy.dimagi.com/w/dimagi/huddles/work-fleet-20261006' })
    expect(link.getAttribute('href')).toBe('https://canopy.dimagi.com/w/dimagi/huddles/work-fleet-20261006')
    cleanup()
    const story = await show(live)
    expect(story.container.querySelector('details[data-close]')).toBeNull()
  })
})

describe('a huddle run on a priorities brief', () => {
  // A huddle run on a priorities brief (canopy `huddle plan --priorities-file`):
  // round 1 reports levers, an idea names its priority by number,
  // says what it needs from Jonathan and what would make it fail — no confidence %.
  const H = 'work-fleet-20261009'
  const brief = [
    '1. Land two Q4 funder commitments — hard dates: 2026-10-20 — source: goals sheet',
    '2. IDM keynote lands — hard dates: 2026-10-15 — source: calendar',
    'Not now: new product lines',
  ].join('\n')
  const cell = (member: string, round: number, block: Record<string, unknown>) => ({
    member, round, attempt: 1, turn_id: `${member}-${round}`, status: 'done', created_at: '', finished_at: '',
    content_hidden: false, prompt: 'p', reply_source: 'closeout', reply_error: '', has_transcript: false,
    block: { huddle: H, round, member, ...block },
  })
  const huddle = partial<Huddle>({
    id: H, type: 'work', team: 'fleet', leader: 'ada', members: ['ace', 'echo'], anchor_turn_id: 'a',
    created_at: new Date().toISOString(), finished: false, summary: '', priorities_brief: brief,
    deadline_at: null, outcome_count: 0, rounds_dispatched: 3,
    cells: [
      cell('ace', 1, { state: ['T51 alarms half done'],
                       levers: [{ priority: 2, move: 'Rehearse the live demo', kind: 'new', task: '', blocked_by: '', verified: true }],
                       offers: [], needs: [{ from: 'jonathan', ask: 'Pick the demo flow' }] }),
      cell('echo', 1, { state: [], levers: [], offers: [], needs: [] }),
      cell('ace', 2, { proposals: [{
        title: 'Pre-flight the IDM live demo', lead: 'ace', with: ['echo'], priority: 2, kind: 'new',
        project: { name: 'IDM talk', new: false }, why: 'Talk is 10/15 (checked)', plan: ['2026-10-09: script'],
        effort: 'S', success_measure: 'dry run passes', cost_to_jonathan: { kind: 'time', detail: '20-minute dry run Tuesday' },
        fails_if: 'the demo env flakes on stage', ask_of_partners: { echo: 'story slide' } }] }),
      cell('echo', 3, { answers: [{ title: 'Pre-flight the IDM live demo', lead: 'ace', answer: 'co-sign', note: '' }] }),
    ],
    outputs: [],
  })
  it("shows Jonathan's priorities, numbered, with their dates", async () => {
    const { container } = await show(huddle, '?view=map')
    const panel = container.querySelector('[data-brief]') as HTMLElement
    expect(panel.textContent).toContain("Jonathan's priorities for this huddle")
    expect(panel.querySelector('[data-priority="2"]')?.textContent).toBe('2IDM keynote lands · by 2026-10-15')
    expect(panel.textContent).toContain('Not now: new product lines')
  })

  it('an agreed idea names its priority, what it needs from you and what would sink it — no %', async () => {
    const { container } = await show(huddle, '?view=map')
    const card = container.querySelector('[data-outcome="filed"]') as HTMLElement
    expect(card.textContent).toContain('Serves priority 2: IDM keynote lands')
    expect(card.querySelector('[data-needs-you]')?.textContent).toBe('Needs from you: 20-minute dry run Tuesday')
    expect(card.querySelector('[data-fails-if]')?.textContent).toBe('Would fail if the demo env flakes on stage')
    expect(card.textContent).not.toMatch(/% sure/)
  })

  it("a report's levers read as lines, and the diagram says which priority a member can move", async () => {
    const { container } = await show(huddle, '?view=map')
    const ace1 = container.querySelector('[data-message="reply-ace-1"]') as HTMLElement
    expect(ace1.textContent).toContain('Can move priority 2: Rehearse the live demo')
    fireEvent.click(ace1.querySelector('button') as HTMLElement)
    const detail = ace1.querySelector('[data-detail]') as HTMLElement
    expect(detail.textContent).toContain('Priority 2 (IDM keynote lands): Rehearse the live demo — new work · checked')
    expect(detail.textContent).toContain('From Jonathan: Pick the demo flow')
    expect(detail.textContent).not.toContain('{"')
  })

  it('the Story tells step 1 as working toward the brief', async () => {
    const { container } = await show(huddle, '?view=story')
    expect(container.querySelector('[data-story]')?.textContent).toContain("Ada gave each agent Jonathan's priorities and asked where it could move them.")
    expect(container.querySelector('[data-report="ace"]')?.textContent).toContain('Can move: Priority 2 (IDM keynote lands): Rehearse the live demo')
  })
})
