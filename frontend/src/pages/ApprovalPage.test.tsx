// @vitest-environment jsdom
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'
import { afterEach, describe, expect, it, vi } from 'vitest'

const get = vi.fn<typeof ApprovalsApi.getApproval>()
const decide = vi.fn<typeof ApprovalsApi.decideApproval>()
const withPasskey = vi.fn<typeof ApprovalsApi.approveWithPasskey>()
vi.mock(import('@/api/approvals'), () => ({
  getApproval: (...a) => get(...a),
  decideApproval: (...a) => decide(...a),
  approveWithPasskey: (...a) => withPasskey(...a),
}))
vi.mock('@/components/approvals/AwsSealedApprove', () => ({
  AwsSealedApprove: ({ step, renew }: { step: { agent: string; request: number }; renew?: boolean }) => (
    <div data-testid="aws-sealed-approve">{`${step.agent}:${step.request}:${renew ? 'renew' : 'approve'}`}</div>
  ),
}))
vi.mock('@/components/approvals/CredentialChangeApprove', () => ({
  CredentialChangeApprove: ({ step }: { step: { agent: string; request: number } }) => (
    <div data-testid="credential-change-approve">{`${step.agent}:${step.request}`}</div>
  ),
}))
vi.mock('@/components/approvals/FleetNewKeyApprove', () => ({
  FleetNewKeyApprove: ({ step }: { step: { fleet: string; charters: string[] } }) => (
    <div data-testid="fleet-new-key-approve">{`${step.fleet}:${step.charters.join('+')}`}</div>
  ),
}))
const here = { passkeys: true }
const opened = vi.fn()
vi.mock('@/auth/passkeyHere', () => ({
  PASSKEY_IN_BROWSER: 'Passkeys work in your browser, not in this app.',
  passkeysWorkHere: () => here.passkeys,
  openInBrowser: (t: string) => opened(t),
  useWhileAway: () => undefined,
}))

import { ApprovalPage } from './ApprovalPage'
import type * as ApprovalsApi from '@/api/approvals'
import type { ApprovalCard } from '@/api/approvals'
import { fmtDateTime } from '@/lib/format'
import { partial } from '@/testing/partial'

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  here.passkeys = true
})

const CARD = partial<ApprovalCard>({
  id: 7, key: 'APR-7', kind: 'workspace.member.add', kind_label: 'Add someone to a workspace',
  needs: 'an admin or owner of the workspace', title: 'Add wouter@dimagi.com to Connect as editor',
  summary: 'wouter@dimagi.com would become editor of Connect (connect).', status: 'pending', workspace: 'connect',
  url: '/w/connect/approvals/7', page_url: 'https://canopy.example/w/connect/approvals/7', step_up: false,
  requested_by: 'Trellis', session_url: '', reason: 'He asked in #canopy-support',
  evidence: [{ quote: 'can you add me to connect?', who: 'Wouter', source_url: 'https://slack.example/p1' }],
  plan: ['wouter@dimagi.com becomes editor of Connect', 'If they already have an account they are added now'],
  if_declined: 'Nothing happens. The request is closed.', source_url: '', created_at: '2026-10-30T10:00:00Z',
  expires_at: null, sent_to: ['Jonathan Jackson (push, slack)'], decided: null, outcome: 'Waiting for a decision.',
  result: {}, error: '', can_decide: true, choices: [], history: [{ kind: 'created', by: '', at: '2026-10-30T10:00:00Z' }],
})

function open(path = '/w/connect/approvals/7', route = '/w/:workspace/approvals/:approvalId') {
  return renderWithRouter(<ApprovalPage />, { at: path, path: route })
}

describe('ApprovalPage', () => {
  it('says first that it replaces one already approved, by whom and when', async () => {
    const earlier = {
      url: '/w/connect/approvals/6', status: 'done' as const, names: ['SIGNING_KEY'], at: '2026-12-26T22:16:00Z',
      by: 'Sam', by_you: true,
    }
    get.mockResolvedValue({ ...CARD, replaces: earlier })
    open()
    const note = await screen.findByTestId('approval-replaces')
    expect(note.textContent).toContain(`Replaces the one you approved on ${fmtDateTime(earlier.at)}: SIGNING_KEY.`)
    expect(note.textContent).toContain('That approval does not cover this one.')
    expect(note.compareDocumentPosition(screen.getByRole('heading', { level: 1 })))
      .toBe(Node.DOCUMENT_POSITION_FOLLOWING)
    expect(note.querySelector('a')?.getAttribute('href')).toBe('/w/connect/approvals/6')
    cleanup()
    get.mockResolvedValue({ ...CARD, replaces: { ...earlier, by_you: false, status: 'failed' } })
    open()
    expect((await screen.findByTestId('approval-replaces')).textContent).toContain('the one Sam approved')
    expect(screen.getByTestId('approval-replaces').textContent).toContain('which could not be done')
    cleanup()
    get.mockResolvedValue({ ...CARD, replaces: { ...earlier, by: '', by_you: false, status: 'pending' } })
    open()
    expect((await screen.findByTestId('approval-replaces')).textContent).toContain('which is still waiting')
  })

  it('leads with what approving will do, and keeps the requester words apart and labelled as theirs', async () => {
    get.mockResolvedValue(CARD)
    open()
    expect(await screen.findByText('Add wouter@dimagi.com to Connect as editor')).toBeTruthy()
    expect(screen.getByTestId('approval-kind').textContent).toContain('Add someone to a workspace')
    expect(screen.getByTestId('approval-plan').textContent).toContain('wouter@dimagi.com becomes editor of Connect')
    expect(screen.getByTestId('approval-if-decline').textContent).toContain('Nothing happens')
    const theirs = screen.getByTestId('approval-theirs')
    expect(theirs.textContent).toContain('own words')
    expect(theirs.textContent).toContain('He asked in #canopy-support')
    expect(theirs.textContent).toContain('can you add me to connect?')
    expect(screen.getByTestId('approval-plan').textContent).not.toContain('He asked in')
  })

  /** Whether `a` comes before `b` on the page. */
  const before = (a: HTMLElement, b: HTMLElement) =>
    Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING)

  it('act-as-you: what is asked and the buttons come first, the standard explanation last', async () => {
    get.mockResolvedValue({
      ...CARD, kind: 'agent.act_as', step_up: true, summary: 'Ada asks to use canopy as you (read-only) for 30 minutes.',
      choices: [{ value: 'read', label: 'Allow read-only (30 min)' }],
    })
    open('/approvals/7', '/approvals/:approvalId')
    const allow = await screen.findByTestId('approval-choose-read')
    expect(before(screen.getByTestId('approval-summary'), allow)).toBe(true)
    expect(screen.getByTestId('approval-summary').textContent).toContain('read-only')
    expect(before(screen.getByTestId('approval-theirs'), allow)).toBe(true)
    expect(before(allow, screen.getByTestId('approval-plan'))).toBe(true)
    expect(before(allow, screen.getByTestId('approval-if-decline'))).toBe(true)
  })

  it('a note to pass on is shown whole, as plain text and as the agent’s words, above a passkey approval', async () => {
    const words = `<b>free</b> [a](https://x.example)\n${'y'.repeat(900)}`
    get.mockResolvedValue({
      ...CARD, kind: 'agent.own_chat_note', step_up: true, reason: '', requested_by: 'Hal',
      evidence: [{ quote: words, who: 'Hal, in the chat it comes from', source_url: '' }],
    })
    open('/approvals/7', '/approvals/:approvalId')
    const theirs = await screen.findByTestId('approval-theirs')
    expect(theirs.textContent).toContain('In Hal’s own words')
    expect(theirs.textContent).toContain(words)
    expect(theirs.querySelector('b, a')).toBeNull()
    expect(before(theirs, screen.getByTestId('approval-approve'))).toBe(true)
    expect(screen.getByTestId('approval-approve').textContent).toBe('Approve with your passkey')
  })

  it('any other kind keeps what approving does above the buttons, and only the standard text below', async () => {
    get.mockResolvedValue(CARD)
    open()
    const approve = await screen.findByTestId('approval-approve')
    expect(before(screen.getByTestId('approval-plan'), approve)).toBe(true)
    expect(before(approve, screen.getByTestId('approval-if-decline'))).toBe(true)
  })

  it('links to the session asking, when there is one this person may open', async () => {
    get.mockResolvedValue({ ...CARD, session_url: '/w/connect/sessions/s1' })
    open()
    expect((await screen.findByRole('link', { name: 'Open the session' })).getAttribute('href')).toBe('/w/connect/sessions/s1')
    cleanup()
    get.mockResolvedValue(CARD)
    open()
    await screen.findByTestId('approval-approve')
    expect(screen.queryByTestId('approval-session')).toBeNull()
  })

  it("links this Canopy's own address in a plan, and never one a submitter wrote", async () => {
    const review = `${window.location.origin}/w/connect/apps/personal/review/9`
    get.mockResolvedValue({
      ...CARD,
      plan: ['Says it sends: text to https://evil.example/page', `Read the code and the changes: ${review}`],
    })
    open()
    const plan = await screen.findByTestId('approval-plan')
    expect(plan.textContent).toContain('https://evil.example/page')
    expect(screen.queryByRole('link', { name: 'https://evil.example/page' })).toBeNull()
    expect(screen.getByRole('link', { name: review }).getAttribute('href')).toBe(review)
  })

  it('says a passkey kind needs the passkey to approve and not to decline', async () => {
    get.mockResolvedValue({ ...CARD, step_up: true })
    open()
    expect((await screen.findByTestId('approval-approve')).textContent).toBe('Approve with your passkey')
    expect(screen.getByTestId('approval-passkey').textContent).toContain('needs your passkey')
    expect(screen.getByTestId('approval-decline').textContent).toBe('Decline')
  })

  it('offers a plain Approve for a kind that needs no passkey', async () => {
    get.mockResolvedValue(CARD)
    open()
    expect((await screen.findByTestId('approval-approve')).textContent).toBe('Approve')
    expect(screen.queryByTestId('approval-passkey')).toBeNull()
  })

  it('approves with a note, then shows the outcome and the history', async () => {
    get.mockResolvedValue(CARD)
    decide.mockResolvedValue({ ...CARD, status: 'done', can_decide: false, outcome: 'Approved by Ada via the web and done.',
      decided: { by: 'Ada', via: 'web', at: null, comment: 'ok' },
      history: [{ kind: 'created', by: '', at: '' }, { kind: 'approved', by: 'Ada', at: '' }, { kind: 'executed', by: 'Ada', at: '' }] })
    open()
    fireEvent.change(await screen.findByLabelText('A note'), { target: { value: 'ok' } })
    fireEvent.click(screen.getByTestId('approval-approve'))
    await waitFor(() => expect(screen.getByTestId('approval-outcome').textContent).toContain('Approved and done'))
    expect(decide).toHaveBeenCalledWith(7, 'approve', 'ok')
    expect(screen.getByTestId('approval-history').textContent).toContain('executed')
    expect(screen.queryByTestId('approval-approve')).toBeNull()
  })

  it('a person without the authority can read it but not decide, and is told what it needs', async () => {
    get.mockResolvedValue({ ...CARD, can_decide: false })
    open()
    expect((await screen.findByTestId('approval-cannot')).textContent).toContain('an admin or owner of the workspace')
    expect((screen.getByTestId('approval-approve') as HTMLButtonElement).disabled).toBe(true)
  })

  it('someone named as the asker is told that is why, not that it needs the role they have', async () => {
    get.mockResolvedValue({ ...CARD, can_decide: false, why_not: 'it names you as the person who asked' })
    open()
    const said = (await screen.findByTestId('approval-cannot')).textContent
    expect(said).toContain('it names you as the person who asked')
    expect(said).not.toContain('an admin or owner')
  })

  it('an email link only pre-selects: it asks for one more tap and decides nothing', async () => {
    get.mockResolvedValue(CARD)
    open('/w/connect/approvals/7?do=decline')
    expect((await screen.findByTestId('approval-confirm')).textContent).toContain('decline')
    expect(decide).not.toHaveBeenCalled()
  })

  it('a failed approval shows the reason, and a lost race shows who decided first', async () => {
    get.mockResolvedValueOnce(CARD).mockResolvedValue({ ...CARD, status: 'declined', can_decide: false,
      outcome: 'Declined by Bo via Slack.', decided: { by: 'Bo', via: 'slack', at: null, comment: '' } })
    decide.mockRejectedValue(new Error('Already decided. Declined by Bo via Slack.'))
    open()
    fireEvent.click(await screen.findByTestId('approval-approve'))
    await waitFor(() => expect(screen.getByTestId('approval-outcome').textContent).toContain('Declined'))
    expect(screen.getByTestId('approval-outcome').textContent).toContain('Already decided')
  })

  it('approves a passkey kind with a touch made for this request, and declines it without one', async () => {
    get.mockResolvedValue({ ...CARD, step_up: true })
    withPasskey.mockResolvedValue({ ...CARD, step_up: true, status: 'done', can_decide: false,
      outcome: 'Approved by you.', history: [{ kind: 'executed', by: 'you', at: '' }] })
    open()
    fireEvent.click(await screen.findByTestId('approval-approve'))
    await waitFor(() => expect(screen.getByTestId('approval-outcome').textContent).toContain('Approved and done'))
    expect(withPasskey).toHaveBeenCalledWith(7, '', '')
    expect(decide).not.toHaveBeenCalled()
  })

  it('declines a passkey kind with no passkey', async () => {
    get.mockResolvedValue({ ...CARD, step_up: true })
    decide.mockResolvedValue({ ...CARD, step_up: true, status: 'declined', can_decide: false })
    open()
    fireEvent.click(await screen.findByTestId('approval-decline'))
    await waitFor(() => expect(decide).toHaveBeenCalledWith(7, 'decline', ''))
    expect(withPasskey).not.toHaveBeenCalled()
  })

  it('in the Runner app, where no passkey works, sends a passkey kind to the browser to approve', async () => {
    here.passkeys = false
    get.mockResolvedValue({ ...CARD, step_up: true })
    open()
    fireEvent.click(await screen.findByTestId('approval-approve'))
    expect(opened).toHaveBeenCalledWith('/w/connect/approvals/7')
    expect(screen.getByTestId('approval-in-browser').textContent).toContain('Waiting for you to approve')
    expect(withPasskey).not.toHaveBeenCalled()
    expect(decide).not.toHaveBeenCalled()
  })

  it('offers a personal kind\'s choices, read-only first, and approves the one picked with a passkey', async () => {
    const choices = [
      { value: 'read', label: 'Allow read-only (30 min)' },
      { value: 'write', label: 'Allow read + write (30 min)' },
    ]
    get.mockResolvedValue({ ...CARD, kind: 'agent.act_as', step_up: true, choices, url: '/approvals/7' })
    withPasskey.mockResolvedValue({ ...CARD, status: 'done', can_decide: false, choices: [] })
    open('/approvals/7', '/approvals/:approvalId')
    expect((await screen.findByTestId('approval-choose-read')).textContent).toBe('Allow read-only (30 min)')
    expect(screen.queryByTestId('approval-approve')).toBeNull()
    fireEvent.click(screen.getByTestId('approval-choose-write'))
    await waitFor(() => expect(withPasskey).toHaveBeenCalledWith(7, '', 'write'))
  })

  it('a sealed AWS grant is approved by the browser making its keys, and can make new ones once done', async () => {
    const step = { name: 'aws.sealed_session', agent: 'ace', request: 5 }
    get.mockResolvedValue({ ...CARD, kind: 'agent.aws_role', step_up: true, client_step: step })
    open()
    expect((await screen.findByTestId('aws-sealed-approve')).textContent).toBe('ace:5:approve')
    expect(screen.queryByTestId('approval-approve')).toBeNull()
    expect(screen.getByTestId('approval-decline')).toBeTruthy()
    cleanup()
    get.mockResolvedValue({ ...CARD, kind: 'agent.aws_role', step_up: true, client_step: step, status: 'done',
                            can_decide: false })
    open()
    expect((await screen.findByTestId('aws-sealed-approve')).textContent).toBe('ace:5:renew')
  })

  it("renders an agent's vault change as named keys, values hidden, approved with a passkey", async () => {
    get.mockResolvedValue({
      ...CARD, kind: 'agent.credential_change', kind_label: "Change values in an agent's vault", step_up: true,
      needs: "someone who manages the agent's vault (its admin and an owner or admin of its vault), with a passkey confirmation",
      title: "Change ACE's vault: set ACE_CONNECT_APK_VERSION, NEW_KEY; delete OLD_TOKEN",
      plan: ['The agent ACE (dimagi) gets these changes in its own vault:',
        'ACE_CONNECT_APK_VERSION: changed; set to "2.65.0" (filed as non-secret configuration, so shown)',
        'NEW_KEY: new; value hidden: 24 characters, fingerprint 7fb106e74747',
        'OLD_TOKEN: deleted; its stored value is removed'],
      requested_by: 'ACE', reason: 'CommCare moved to a newer pinned APK',
    })
    open()
    const plan = await screen.findByTestId('approval-plan')
    expect(plan.textContent).toContain('NEW_KEY: new; value hidden: 24 characters, fingerprint 7fb106e74747')
    expect(plan.textContent).toContain('ACE_CONNECT_APK_VERSION: changed')
    expect(plan.textContent).toContain('OLD_TOKEN: deleted')
    expect(screen.getByTestId('approval-theirs').textContent).toContain('CommCare moved to a newer pinned APK')
    expect(screen.getByTestId('approval-approve').textContent).toBe('Approve with your passkey')
  })

  it("a vault change that sets values is approved by the browser writing them under the vault key", async () => {
    const step = { name: 'vault.credential_change', agent: 'ace', request: 5 }
    get.mockResolvedValue({ ...CARD, kind: 'agent.credential_change', step_up: true, client_step: step })
    open()
    expect((await screen.findByTestId('credential-change-approve')).textContent).toBe('ace:5')
    expect(screen.queryByTestId('approval-approve')).toBeNull()
    expect(screen.getByTestId('approval-decline')).toBeTruthy()
  })

  it('approves a fleet’s new key with its own button, asked by canopy', async () => {
    get.mockResolvedValue({ ...CARD, kind: 'fleet.new_key', kind_label: 'K', step_up: true, requested_by: '',
                            client_step: { name: 'fleet.new_key', fleet: 'f1', charters: ['a', 'b'] } })
    open()
    expect((await screen.findByTestId('fleet-new-key-approve')).textContent).toBe('f1:a+b')
    expect(screen.queryByTestId('approval-approve')).toBeNull()
    expect(screen.getByTestId('approval-kind').textContent).toBe('K · asked by canopy')
  })

  it('says why a request closed when its time had not run out, and never calls it expired', async () => {
    const why = 'Closed before anyone decided it, because games already has a site named arcade-site.'
    get.mockResolvedValue({ ...CARD, status: 'expired', outcome: why, result: { lapsed: 'x' },
                            history: [{ kind: 'expired', by: '', at: '2026-10-30T10:00:00Z' }] })
    open()
    const said = (await screen.findByTestId('approval-outcome')).textContent
    expect(said).toContain(why)
    expect(said).not.toMatch(/expired/i)
  })
})
