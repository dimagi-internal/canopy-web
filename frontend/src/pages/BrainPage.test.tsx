// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { enabled } from '@/testing/interact'
import { renderWithRouter } from '@/testing/render'
import type * as BrainApi from '@/api/brain'
import type { BrainState, BrainOutput } from '@/api/brain'
import { partial, type DeepPartial } from '@/testing/partial'

const getBrainState = vi.fn<typeof BrainApi.getBrainState>()
const getBrainLinks = vi.fn<typeof BrainApi.getBrainLinks>()
const getBrainRuns = vi.fn<typeof BrainApi.getBrainRuns>()
const listBrainOutputs = vi.fn<typeof BrainApi.listBrainOutputs>()
const getBrainOutput = vi.fn<typeof BrainApi.getBrainOutput>()
const getBrainAutonomy = vi.fn<typeof BrainApi.getBrainAutonomy>()
const getBrainLately = vi.fn<typeof BrainApi.getBrainLately>()
const setBrainLevel = vi.fn<typeof BrainApi.setBrainLevel>()
const getBrainProgress = vi.fn<typeof BrainApi.getBrainProgress>()
const runTargetNow = vi.fn<typeof BrainApi.runTargetNow>()
const addTarget = vi.fn<typeof BrainApi.addTarget>()
const removeTarget = vi.fn<typeof BrainApi.removeTarget>()
const setLearningReads = vi.fn<typeof BrainApi.setLearningReads>()
const configureLearner = vi.fn<typeof BrainApi.configureLearner>()
const acknowledgeFlag = vi.fn<typeof BrainApi.acknowledgeFlag>()
const setOutputStatus = vi.fn<typeof BrainApi.setOutputStatus>()
const recordOutputOpened = vi.fn<typeof BrainApi.recordOutputOpened>(async () => undefined)
const setTargetBudget = vi.fn<typeof BrainApi.setTargetBudget>()
const whyNotRead = vi.fn<typeof BrainApi.whyNotRead>()
const getBrainScorecard = vi.fn<typeof BrainApi.getBrainScorecard>()
const getFixPlan = vi.fn<typeof BrainApi.getFixPlan>()
const askFix = vi.fn<typeof BrainApi.askFix>()
const listLearningGroups = vi.fn<typeof BrainApi.listLearningGroups>()
const createLearningGroup = vi.fn<typeof BrainApi.createLearningGroup>()
const deleteLearningGroup = vi.fn<typeof BrainApi.deleteLearningGroup>()
vi.mock(import('@/api/brain'), () => ({
  getBrainScorecard, getFixPlan, askFix, getBrainAutonomy, getBrainLately, setBrainLevel, getBrainProgress,
  getBrainState, getBrainLinks, getBrainRuns, listBrainOutputs, getBrainOutput, runTargetNow, addTarget, removeTarget, setLearningReads,
  listLearningGroups, createLearningGroup, deleteLearningGroup,
  configureLearner, acknowledgeFlag, recordOutputOpened, setOutputStatus, setTargetBudget, whyNotRead, OUTPUTS_READ: 500 as const,
}))

const { BrainPage } = await import('./BrainPage')

const LATELY: BrainApi.BrainLately = {
  since: '2026-12-26T12:00:00Z', hours: 24,
  reading: { runs: 58, running: 1, unwell: 0, read: 1040, findings: 344, minutes: 600, minutes_after_reading: 80,
    tokens: 1200000, runs_without_tokens: 3, slowest: [] },
  fixing: { done: 240, done_with_test: 194, done_without_link: 0, done_raised_since: 185, done_high_stakes: 4,
    unfinished: 1, unfinished_named: [{ id: 5, title: 'Half done', status: 'accepted', why: '' }],
    reopened: 1, reopened_named: [{ id: 6, title: 'Links left out', status: 'done', why: 'Seen again on Tuesday.' }] },
}

/** The outputs the server holds, answered as its list does: the open ones or the closed ones. */
const serve = (rows: BrainOutput[]) => listBrainOutputs.mockImplementation(async (_ws, which) =>
  rows.filter((o) => (o.status === 'done' || o.status === 'dismissed') === (which === 'closed')))

const learner = (slug: string, purpose_class: string, more: Record<string, unknown> = {}) => ({
  slug, name: slug, purpose_class, enabled: true, scope: 'full', operators: ['ada'], entry: '',
  accountable: 'JJ', runnable: purpose_class === 'system' || purpose_class === 'project', targets: 0,
  configurable: false, ...more,
})

const STATE = (owner: boolean) => partial<BrainState>({
  learning_reads: {
    workspace: 'dimagi', on: true, own: true, source: 'dimagi', can_edit: owner,
    changes: owner ? [{ at: new Date().toISOString(), by: 'jj@dimagi.com', before: null, after: true, was_on: false,
      now_on: true }] : [],
  },
  workspace: 'dimagi',
  can_manage: owner,
  workspaces: ['dimagi'],
  admin_workspaces: owner ? ['dimagi'] : [],
  canopy_admin: false,
  consent: {
    mine: ['system'],
    workspaces: [
      { workspace: 'dimagi', name: 'Dimagi', members: 12, small: 3, agreed_any: 3, agreed: { individual: null, memory: null, project: 3, system: null, aggregate: 5 } },
    ],
  },
  sources: [{ workspace: 'dimagi', scope: 'yours', open: 4, withdrawn: 1, sealed: { sensitive: 2 } }],
  links: [{ project: 'supply', name: 'Supply', workspace: 'dimagi', tier: 'core', count: 2 }],
  learners: [learner('system-learning', 'system', { configurable: owner }), learner('project-learning', 'project'),
    learner('coaching', 'individual'), learner('project-readers', 'project', { runnable: false, operators: [] })],
  targets: [
    { id: 7, learner: 'system-learning', workspace: 'dimagi', project: '', label: 'dimagi', schedule_id: 70,
      agent: 'ada', cron: '0 6 * * *', timezone: 'UTC', enabled: true, created_by: 'jj@dimagi.com', created_at: '',
      last_run: null, can_manage: owner,
      budget: { max_sources_per_run: 50, max_outputs_per_run: 20, max_runs_per_day: 4, max_outputs_per_day: 50,
        max_tokens_per_day: null, today: { runs: 1, outputs: 2, tokens: 1200 } } },
    { id: 8, learner: 'project-learning', workspace: 'dimagi', project: 'supply', label: 'dimagi/supply', schedule_id: 80,
      agent: 'ada', cron: '0 7 * * 1', timezone: 'UTC', enabled: false, created_by: 'jj@dimagi.com', created_at: '',
      last_run: { id: 3, state: 'done', created_at: new Date().toISOString() }, can_manage: owner },
  ],
  flags: owner ? [{ id: 5, kind: 'github.pull', ref: 'https://github.com/dimagi-internal/canopy/pull/77', workspace: 'dimagi',
    run: 3, learner: 'system-learning', owner: 'jj@dimagi.com', reason: 'a session it came from was removed (excluded)',
    changed_at: new Date().toISOString(), acknowledged: false }] : [],
  runs: { open: 0, done: 1, failed: 0 },
  cascade: [],
})

const RUN = {
  id: 3, learner: 'system-learning', purpose: 'improve', subject_type: 'system', subject: 'system', state: 'done',
  created_at: new Date().toISOString(), finished_at: null, reads: 2,
  sessions: [{ session_id: 's1', workspace: 'dimagi', title: 'runner debugging' }], hidden: 1,
  context: { version: 1, run: 3, state: 'done', learner: 'system-learning', learner_name: 'System learning',
    purpose_class: 'system', purpose: 'improve', entry: '/canopy:brain-learn', output_kinds: ['finding'],
    subject_type: 'system', subject: 'dimagi', scope: 'dimagi',
    target: { id: 7, kind: 'workspace', workspace: 'dimagi', project: '', schedule_id: 70 },
    accountable: { email: 'jj@dimagi.com', name: 'JJ' }, sessions_due: 9, source_ids_due: [],
    budget: { max_sources_per_run: 50, max_outputs_per_run: 20, sources_left: 0, outputs_left: 0, stopped: '' },
    how: 'Read only with brain_read' },
}

const ago = (days: number) => new Date(Date.now() - days * 86_400_000).toISOString()
const finding = (id: number, more: DeepPartial<BrainOutput> = {}) => partial<BrainOutput>({
  id, learner: 'system-learning', kind: 'finding', workspace: 'dimagi', subject_type: 'system', subject: '', key: `k${id}`,
  title: `finding ${id}`, body: {}, state: 'active', status: 'open', seen: 1, may_set_status: true,
  created_at: ago(5), last_seen_at: ago(5), sessions: [], hidden_sessions: 0, source_sessions: [], needs: 'start', rank: 1, about: '', ...more,
})
const WEEKS = Array.from({ length: 8 }, (_, i) => `2026-0${(i % 9) + 1}-0${(i % 9) + 1}`)
const SCORECARD = {
  weeks: WEEKS,
  targets: [{ target: 7, learner: 'system-learning', label: 'dimagi', workspace: 'dimagi', project: '',
    weeks: WEEKS.map((week, i) => ({ week, open: i === 7 ? 2 : 0, accepted: i === 6 ? 1 : 0, fixed: 0, done: i === 5 ? 1 : 0,
      dismissed: i === 4 ? 2 : 0 })),
    open: 2, accepted: 1, fixed: 0, done: 1, dismissed: 2, precision: 0.5, open_now: 2, faded_now: 1, came_back: 1,
    by_people: 0, quiet: '' }],
}
const OUTPUTS = [
  finding(1, {
    title: 'The runner idles without a delegation', rank: 3, impact: 'high', seen: 3, last_seen_at: ago(1),
    body: {
      severity: 'high', type: 'provision', signal: 'over_claim', suggested_fix: 'surface the 409',
      fix_belongs: { repo: 'canopy', agent: 'ada', skill: 'turn' },
      evidence: [
        { source: 41, index: 12, quote: 'claim refused: no delegation' },
        { source: 42, index: 3, quote: 'still waiting on the runner' },
        { source: 41, index: 30, quote: 'third quote' },
        { source: 41, index: 31, quote: 'fourth quote' },
      ],
      proof: 'proven', not_checked: 'whether it is fixed on main', nested: { x: 1 }, extra_note: ['a', 'b'],
      uncounted: [{ source: 9, why: 'it only reviewed this', at: '2026-11-01T00:00:00Z', through: 4 }],
      merged_from: [{ id: 8, key: 'canopy:x', seen: 1, title: 'An earlier duplicate' }],
    },
    sessions: [{ session_id: 's1', workspace: 'dimagi', title: 'runner debugging' }], hidden_sessions: 2,
    source_sessions: [{ source: 41, session_id: 's1', workspace: 'dimagi', title: 'runner debugging' }],
  }),
  finding(2, { title: 'A medium one seen lately', impact: 'medium', last_seen_at: ago(0), body: { severity: 'medium',
    fix_belongs: { repo: 'canopy-web' } } }),
  finding(3, { title: 'A high one seen long ago', rank: 2, impact: 'high', last_seen_at: ago(9), body: { severity: 'high',
    fix_belongs: { repo: 'canopy-web' } } }),
  finding(4, { title: 'An old dismissed one', status: 'dismissed', needs: 'closed', body: { severity: 'high', fix_belongs: { repo: 'ace' } } }),
]

/** A finding's row, opened. */
async function openFinding(title: string): Promise<HTMLElement> {
  const card = await screen.findByRole('listitem', { name: title })
  fireEvent.click(within(card).getByRole('button', { name: new RegExp(title) }))
  return card
}

function setup(owner = false, url = '/w/dimagi/brain?tab=setup') {
  getBrainState.mockResolvedValue(STATE(owner))
  getBrainLinks.mockResolvedValue({ links: [{ id: 9, project: 'supply', name: 'Supply', workspace: 'dimagi', tier: 'core',
    how: 'declared', confidence: null, evidence: [], session_id: 's1', title: 'tender work', started_at: '' }],
  next_before: 9, done: true })
  getBrainRuns.mockResolvedValue(partial({ runs: [RUN], next_before: 3, done: true }))
  if (!listBrainOutputs.getMockImplementation()) serve(OUTPUTS)
  if (!getBrainOutput.getMockImplementation()) getBrainOutput.mockRejectedValue(new Error('No such output'))
  getBrainScorecard.mockResolvedValue(SCORECARD)
  getBrainLately.mockResolvedValue(LATELY)
  getBrainAutonomy.mockResolvedValue({ held: 9, judged: 13, level: 'Maximum', earned: 'Careful', chosen: 'Maximum',
    chosen_until: '2027-01-02T12:00:00Z', chosen_by: 'Olive', can_choose: owner, started_today: 2,
    early_days: 5, early_held: 30, early_judged: 36, reasons: [
      { held: false, because: 'weak_fix', fixes: 4 }, { held: true, because: 'unchecked', fixes: 9 }], may_fix: [OUTPUTS[0]], levels: [
    { name: 'Stopped', now: false, earned: true, judged: 20, held: 0, days: 0, sure: 1, sure_once: null },
    { name: 'Careful', now: false, earned: true, judged: 0, held: 0, days: 7, sure: 0.5, sure_once: null },
    { name: 'Bold', now: false, earned: true, judged: 40, held: 0.75, days: 30, sure: 0.4, sure_once: 0.7 },
    { name: 'Maximum', now: true, earned: false, judged: 0, held: 0, days: null, sure: 0.25, sure_once: 0.25 }] })
  getBrainProgress.mockResolvedValue({ week: '2026-12-14', by_driver: [], waiting: 3, parts: [
    { key: 'problems', about: 'all', more_is_better: false, now: { count: 12, of: 40 }, before: { count: 24, of: 40 }, verdict: 'improved', less_often: 0,
      earlier: [{ week: '2026-11-30', count: 28, of: 40 }, { week: '2026-12-07', count: 26, of: 40 }] },
    { key: 'held', about: 'problems', more_is_better: true, now: { count: 4, of: 8 }, before: { count: 0, of: 0 }, verdict: 'too_few', earlier: [], less_often: 2 },
    { key: 'imp_caught', about: 'improvements', more_is_better: true, now: { count: 3, of: 9 }, before: { count: 0, of: 0 },
      verdict: 'too_few', earlier: [], less_often: 0 },
  ], found: [{ kind: 'ideas', weeks: [{ week: '2026-12-07', raised: 5, taken_up: 1, declined: 0, waiting: 4 },
    { week: '2026-12-14', raised: 9, taken_up: 0, declined: 2, waiting: 7 }] }] })
  listLearningGroups.mockResolvedValue([{ workspace: 'dimagi', handle: 'kc-and-mbw', name: 'KC and MBW', about: 'Photos',
    projects: [{ handle: 'kc', name: 'KC', read: true }, { handle: 'mbw', name: 'MBW', read: true }],
    can_manage: owner, targets: [] }])
  runTargetNow.mockResolvedValue(partial({ ...RUN, id: 4, state: 'open' }))
  return renderWithRouter(<BrainPage />, { at: url, path: '/w/:workspace/brain' })
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  listBrainOutputs.mockReset()
  getBrainOutput.mockReset()
})

describe('BrainPage', () => {
  it('shows what a run was told, its target\'s budget and today\'s use', async () => {
    setup(true)
    expect(await screen.findByText('context')).toBeTruthy()
    expect(screen.getByText('jj@dimagi.com', { selector: 'dd' })).toBeTruthy()
    expect(screen.getByText(/today 1\/4 runs, 2\/50 outputs, 1200 tokens/)).toBeTruthy()
  })

  it('changes a target\'s budget', async () => {
    setup(true)
    setTargetBudget.mockResolvedValue(partial({}))
    fireEvent.click((await screen.findAllByRole('button', { name: 'Budget…' }))[0])
    const form = screen.getByRole('form', { name: 'Budget of dimagi' })
    fireEvent.change(within(form).getByLabelText('sessions a run'), { target: { value: '10' } })
    fireEvent.click(within(form).getByRole('button', { name: 'Save budget' }))
    await waitFor(() => expect(setTargetBudget).toHaveBeenCalledWith('dimagi', 7, expect.objectContaining({
      max_sources_per_run: 10, clear_tokens: true })))
  })

  it('sends a target\'s fade windows by type and its dismissal cooldown, and refuses a malformed map', async () => {
    setup(true)
    setTargetBudget.mockResolvedValue(partial({}))
    fireEvent.click((await screen.findAllByRole('button', { name: 'Budget…' }))[0])
    const form = screen.getByRole('form', { name: 'Budget of dimagi' })
    fireEvent.change(within(form).getByLabelText('fade days by finding type'), { target: { value: 'design' } })
    expect((within(form).getByRole('button', { name: 'Save budget' }) as HTMLButtonElement).disabled).toBe(true)
    fireEvent.change(within(form).getByLabelText('fade days by finding type'), { target: { value: 'design=120, Friction: 14' } })
    fireEvent.change(within(form).getByLabelText('days a dismissed finding stays dismissed'), { target: { value: '30' } })
    fireEvent.click(within(form).getByRole('button', { name: 'Save budget' }))
    await waitFor(() => expect(setTargetBudget).toHaveBeenCalledWith('dimagi', 7, expect.objectContaining({
      fade_days_by_type: { design: 120, friction: 14 }, dismiss_cooldown_days: 30 })))
  })

  it('shows each target\'s scorecard: weekly bars, precision, open, faded and came back', async () => {
    setup(true)
    const card = await screen.findByRole('region', { name: 'Learner scorecard' })
    await within(card).findByText('50%')
    expect(getBrainScorecard).toHaveBeenCalledWith('dimagi')
    expect(within(card).getByRole('img', { name: /dimagi: findings made in each of the last 8 weeks/ })).toBeTruthy()
    expect(within(card).getByText('6 in 8 weeks')).toBeTruthy()
    expect(within(card).getByText('Dismissed')).toBeTruthy()              // the legend names every fill
  })

  it('draws what a finding reaches and when it was seen, and opens its evidence from the strip', async () => {
    serve([{ ...OUTPUTS[0], sessions_seen: 3, people_seen: 2, breadth: 'pattern',
      came_back: true, recurs_of: 99, sightings: [ago(20), ago(6), ago(1)] }])
    setup(true, '/w/dimagi/brain?tab=findings&group=start')
    const card = await openFinding('The runner idles without a delegation')
    expect(within(card).getByText(/canopy · 3 sessions · 2 people/)).toBeTruthy()
    expect(within(card).getByText('Came back')).toBeTruthy()
    expect(within(card).getByRole('group', { name: 'Seen in 3 sessions with 2 people' })).toBeTruthy()
    expect(within(card).getByRole('img', { name: /^Seen 3 times, first / })).toBeTruthy()
    expect(within(card).queryByText('fourth quote')).toBeNull()
    fireEvent.click(within(card).getByRole('button', { name: '3 sessions' }))
    expect(within(card).getByText('fourth quote')).toBeTruthy()
  })

  it('asks an agent to fix a finding, saying first exactly what that starts and the message it sends', async () => {
    serve([{ ...OUTPUTS[0], fixer: { slug: 'ada', name: 'Ada' }, may_request_fix: true },
      ...OUTPUTS.slice(1)])
    getFixPlan.mockResolvedValue(partial({ agent: { slug: 'ada', name: 'Ada' }, label: 'Ask Ada to fix this', continues: false,
      agents: [{ slug: 'ada', name: 'Ada', workspace: 'dimagi' }, { slug: 'otto', name: 'Otto', workspace: 'connect' }],
      check: { label: 'Check if this was fixed', what_happens: 'Ada changes neither.', brief: 'Only check.' },
      what_happens: 'Starts a conversation between you and Ada, with this finding as the brief.',
      brief: 'Jonathan asked you to fix finding 1.' }))
    setup(true, '/w/dimagi/brain?tab=findings&group=start')
    const card = await openFinding('The runner idles without a delegation')
    expect(within(card).queryByRole('button', { name: 'Accept' })).toBeNull()
    const ask = await within(card).findByRole('button', { name: 'Ask Ada to fix this' })
    expect(getFixPlan).toHaveBeenCalledWith('dimagi', 1, '')
    expect(await within(card).findByText(/Starts a conversation between you and Ada/)).toBeTruthy()
    expect(within(card).getByText('Jonathan asked you to fix finding 1.')).toBeTruthy()
    askFix.mockResolvedValue({ output: { ...OUTPUTS[0], status: 'accepted', fix_agent: { slug: 'ada', name: 'Ada' },
      fix_session: '/w/dimagi/sessions/f1' }, session_id: 'f1', session_url: 'https://x/w/dimagi/sessions/f1' })
    fireEvent.click(ask)
    await waitFor(() => expect(askFix).toHaveBeenCalledWith('dimagi', 1, { agent: 'ada', purpose: 'fix', answers: '', note: '' }))
    expect(await within(card).findByText(/Ada is fixing this/)).toBeTruthy()
    expect(within(card).getByRole('link', { name: 'Open the conversation' }).getAttribute('href')).toBe('/w/dimagi/sessions/f1')
    fireEvent.click(within(card).getByRole('button', { name: /The runner idles/ }))
    setOutputStatus.mockResolvedValue({ ...OUTPUTS[0], status: 'done' })
    fireEvent.click(within(card).getByRole('button', { name: 'Mark done' }))
    await waitFor(() => expect(setOutputStatus).toHaveBeenCalledWith('dimagi', 1, 'done', ''))
  })

  it('asks another agent, and asks only for a check, which leaves the finding open with the conversation linked', async () => {
    serve([{ ...OUTPUTS[0], may_request_fix: true }, ...OUTPUTS.slice(1)])
    const agents = [{ slug: 'ada', name: 'Ada', workspace: 'dimagi' }, { slug: 'otto', name: 'Otto', workspace: 'connect' }]
    getFixPlan.mockImplementation(async (_ws, _id, slug) => {
      const name = slug === 'otto' ? 'Otto' : 'Ada'
      return partial({ agents, agent: { slug: name.toLowerCase(), name }, label: `Ask ${name} to fix this`, continues: false,
        what_happens: `Starts with ${name}.`, brief: 'Fix it.',
        check: { label: 'Check if this was fixed', what_happens: `${name} looks and changes nothing.`, brief: 'Only check.' } })
    })
    setup(true, '/w/dimagi/brain?tab=findings&group=start')
    const card = await openFinding('The runner idles without a delegation')
    fireEvent.change(await within(card).findByLabelText('Agent to ask'), { target: { value: 'otto' } })
    expect(await within(card).findByText('Otto looks and changes nothing.')).toBeTruthy()
    askFix.mockResolvedValue({ output: { ...OUTPUTS[0], may_request_fix: true, fix_agent: { slug: 'otto', name: 'Otto' },
      fix_session: '/w/connect/sessions/c1' }, session_id: 'c1', session_url: 'https://x/w/connect/sessions/c1' })
    fireEvent.click(within(card).getByRole('button', { name: 'Check if this was fixed' }))
    await waitFor(() => expect(askFix).toHaveBeenCalledWith('dimagi', 1, { agent: 'otto', purpose: 'check', answers: '', note: '' }))
    expect(await within(card).findByText(/Otto was asked about this/)).toBeTruthy()
    expect(within(card).queryByText(/is fixing this/)).toBeNull()
  })

  it('says when a finding happened, apart from when learning read of it', async () => {
    serve([{ ...OUTPUTS[0], happened_at: ago(3) }, ...OUTPUTS.slice(1)])
    setup(true, '/w/dimagi/brain?tab=findings&group=start')
    const card = await openFinding('The runner idles without a delegation')
    expect(within(card).getAllByText('3 days ago')[0]).toBeTruthy()
    expect(within(card).getByText(/last read by learning 1d ago/)).toBeTruthy()
  })

  it('says a finding is already fixed or not worth fixing, each choice saying what it does', async () => {
    serve([OUTPUTS[0], { ...OUTPUTS[1], fixer: { slug: 'ada', name: 'Ada' } },
      ...OUTPUTS.slice(2)])
    setup(true, '/w/dimagi/brain?tab=findings&group=start')
    const card = await openFinding('A medium one seen lately')
    // An agent may set a status but never asks for a fix itself: it is told who does, and nothing is fetched.
    expect(within(card).queryByRole('button', { name: /fix this/ })).toBeNull()
    expect(within(card).getByText(/for a person who decides on it, signed in as themselves/)).toBeTruthy()
    expect(getFixPlan).not.toHaveBeenCalled()
    expect(within(card).getByText(/kept as the reason, and learning uses it next time/)).toBeTruthy()
    setOutputStatus.mockResolvedValue({ ...OUTPUTS[1], status: 'dismissed' })
    fireEvent.click(within(card).getByRole('button', { name: 'Not worth fixing' }))
    await waitFor(() => expect(setOutputStatus).toHaveBeenCalledWith('dimagi', 2, 'dismissed', ''))
  })

  it('says why a session is not read, naming no one', async () => {
    setup()
    whyNotRead.mockResolvedValue({ session_id: 'x', learner: 'project-readers', eligible: false,
      reason: 'no_consent:someone', explanation: 'Someone in it has not agreed to canopy learning' })
    const form = await screen.findByRole('form', { name: 'Why is a session not read' })
    fireEvent.change(within(form).getByLabelText('Session'),
      { target: { value: 'https://canopy.dimagi.com/w/dimagi/sessions/0f8fad5b-d9cb-469f-a165-70867728950e' } })
    fireEvent.click(within(form).getByRole('button', { name: 'Look up' }))
    await waitFor(() => expect(whyNotRead).toHaveBeenCalledWith('dimagi', '0f8fad5b-d9cb-469f-a165-70867728950e',
      'project-readers'))
    expect(await screen.findByText(/may not read it: Someone in it has not agreed/)).toBeTruthy()
  })

  it('shows the live state: rollout, consent, sources, links to sessions, learners and runs', async () => {
    setup()
    const reads = await screen.findByRole('region', { name: 'Learning reads' })
    expect(within(reads).getByText('On')).toBeTruthy()
    expect(within(reads).getByText('set here')).toBeTruthy()
    expect(within(reads).queryByRole('combobox')).toBeNull()              // a member sees it, never changes it
    // Every read is pinned to the page's workspace.
    expect(getBrainState).toHaveBeenCalledWith('dimagi')
    await waitFor(() => expect(getBrainLinks).toHaveBeenCalledWith('dimagi', 0))
    expect(getBrainRuns).toHaveBeenCalledWith('dimagi', 0)
    const consent = screen.getByRole('region', { name: 'Consent' })
    expect(within(consent).getByText('12')).toBeTruthy()
    expect(within(consent).getAllByText('<3')).toHaveLength(3)             // a count under three is never shown
    expect(within(screen.getByRole('region', { name: 'Sources' })).getByText('sensitive 2')).toBeTruthy()
    const links = screen.getByRole('region', { name: 'Stored links' })
    await waitFor(() => expect(within(links).getByRole('link', { name: 'tender work' }).getAttribute('href'))
      .toBe('/w/dimagi/sessions/s1'))
    const runs = screen.getByRole('region', { name: 'Runs' })
    expect(await within(runs).findByText(/\+1 you do not read/)).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Setup and audit' }).getAttribute('aria-current')).toBe('page')
    expect(screen.queryByRole('button', { name: 'Run now' })).toBeNull()   // not this workspace's owner
    expect(screen.queryByRole('form', { name: 'Add a target' })).toBeNull()
    const aimed = screen.getByRole('region', { name: 'Targets' })
    expect(within(aimed).getByText('dimagi/supply')).toBeTruthy()            // everyone sees where learners run
    expect(within(aimed).getByText('(paused)', { exact: false })).toBeTruthy()
  })

  it('opens on what to do, best first, and makes no other read until a tab is chosen', async () => {
    setup(false, '/w/dimagi/brain')
    const findings = await screen.findByRole('region', { name: 'Findings' })
    expect(within(findings).getByRole('tab', { name: /Ready to hand off/ }).getAttribute('aria-selected')).toBe('true')
    expect(within(findings).getByText('The runner idles without a delegation')).toBeTruthy()
    expect(listBrainOutputs).toHaveBeenCalledWith('dimagi', 'live')
    expect(getBrainAutonomy).not.toHaveBeenCalled()
    expect(getBrainState).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('link', { name: 'Setup and audit' }))
    expect(await screen.findByRole('region', { name: 'Consent' })).toBeTruthy()
    fireEvent.click(screen.getByRole('link', { name: 'Findings' }))                             // and back
    expect(await screen.findByRole('region', { name: 'Findings' })).toBeTruthy()
  })

  it('says part by part whether Brain is getting better, and when it is too soon to say', async () => {
    setup(true)
    const card = within(await screen.findByRole('region', { name: 'Is Brain getting better?' }))
    const row = (name: string) => card.getByText(name).closest('tr')?.textContent
    expect(await card.findByText('Sessions with a problem')).toBeTruthy()
    expect(row('Sessions with a problem')).toMatch(/30%.*12 of 40.*60%.*24 of 40.*Better/)
    expect(row('Fixes that held')).toMatch(/50%.*4 of 8.*2 more happen less often than before.*None yet.*Too few to say/)
    expect(card.getByText(/Rounds before: 70%, 65%/)).toBeTruthy()
    expect(row('Improvements it caught')).toMatch(/33%.*3 of 9.*None yet.*Too few to say/)
    expect(row('Project ideas')).toMatch(/Week by week: 5, 9.*14.*1.*2.*11/)
    expect(card.getByText(/3 are still being checked/)).toBeTruthy()
  })

  it('says how learning went lately: what it read and used, what it fixed and which fixes did not hold', async () => {
    setup(false, '/w/dimagi/brain?tab=setup')
    const card = within(await screen.findByRole('region', { name: 'How it went lately' }))
    expect(await card.findByText(/58 runs read 1,040 sessions and raised 344 findings, in 10 hours \(80 minutes of it after reading\)/)).toBeTruthy()
    expect(card.getByText(/They used 1,200,000 tokens, not counting 3 runs no machine has reported\./)).toBeTruthy()
    expect(card.getByText(/240 findings marked fixed: 194 with a test, 0 with no link to a fix, 4 high stakes\./)).toBeTruthy()
    expect(card.getByText('1 earlier fix did not hold:')).toBeTruthy()
    expect(card.getByText(/Links left out \(fixed again\)/).textContent).toContain('Seen again on Tuesday.')
    fireEvent.change(card.getByLabelText('Over how long'), { target: { value: '168' } })
    await waitFor(() => expect(getBrainLately).toHaveBeenCalledWith('dimagi', 168))
  })

  it('says what learning may fix by itself, and the share of fixes that held that earned it', async () => {
    setup(false, '/w/dimagi/brain?tab=setup')
    expect(await screen.findByText(/9 of the last 13 fixes held\. Counting every fix at least 5 days old, 30 of 36 have held so far\. 1 open finding qualifies now, and 2 were started today\./)).toBeTruthy()
    expect(screen.getByText('Did not hold: 4 the fix was too weak.')).toBeTruthy()
    expect(screen.getByText('Held: 9 not seen again, never checked.')).toBeTruthy()
    const row = (name: string) => screen.getAllByRole('row').find((r) => r.textContent?.startsWith(name))?.textContent
    expect(row('Careful')).toContain('From the last 7 days, at least 50% sure, never one seen in a single session')
    expect(row('Bold')).toContain('75% or more hold, over 40 or more fixes')
    expect(row('Bold')).toContain('or 70% if seen in a single session')
    expect(row('Maximum (now)')).toContain('Any that has not faded, at least 25% sure, even if seen in a single session')
    expect(row('Stopped')).toContain('Nothing')
    expect(screen.getByText(/Maximum was chosen by Olive until .*2027\. After that it is back to Careful/)).toBeTruthy()
    expect(screen.queryByLabelText('Level')).toBeNull()
  })

  it('lets an owner choose how hard learning works, for how long, or go back to what its fixes earn', async () => {
    setup(true, '/w/dimagi/brain?tab=setup')
    fireEvent.change(await screen.findByLabelText('For how long'), { target: { value: '14' } })
    setBrainLevel.mockImplementation(async (ws: string) => ({ ...(await getBrainAutonomy(ws)), level: 'Careful', chosen: '', chosen_until: null }))
    fireEvent.change(screen.getByLabelText('Level'), { target: { value: '' } })
    await waitFor(() => expect(setBrainLevel).toHaveBeenCalledWith('dimagi', '', 14))
    await waitFor(() => expect(screen.queryByText(/Maximum was chosen/)).toBeNull())
  })

  it('keeps a shipped fix apart as watching until its problem has stayed away', async () => {
    serve([finding(9, { title: 'It idles', needs: 'watch', status: 'done', after: 'watching', status_at: ago(3) }),
      finding(10, { title: 'It stopped', needs: 'closed', status: 'done', after: 'quiet', status_at: ago(20) })])
    setup(false, '/w/dimagi/brain?tab=findings&group=watch')
    expect(await screen.findByText('It idles')).toBeTruthy()
    expect(screen.queryByText('It stopped')).toBeNull()
    fireEvent.click(screen.getByRole('tab', { name: /Closed/ }))
    expect(await screen.findByText('Stopped')).toBeTruthy()
  })

  it('shows on an open finding what was tried before', async () => {
    serve([{ ...OUTPUTS[0], tried: [{ kind: 'pr', url: 'https://github.com/acme/relay/pull/9' }] }, ...OUTPUTS.slice(1)])
    setup(false, '/w/dimagi/brain?tab=findings&group=start')
    const card = await openFinding('The runner idles without a delegation')
    expect(within(card).getByText('Fixed before by')).toBeTruthy()
    expect(within(card).getByRole('link', { name: 'Pull request acme/relay#9' })).toBeTruthy()
  })

  it('reads an opened finding as what is wrong, the fix, how to tell, and quoted evidence linked to its session', async () => {
    serve([{ ...OUTPUTS[0], may_set_status: false, tried: [
      { kind: 'pr', url: 'https://github.com/acme/relay/pull/12' }, { kind: 'task', url: '/w/dimagi/tasks/DIM-4' }] },
    ...OUTPUTS.slice(1)])
    setup(false, '/w/dimagi/brain?tab=findings&group=start')
    const card = await openFinding('The runner idles without a delegation')
    expect(within(card).getByText('surface the 409')).toBeTruthy()
    // What fixed it, as links: a pull request off-site, a task in the app.
    expect(within(card).getByRole('link', { name: 'Pull request acme/relay#12' }).getAttribute('href'))
      .toBe('https://github.com/acme/relay/pull/12')
    expect(within(card).getByRole('link', { name: 'Task DIM-4' }).getAttribute('href')).toBe('/w/dimagi/tasks/DIM-4')
    expect(within(card).getByText('Belongs in canopy · ada · turn')).toBeTruthy()
    expect(card.textContent).not.toContain('[object Object]')
    expect(card.textContent).not.toMatch(/fix_belongs|suggested_fix|not_checked/)
    // A quote is text, linked to the session its source is, when the viewer reads it; otherwise said plainly.
    expect(within(card).getByText('claim refused: no delegation')).toBeTruthy()
    const links = within(card).getAllByRole('link', { name: 'runner debugging' })
    expect(links[0].getAttribute('href')).toBe('/w/dimagi/sessions/s1')
    expect(within(card).getByText('a session you do not read')).toBeTruthy()
    expect(card.textContent).not.toMatch(/at message \d/)
    // Beyond two quotes, the rest are collapsed.
    expect(within(card).queryByText('third quote')).toBeNull()
    fireEvent.click(within(card).getByRole('button', { name: 'Show 2 more quotes' }))
    expect(within(card).getByText('fourth quote')).toBeTruthy()
    // The rest is behind one disclosure, in words: never a raw record.
    expect(within(card).getByText('How sure: proven')).toBeTruthy()
    expect(within(card).getByText('Merged from: An earlier duplicate')).toBeTruthy()
    expect(within(card).getByText('A session no longer counted: it only reviewed this')).toBeTruthy()
    expect(card.textContent).not.toMatch(/Key: canopy:x|Id: 8/)
    expect(within(card).getByText(/Found by system-learning in 3 sessions/)).toBeTruthy()
    expect(within(card).getByText('Not checked: whether it is fixed on main')).toBeTruthy()
    expect(within(card).getByText('Nested')).toBeTruthy()
    expect(within(card).getByText('X: 1')).toBeTruthy()
    expect(within(card).getByText('a, b')).toBeTruthy()
    expect(card.textContent).toContain('2 sessions you do not read')
    // Not one of its owners or admins: no buttons, and who decides.
    expect(within(card).queryByRole('button', { name: 'Not worth fixing' })).toBeNull()
    expect(within(card).getByText(/owners and admins decide/)).toBeTruthy()
  })

  it('puts each finding in the group for what it needs, and keeps one still open in view', async () => {
    serve([
      ...OUTPUTS,
      finding(5, { title: 'Nobody saw this lately', needs: 'wait', faded: true }),
      finding(6, { title: 'A merged duplicate', status: 'duplicate', needs: 'closed', merged_into: 1 }),
      finding(7, { title: 'This week on Supply', kind: 'update_draft', needs: 'read', may_request_fix: true }),
    ])
    setup(true, '/w/dimagi/brain?tab=findings')
    const findings = await screen.findByRole('region', { name: 'Findings' })
    const tab = (name: RegExp) => within(findings).getByRole('tab', { name })
    await waitFor(() => expect(tab(/Ready to hand off/).textContent).toContain('3'))
    fireEvent.click(tab(/Not sure yet/))
    expect(await within(findings).findByText(/moves up when it happens again/)).toBeTruthy()
    const card = within(findings).getByRole('listitem', { name: 'Nobody saw this lately' })
    fireEvent.click(within(card).getByRole('button', { name: /Nobody saw this lately/ }))
    setOutputStatus.mockResolvedValue(finding(5, { title: 'Nobody saw this lately', needs: 'start' }))
    fireEvent.click(within(card).getByRole('button', { name: 'Keep' }))
    await waitFor(() => expect(setOutputStatus).toHaveBeenCalledWith('dimagi', 5, 'open', ''))
    await waitFor(() => expect(tab(/Ready to hand off/).textContent).toContain('4'))
    expect(within(findings).getByText('Nobody saw this lately')).toBeTruthy()                  // still here to see
    // An update is read or talked about: nothing here fixes it.
    fireEvent.click(tab(/Updates/))
    const update = await within(findings).findByRole('listitem', { name: 'This week on Supply' })
    fireEvent.click(within(update).getByRole('button', { name: /This week on Supply/ }))
    expect(within(update).getByRole('button', { name: 'Mark as read' })).toBeTruthy()
    expect(within(update).queryByRole('button', { name: /fix/i })).toBeNull()
    // The closed ones are read only once asked for; a merged duplicate is never listed.
    expect(listBrainOutputs).not.toHaveBeenCalledWith('dimagi', 'closed')
    fireEvent.click(tab(/Closed/))
    expect(await within(findings).findByText('An old dismissed one')).toBeTruthy()
    expect(within(findings).queryByText('A merged duplicate')).toBeNull()
  })

  it('shows how sure to be today on the row, and what it was when learning saw it once opened', async () => {
    serve([finding(41, { title: 'Older', needs: 'wait', judgment: { confidence: 0.8 }, sure_now: 0.4 })])
    setup(true, '/w/dimagi/brain?tab=findings&group=wait')
    const card = await screen.findByRole('listitem', { name: 'Older' })
    expect(card.textContent).toMatch(/40% sure/)
    fireEvent.click(within(card).getByRole('button', { name: /Older/ }))
    expect(within(card).getByText(/80% sure when learning saw it, 40% now/)).toBeTruthy()
  })

  it('says that you opened a finding when you open it, and not for being in the list', async () => {
    recordOutputOpened.mockClear()
    serve([finding(43, { title: 'Seen or not', needs: 'start' })])
    setup(true, '/w/dimagi/brain?tab=findings&group=start')
    const card = await screen.findByRole('listitem', { name: 'Seen or not' })
    expect(recordOutputOpened).not.toHaveBeenCalled()
    fireEvent.click(within(card).getByRole('button', { name: /Seen or not/ }))
    await waitFor(() => expect(recordOutputOpened).toHaveBeenCalledWith('dimagi', 43))
  })

  it('shows a question older than its finding as out of date, and puts it to nobody', async () => {
    serve([finding(42, { title: 'The lists are ready', needs: 'wait', question_out_of_date: true,
      judgment: { route: 'owner', question: 'Hold the lists back?', confidence: 0.8 } })])
    setup(true, '/w/dimagi/brain?tab=findings&group=wait')
    const card = await screen.findByRole('listitem', { name: 'The lists are ready' })
    expect(within(card).getByRole('heading', { level: 3 }).textContent).toBe('The lists are ready')
    expect(within(card).getByText('Question out of date')).toBeTruthy()
    expect(within(card).queryByText('Needs your answer')).toBeNull()
    fireEvent.click(within(card).getByRole('button', { name: /The lists are ready/ }))
    expect(within(card).getByText(/Out of date: it was asked before/)).toBeTruthy()
  })

  it('says how a fix has held and how right learning has been', async () => {
    serve([finding(9, { title: 'It idles', needs: 'closed', status: 'done', after: 'watching',
      judgment: { confidence: 0.9 }, record: { held: 5, checked: 9 } })])
    setup(true, '/w/dimagi/brain?tab=findings&group=closed')
    const card = await screen.findByRole('listitem', { name: 'It idles' })
    expect(within(card).getByText('Fixed, watching')).toBeTruthy()
    fireEvent.click(within(card).getByRole('button', { name: /It idles/ }))
    expect(within(card).getByText(/right 5 of 9 times/)).toBeTruthy()
  })

  const PLAN = { agent: { slug: 'ada', name: 'Ada' }, label: 'Yes, ask Ada to do it', continues: false, question: 'Drop the old table?',
    agents: [{ slug: 'ada', name: 'Ada', workspace: 'dimagi' }, { slug: 'otto', name: 'Otto', workspace: 'connect' }],
    what_happens: 'Starts a conversation.', brief: 'Do it.', check: { label: 'Check if this was fixed', what_happens: '', brief: '' } }
  const QUESTION = finding(8, { title: 'The report is too big', needs: 'answer', may_request_fix: true,
    judgment: { route: 'owner', question: 'Drop the old table?', confidence: 0.7, stakes: 'high' },
    kind: 'risk', about: 'Supply', body: { summary: 'It stops at the size cap.' } })

  it('puts a question first, and sends a yes with the very question that was read and the person\'s own note', async () => {
    serve([QUESTION])
    getFixPlan.mockResolvedValue(PLAN)
    setup(true, '/w/dimagi/brain?tab=findings')
    const card = await screen.findByRole('listitem', { name: 'The report is too big' })
    expect(within(card).getByRole('heading', { level: 3 }).textContent).toBe('Drop the old table?')
    expect(within(card).getByText('Needs your answer')).toBeTruthy()
    expect(within(card).queryByRole('checkbox')).toBeNull()                                     // answered, never handed over blind
    fireEvent.click(within(card).getByRole('button', { name: /Drop the old table/ }))
    expect(within(card).getByText('It stops at the size cap.')).toBeTruthy()                    // a project's own words
    const yes = await enabled(await within(card).findByRole('button', { name: 'Yes, ask Ada to do it' }))
    expect(within(card).getAllByRole('button', { name: 'No, leave it as it is' })).toHaveLength(1)
    expect(within(card).queryByRole('button', { name: 'Not worth fixing' })).toBeNull()
    fireEvent.change(within(card).getByLabelText(/Your question, instruction or reason/), { target: { value: ' After Friday. ' } })
    askFix.mockResolvedValue({ output: { ...QUESTION, status: 'accepted', needs: 'working',
      fix_agent: { slug: 'ada', name: 'Ada' }, fix_session: '/w/dimagi/sessions/s9' }, session_id: 'x', session_url: '' })
    fireEvent.click(yes)
    await waitFor(() => expect(askFix).toHaveBeenCalledWith('dimagi', 8,
      { agent: 'ada', purpose: 'fix', answers: 'Drop the old table?', note: 'After Friday.' }))
    // It stays where it was, closed, with the way to the conversation on the row itself.
    expect((await within(card).findByRole('link', { name: 'Open the conversation' })).getAttribute('href')).toBe('/w/dimagi/sessions/s9')
    expect(within(card).getByText('Ada is fixing this.')).toBeTruthy()
    expect(within(card).getByRole('button', { name: /The report is too big/ }).getAttribute('aria-expanded')).toBe('false')
    expect(screen.queryByRole('button', { name: 'Undo' })).toBeNull()
  })

  it('takes one it dismisses off the list at once, goes to the next, and puts it back on Undo', async () => {
    serve(OUTPUTS.map((o) => ({ ...o, may_set_status: true })))
    setup(true, '/w/dimagi/brain')
    const card = await openFinding('The runner idles without a delegation')
    setOutputStatus.mockResolvedValueOnce({ ...OUTPUTS[0], status: 'dismissed', needs: 'closed' })
    fireEvent.click(await enabled(within(card).getByRole('button', { name: 'Not worth fixing' })))
    await waitFor(() => expect(screen.queryByRole('listitem', { name: 'The runner idles without a delegation' })).toBeNull())
    const next = within(screen.getByRole('listitem', { name: 'A high one seen long ago' })).getByRole('button')
    await waitFor(() => expect(document.activeElement).toBe(next))
    expect(next.getAttribute('aria-expanded')).toBe('false')                                    // a second click decides nothing
    expect(screen.getByText('Dismissed: The runner idles without a delegation')).toBeTruthy()
    setOutputStatus.mockResolvedValueOnce(OUTPUTS[0])
    fireEvent.click(screen.getByRole('button', { name: 'Undo' }))
    expect(await screen.findByRole('listitem', { name: 'The runner idles without a delegation' })).toBeTruthy()
    expect(setOutputStatus.mock.calls.map((c) => c[2])).toEqual(['dismissed', 'open'])
    expect(screen.queryByRole('button', { name: 'Undo' })).toBeNull()
  })

  it('shows the three things the order is made of on each row, and says when only the reading has a date', async () => {
    const day = 86_400_000
    const ago = (days: number) => new Date(Date.now() - days * day).toISOString()
    serve([
      finding(31, { title: 'Dated', needs: 'start', impact: 'high', judgment: { confidence: 0.8 }, happened_at: ago(3), rank: 2 }),
      finding(32, { title: 'Undated', needs: 'start', impact: 'low', judgment: {}, happened_at: null, last_seen_at: ago(5), rank: 1 }),
      finding(33, { title: 'Newest', needs: 'start', impact: 'low', judgment: { confidence: 0.5 }, happened_at: ago(1), rank: 0.5 }),
    ])
    setup(false, '/w/dimagi/brain')
    const dated = await screen.findByRole('listitem', { name: 'Dated' })
    expect(dated.textContent).toMatch(/High impact · 80% sure · 3 days ago/)                    // the line a phone shows
    expect(dated.textContent).toMatch(/Impact: High/)
    const undated = screen.getByRole('listitem', { name: 'Undated' })
    expect(undated.textContent).toMatch(/Not rated/)
    expect(undated.textContent).toMatch(/read 5 days ago/)
    const titles = () => screen.getAllByRole('heading', { level: 3 }).map((h) => h.textContent)
    expect(titles()).toEqual(['Dated', 'Undated', 'Newest'])
    fireEvent.change(screen.getByLabelText('Sort'), { target: { value: 'newest' } })
    expect(titles()).toEqual(['Newest', 'Dated', 'Undated'])
    expect(screen.getByTestId('filters-toggle').textContent).toContain('· 1')
    fireEvent.click(screen.getByText('Clear'))
    expect(titles()[0]).toBe('Dated')
  })

  it('talks about a finding without starting a fix, and opens the conversation', async () => {
    serve([{ ...OUTPUTS[0], may_request_fix: true }, ...OUTPUTS.slice(1)])
    getFixPlan.mockResolvedValue({ ...PLAN, question: '', label: 'Ask Ada to fix this',
      talk: { label: 'Talk to Ada', what_happens: 'Ada answers you and starts nothing until you ask.', brief: 'Talk.' } })
    askFix.mockResolvedValue(partial({ output: { ...OUTPUTS[0], fix_session: '/w/dimagi/sessions/t1' } }))
    setup(true, '/w/dimagi/brain?tab=findings&group=start')
    const card = await openFinding('The runner idles without a delegation')
    const talk = await enabled(await within(card).findByRole('button', { name: 'Talk to Ada' }))
    fireEvent.change(within(card).getByLabelText(/Your question/), { target: { value: 'Is this still true?' } })
    fireEvent.click(talk)
    await waitFor(() => expect(askFix).toHaveBeenCalledWith('dimagi', 1,
      { agent: 'ada', purpose: 'talk', answers: '', note: 'Is this still true?' }))
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Findings' })).toBeNull())   // it went to the conversation
  })

  it('keeps what was written as the reason when one is turned down, and shows a reason given before', async () => {
    serve([{ ...OUTPUTS[0], may_set_status: true, status_why: 'Only on Mondays.' }, ...OUTPUTS.slice(1)])
    setup(true, '/w/dimagi/brain?tab=findings&group=start')
    const card = await openFinding('The runner idles without a delegation')
    expect(within(card).getByText('Only on Mondays.')).toBeTruthy()
    fireEvent.change(within(card).getByLabelText(/Your question/), { target: { value: ' Fast enough already. ' } })
    setOutputStatus.mockResolvedValue({ ...OUTPUTS[0], status: 'dismissed', needs: 'closed' })
    fireEvent.click(within(card).getByRole('button', { name: 'Not worth fixing' }))
    await waitFor(() => expect(setOutputStatus).toHaveBeenCalledWith('dimagi', 1, 'dismissed', 'Fast enough already.'))
  })

  it('shows on a done finding the reason that stood before it was fixed, and not while it is open', async () => {
    const reason_before = 'Yes, on the big boards only.'
    serve([{ ...OUTPUTS[0], reason_before }, { ...OUTPUTS[0], id: 90, title: 'A fixed one', status: 'done', needs: 'closed', reason_before }])
    setup(true, '/w/dimagi/brain?tab=findings&group=start')
    expect(within(await openFinding('The runner idles without a delegation')).queryByText('Yes, on the big boards only.')).toBeNull()
    cleanup()
    setup(true, '/w/dimagi/brain?tab=findings&group=closed')
    expect(within(await openFinding('A fixed one')).getByText('Yes, on the big boards only.')).toBeTruthy()
  })

  it('shows on a finding set back why an earlier fix did not hold, and not once it is fixed again', async () => {
    const reopened_why = 'The plain case still failed on Tuesday.'
    serve([{ ...OUTPUTS[0], reopened_why }, { ...OUTPUTS[0], id: 90, title: 'A fixed one', status: 'done', needs: 'closed', reopened_why }])
    setup(true, '/w/dimagi/brain?tab=findings&group=start')
    expect(within(await openFinding('The runner idles without a delegation')).getByText(reopened_why)).toBeTruthy()
    cleanup()
    setup(true, '/w/dimagi/brain?tab=findings&group=closed')
    expect(within(await openFinding('A fixed one')).queryByText(reopened_why)).toBeNull()
  })

  it('closes a question on no, and starts nothing', async () => {
    serve([QUESTION])
    getFixPlan.mockResolvedValue(PLAN)
    setup(true, '/w/dimagi/brain?tab=findings')
    const card = await openFinding('The report is too big')
    setOutputStatus.mockResolvedValue({ ...QUESTION, status: 'dismissed', needs: 'closed' })
    fireEvent.click(await enabled(await within(card).findByRole('button', { name: 'No, leave it as it is' })))
    await waitFor(() => expect(setOutputStatus).toHaveBeenCalledWith('dimagi', 8, 'dismissed', ''))
    expect(askFix).not.toHaveBeenCalled()
  })

  it('hands several over together after asking, and says which one could not be', async () => {
    serve(OUTPUTS.map((o) => ({ ...o, may_request_fix: true })))
    getFixPlan.mockResolvedValue({ ...PLAN, question: '' })
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    setup(true, '/w/dimagi/brain?tab=findings&group=start')
    fireEvent.click(await screen.findByLabelText('Choose: A high one seen long ago'))
    fireEvent.click(screen.getByLabelText('Choose: A medium one seen lately'))
    fireEvent.click(await enabled(await screen.findByRole('button', { name: 'Hand over 2' })))
    expect(askFix).not.toHaveBeenCalled()                                                      // nothing until they say yes
    confirm.mockReturnValue(true)
    askFix.mockImplementation(async (_ws: string, id: number) => {
      if (id === 2) throw new Error('its machine is off')
      return partial({ output: { ...OUTPUTS[2], status: 'accepted', needs: 'working' } })
    })
    fireEvent.change(screen.getByLabelText('Agent to hand them to'), { target: { value: 'otto' } })
    fireEvent.click(screen.getByRole('button', { name: 'Hand over 2' }))
    expect(await screen.findByText('1 handed over. Not handed over: A medium one seen lately: its machine is off')).toBeTruthy()
    expect(askFix.mock.calls.map((c) => [c[1], c[2]])).toEqual([[3, { agent: 'otto' }], [2, { agent: 'otto' }]])
  })

  it('orders a group by rank, shows its top ten, and narrows it with counted filters and a search', async () => {
    const many = Array.from({ length: 12 }, (_, i) => finding(20 + i, { title: `Low ${i}`, rank: 0.1, about: 'Supply', body: {} }))
    serve([...many, ...OUTPUTS])
    setup(false, '/w/dimagi/brain?tab=findings&group=start')
    const findings = await screen.findByRole('region', { name: 'Findings' })
    await within(findings).findByText('The runner idles without a delegation')
    const titles = () => within(findings).getAllByRole('heading', { level: 3 }).map((h) => h.textContent)
    expect(titles()).toHaveLength(10)
    expect(titles().slice(0, 3)).toEqual(['The runner idles without a delegation', 'A high one seen long ago', 'A medium one seen lately'])
    fireEvent.click(within(findings).getByRole('button', { name: 'Show all 15' }))
    expect(titles()).toHaveLength(15)
    const about = within(findings).getByLabelText('About')
    expect(within(about).getByRole('option', { name: 'Supply (12)' })).toBeTruthy()
    fireEvent.change(about, { target: { value: 'Canopy itself' } })
    expect(titles()).toHaveLength(3)
    const impact = within(findings).getByLabelText('Impact')
    expect(within(impact).getByRole('option', { name: 'High (2)' })).toBeTruthy()            // counted under the other filters
    fireEvent.change(within(findings).getByLabelText('Fix belongs in'), { target: { value: 'canopy-web' } })
    expect(titles()).toEqual(['A high one seen long ago', 'A medium one seen lately'])
    fireEvent.change(within(findings).getByLabelText('Search findings'), { target: { value: 'long ago' } })
    expect(titles()).toEqual(['A high one seen long ago'])
  })

  it('lets its owners and admins run a target now, add one and take one away', async () => {
    setup(true)
    addTarget.mockResolvedValue(partial({}))
    removeTarget.mockResolvedValue(undefined)
    const aimed = await screen.findByRole('region', { name: 'Targets' })
    const buttons = within(aimed).getAllByRole('button', { name: 'Run now' })
    expect(buttons).toHaveLength(2)
    fireEvent.click(buttons[0])
    await waitFor(() => expect(runTargetNow).toHaveBeenCalledWith('dimagi', 7))
    expect(await within(aimed).findByText('Run 4 started')).toBeTruthy()
    await waitFor(() => expect(getBrainRuns).toHaveBeenCalledTimes(2))    // the runs list reads again
    const form = within(aimed).getByRole('form', { name: 'Add a target' })
    fireEvent.change(within(form).getByLabelText('Project'), { target: { value: 'supply' } })
    fireEvent.change(within(form).getByLabelText('Learning group'), { target: { value: 'labs' } })
    fireEvent.click(within(form).getByRole('button', { name: 'Add target' }))
    await waitFor(() => expect(addTarget).toHaveBeenCalledWith('dimagi', {
      learner: 'system-learning', workspace: 'dimagi', project: 'supply', cron: '0 6 * * *', timezone: 'UTC', operator: '',
      group: 'labs', about_agent: '', about_person: '',
    }))
    fireEvent.click(await enabled(within(aimed).getAllByRole('button', { name: 'Remove' })[1]))
    await waitFor(() => expect(removeTarget).toHaveBeenCalledWith('dimagi', 8))
  })

  it('makes and deletes a learning group', async () => {
    setup(true)
    createLearningGroup.mockResolvedValue(partial({}))
    deleteLearningGroup.mockResolvedValue(undefined)
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    const box = await screen.findByRole('region', { name: 'Learning groups' })
    expect(await within(box).findByText('KC, MBW')).toBeTruthy()
    const form = within(box).getByRole('form', { name: 'Make a learning group' })
    fireEvent.change(within(form).getByLabelText('Group name'), { target: { value: 'Labs' } })
    fireEvent.change(within(form).getByLabelText('Projects in the group'), { target: { value: 'kc, mbw' } })
    fireEvent.click(within(form).getByRole('button', { name: 'Make group' }))
    await waitFor(() => expect(createLearningGroup).toHaveBeenCalledWith('dimagi', {
      name: 'Labs', about: '', handle: '', projects: ['kc', 'mbw'],
    }))
    await waitFor(() => expect(listLearningGroups).toHaveBeenCalledTimes(2))
    fireEvent.click(await enabled(within(box).getByRole('button', { name: 'Delete KC and MBW' })))
    await waitFor(() => expect(deleteLearningGroup).toHaveBeenCalledWith('dimagi', 'kc-and-mbw'))
  })

  it('lists what a removal could not undo to those who may act on it, and acknowledges it', async () => {
    setup(true)
    acknowledgeFlag.mockResolvedValue(undefined)
    const flags = await screen.findByRole('region', { name: 'Could not be undone' })
    expect(within(flags).getByRole('link', { name: 'https://github.com/dimagi-internal/canopy/pull/77' })).toBeTruthy()
    expect(within(flags).getByText('Pull request')).toBeTruthy()
    fireEvent.click(within(flags).getByRole('button', { name: 'Acknowledge' }))
    await waitFor(() => expect(acknowledgeFlag).toHaveBeenCalledWith('dimagi', 5))
  })

  it('shows no such section when there is nothing to acknowledge', async () => {
    setup()
    await screen.findByRole('region', { name: 'Learners' })
    expect(screen.queryByRole('region', { name: 'Could not be undone' })).toBeNull()
  })

  it('shows the learners: built in and per person take no target', async () => {
    setup(true)
    const learners = await screen.findByRole('region', { name: 'Learners' })
    expect(within(learners).getByText('per person')).toBeTruthy()
    expect(within(learners).getByText('built in')).toBeTruthy()           // the project readers never run
    expect(within(learners).queryByRole('button', { name: 'Run now' })).toBeNull()
  })

  it('shows why a run cannot start, in the server\'s words', async () => {
    setup(true)
    runTargetNow.mockRejectedValue(new Error('learning reads are off in dimagi and the workspaces below it'))
    const aimed = await screen.findByRole('region', { name: 'Targets' })
    fireEvent.click(within(aimed).getAllByRole('button', { name: 'Run now' })[0])
    expect(await within(aimed).findByText(/learning reads are off in dimagi/)).toBeTruthy()
  })

  it('lets its owners and admins change learning reads, and lists every change', async () => {
    setup(true)
    setLearningReads.mockResolvedValue(partial({}))
    const reads = await screen.findByRole('region', { name: 'Learning reads' })
    expect(within(reads).getByText('jj@dimagi.com')).toBeTruthy()
    expect(within(reads).getByText('inherit → on')).toBeTruthy()
    const save = within(reads).getByRole('button', { name: 'Save' }) as HTMLButtonElement
    expect(save.disabled).toBe(true)                                     // nothing changed yet
    fireEvent.change(within(reads).getByLabelText('Learning reads in dimagi'), { target: { value: 'inherit' } })
    fireEvent.click(save)
    await waitFor(() => expect(setLearningReads).toHaveBeenCalledWith('dimagi', null))
    await waitFor(() => expect(getBrainState).toHaveBeenCalledTimes(2))   // the page reads again
  })

  it('configures a learner its owners and admins may configure, and only that one', async () => {
    setup(true)
    configureLearner.mockResolvedValue(partial({}))
    const learners = await screen.findByRole('region', { name: 'Learners' })
    const configure = within(learners).getAllByRole('button', { name: 'Configure' })
    expect(configure).toHaveLength(1)                                     // only system-learning is configurable here
    fireEvent.click(configure[0])
    const form = within(learners).getByRole('form', { name: 'Configure system-learning' })
    fireEvent.change(within(form).getByLabelText('Entry command'), { target: { value: '/canopy:brain-learn' } })
    fireEvent.change(within(form).getByLabelText('Operator agents'), { target: { value: 'ada, trellis' } })
    fireEvent.click(within(form).getByRole('button', { name: 'Save' }))
    // Only what changed: enabled stays as it was, so it is not sent (another organisation's operators would refuse it).
    await waitFor(() => expect(configureLearner).toHaveBeenCalledWith('dimagi', 'system-learning', {
      operators: ['ada', 'trellis'], entry: '/canopy:brain-learn',
    }))
  })

  it('keeps the runs a person loaded when an open run is polled, and reads the setup again when it ends', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      let state = 'open'
      setup(true)
      getBrainRuns.mockImplementation(async (_ws, before) => before
        ? partial({ runs: [{ ...RUN, id: 1, learner: 'older-run' }], next_before: 1, done: true })
        : partial({ runs: [{ ...RUN, id: 3, state }], next_before: 3, done: false }))
      fireEvent.click(await screen.findByRole('button', { name: /Load more runs/ }))
      expect(await screen.findByText(/older-run/)).toBeTruthy()
      const [states, cards] = [getBrainState.mock.calls.length, getBrainScorecard.mock.calls.length]
      state = 'done'
      await act(async () => { await vi.advanceTimersByTimeAsync(15_000) })
      expect(screen.getByText(/older-run/)).toBeTruthy()
      await waitFor(() => expect(getBrainState.mock.calls.length).toBeGreaterThan(states))
      expect(getBrainScorecard.mock.calls.length).toBeGreaterThan(cards)
    } finally {
      vi.useRealTimers()
    }
  })

  it('keeps the setup on screen when reading it again fails', async () => {
    setup(true)
    const button = (await screen.findAllByRole('button', { name: 'Run now' }))[0]
    getBrainState.mockRejectedValue(new Error('canopy is restarting'))
    fireEvent.click(button)
    expect(await screen.findByText('canopy is restarting')).toBeTruthy()
    expect(screen.getByRole('region', { name: 'Targets' })).toBeTruthy()
  })

  it('opens the finding a link names in the group it is in, however old it is', async () => {
    getBrainOutput.mockResolvedValue(OUTPUTS[3])
    setup(false, '/w/dimagi/brain?tab=findings&finding=4')
    const card = await screen.findByRole('listitem', { name: 'An old dismissed one' })
    expect(getBrainOutput).toHaveBeenCalledWith('dimagi', 4)
    expect(within(card).getByRole('button', { name: /An old dismissed one/ }).getAttribute('aria-expanded')).toBe('true')
    expect(screen.getByRole('tab', { name: /Closed/ }).getAttribute('aria-selected')).toBe('true')
  })

  it('says so when a link names a finding that cannot be read', async () => {
    setup(false, '/w/dimagi/brain?tab=findings&finding=999')
    expect(await screen.findByText(/The finding this link names is not one you can see here/)).toBeTruthy()
  })
})
