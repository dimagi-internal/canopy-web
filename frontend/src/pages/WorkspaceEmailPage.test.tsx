// @vitest-environment jsdom
import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'
import { afterEach, describe, expect, it, vi } from 'vitest'

import * as agentsApi from '@/api/agents'
import * as mail from '@/api/mail'
import * as workspacesApi from '@/api/workspaces'
import type * as MailApi from '@/api/mail'
import type * as AgentsApi from '@/api/agents'
import type * as WorkspacesApi from '@/api/workspaces'
import { partial } from '@/testing/partial'

const domain = {
  id: 1, name: 'marshellis.com', status: 'pending', receiving: false, mx_provider: 'Zoho',
  suspended_reason: '', verification_error: '', verification_restarted_at: null as string | null, restart_note: '',
  daily_send_cap: 200, can_manage: true,
  owned: true, owner_workspace: 'marshellis', can_share: false, shares: [] as { workspace: string; daily_send_cap: number }[],
  sign_in: false, can_set_sign_in: true, mx_points_at_google: false,
  agent_addresses: false, agent_addresses_skipped: [] as string[],
  records: [
    { purpose: 'spf', type: 'TXT', name: 'marshellis.com',
      value: 'v=spf1 include:zohomail.com include:amazonses.com -all', priority: null, ok: false, found: [], note: '' },
    { purpose: 'mx', type: 'MX', name: 'marshellis.com',
      value: 'inbound-smtp.us-east-1.amazonaws.com', priority: 10, ok: false, found: ['10 mx.zoho.com.'],
      note: 'This may be an old answer.' },
  ],
  routes: [{ id: 9, local_part: '*', address: '*@marshellis.com', kind: 'forward', agent_slug: '',
             forward_to_user_id: 1, forward_to_email: 'jjackson@dimagi.com', enabled: true, auto: false, keep_copy: false }],
}

vi.mock(import('@/api/mail'), async (orig) => ({
  ...(await orig()),
  listMailDomains: vi.fn<typeof MailApi.listMailDomains>(async () => ({ enabled: true, can_manage: true, team: false, team_address: '', items: [domain] })),
  saveMailRoute: vi.fn<typeof MailApi.saveMailRoute>(async () => domain.routes[0]),
  deleteMailRoute: vi.fn<typeof MailApi.deleteMailRoute>(async () => undefined),
  removeMailDomain: vi.fn<typeof MailApi.removeMailDomain>(async () => undefined),
  shareMailDomain: vi.fn<typeof MailApi.shareMailDomain>(async () => domain),
  updateMailDomain: vi.fn<typeof MailApi.updateMailDomain>(async () => domain),
  refreshMailDomain: vi.fn<typeof MailApi.refreshMailDomain>(async () => domain),
  listProductMail: vi.fn<typeof MailApi.listProductMail>(async () => ({ most: 100, items: [] })),
  fetchInboundLog: vi.fn<typeof MailApi.fetchInboundLog>(async () => partial({ retention_days: 30, items: [
    { id: 1, recipient: 'jjackson@marshellis.com', original_from: 'a@x.org', subject: 'Hello', outcome: 'dropped:spam',
      verdicts: { spam: 'FAIL' }, created_at: '2026-11-02T20:00:00Z' }] })),
}))
vi.mock(import('@/api/agents'), () => ({ listAgents: vi.fn<typeof AgentsApi.listAgents>(async () => partial({ items: [{ slug: 'hal', name: 'Hal', workspace: 'marshellis' }] })) }))
vi.mock(import('@/api/workspaces'), async (orig) => ({
  ...(await orig()),
  listMembers: vi.fn<typeof WorkspacesApi.listMembers>(async () => partial([{ user_id: 1, email: 'jjackson@dimagi.com', role: 'owner' }])),
}))

const { default: WorkspaceEmailPage } = await import('./WorkspaceEmailPage')

afterEach(() => { cleanup(); vi.clearAllMocks() })

function renderPage() {
  return renderWithRouter(<WorkspaceEmailPage />, { at: '/w/marshellis/settings/email', path: '/w/:workspace/settings/email' })
}

describe('WorkspaceEmailPage', () => {
  it('warns before an MX switch takes mail from the current provider', async () => {
    renderPage()
    expect(await screen.findByText(/Zoho currently receives mail for this domain/)).toBeTruthy()
  })
  it('shows the merged SPF value, never a second SPF record', async () => {
    renderPage()
    expect(await screen.findByText('v=spf1 include:zohomail.com include:amazonses.com -all')).toBeTruthy()
  })
  it('lists the catch-all forward to a member', async () => {
    renderPage()
    expect(await screen.findByText('*@marshellis.com')).toBeTruthy()
    expect(screen.getByText('jjackson@dimagi.com')).toBeTruthy()
  })
  it('says on a record that its answer may be old', async () => {
    renderPage()
    const table = await screen.findByTestId('mail-records')
    expect(table.textContent).toContain('found: 10 mx.zoho.com.This may be an old answer.')
  })
  it('warns when several SPF records exist', async () => {
    const spf = domain.records[0]
    vi.mocked(mail.listMailDomains).mockResolvedValueOnce({
      enabled: true, can_manage: true, team: false, team_address: '',
      items: [{ ...domain, records: [{ ...spf, found: ['v=spf1 include:a -all', 'v=spf1 include:b -all'] }] }],
    })
    renderPage()
    expect(await screen.findByText(/Only one SPF record may exist/)).toBeTruthy()
  })
  it('lets an owner turn on Google sign-in for a verified domain', async () => {
    vi.mocked(mail.updateMailDomain).mockResolvedValueOnce({ ...domain, sign_in: true })
    renderPage()
    const box = (await screen.findByTestId('mail-sign-in')).querySelector('[role=switch]') as HTMLButtonElement
    fireEvent.click(box)
    await waitFor(() => expect(mail.updateMailDomain).toHaveBeenCalledWith('marshellis', domain.id, { sign_in: true }))
  })
  it('warns when the MX points at Google', async () => {
    vi.mocked(mail.listMailDomains).mockResolvedValueOnce({
      enabled: true, can_manage: true, team: false, team_address: '',
      items: [{ ...domain, receiving: false, mx_provider: 'Google', mx_points_at_google: true }],
    })
    renderPage()
    expect((await screen.findByTestId('mail-mx-elsewhere')).textContent).toMatch(/goes to Gmail, not here/)
  })
  it('shows why SES gave up verifying and that Re-check restarts it', async () => {
    const error = "SES gave up verifying — the DKIM records weren't found within 72 hours"
    vi.mocked(mail.listMailDomains).mockResolvedValueOnce({
      enabled: true, can_manage: true, team: false, team_address: '', items: [{ ...domain, verification_error: error }],
    })
    vi.mocked(mail.refreshMailDomain).mockResolvedValueOnce({
      ...domain, verification_error: '', restart_note: 'Restarted SES verification of DKIM.',
    })
    renderPage()
    expect((await screen.findByTestId('mail-verification-error')).textContent).toMatch(/Re-check restarts SES verification/)
    fireEvent.click(screen.getByRole('button', { name: 'Re-check and restart verification' }))
    expect((await screen.findByTestId('mail-restart-note')).textContent).toBe('Restarted SES verification of DKIM.')
    expect(screen.queryByTestId('mail-verification-error')).toBeNull()
  })
  it('forwards only to a chosen member, never a typed email', async () => {
    renderPage()
    await screen.findByText('*@marshellis.com')
    fireEvent.change(screen.getByLabelText('Local part'), { target: { value: 'jj' } })
    fireEvent.change(screen.getByLabelText('Route kind'), { target: { value: 'forward' } })
    expect(screen.queryByPlaceholderText(/@/)).toBeNull()
    fireEvent.change(screen.getByLabelText('Member'), { target: { value: '1' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save address' }))
    await vi.waitFor(() => expect(mail.saveMailRoute).toHaveBeenCalledWith('marshellis', 1, {
      local_part: 'jj', kind: 'forward', agent_slug: '', forward_to_user_id: 1, enabled: true, keep_copy: true }))
  })
  it('confirms before removing an address, saying threads are kept', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true)
    renderPage()
    await screen.findByText('*@marshellis.com')
    fireEvent.click(screen.getByRole('button', { name: 'Remove' }))
    expect(confirm).toHaveBeenLastCalledWith(
      'Remove *@marshellis.com?\n\nIt stops receiving mail. Existing threads are kept.')
    await act(async () => {})
    expect(mail.deleteMailRoute).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Remove' }))
    await vi.waitFor(() => expect(mail.deleteMailRoute).toHaveBeenCalledWith('marshellis', 1, 9))
    confirm.mockRestore()
  })
  it('confirms before removing a domain, saying threads are kept', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(false)
    renderPage()
    await screen.findByText('*@marshellis.com')
    fireEvent.click(screen.getByRole('button', { name: 'Remove domain' }))
    expect(confirm).toHaveBeenLastCalledWith(
      'Remove marshellis.com?\n\nIts addresses stop receiving mail. Existing threads are kept.')
    await act(async () => {})
    expect(mail.removeMailDomain).not.toHaveBeenCalled()
    confirm.mockRestore()
  })
  it('hides everything but a note when email is off', async () => {
    vi.mocked(mail.listMailDomains).mockResolvedValueOnce({ enabled: false, can_manage: true, team: false, team_address: '', items: [] })
    renderPage()
    expect(await screen.findByText(/Email domains are off on this deployment/)).toBeTruthy()
  })
  it('shows the Add domain form only when the list says the caller may manage', async () => {
    vi.mocked(mail.listMailDomains).mockResolvedValueOnce({ enabled: true, can_manage: false, team: false, team_address: '', items: [] })
    const first = renderPage()
    await screen.findByText(/Addresses on your own domain/)
    expect(screen.queryByRole('button', { name: 'Add domain' })).toBeNull()
    first.unmount()
    vi.mocked(mail.listMailDomains).mockResolvedValueOnce({ enabled: true, can_manage: true, team: false, team_address: '', items: [] })
    renderPage()
    expect(await screen.findByRole('button', { name: 'Add domain' })).toBeTruthy()
  })
  it('editing a disabled address keeps it disabled', async () => {
    vi.mocked(mail.listMailDomains).mockResolvedValueOnce({
      enabled: true, can_manage: true, team: false, team_address: '', items: [{ ...domain, routes: [{ ...domain.routes[0], enabled: false }] }],
    })
    renderPage()
    await screen.findByText('*@marshellis.com')
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }))
    fireEvent.click(screen.getByRole('button', { name: 'Save address' }))
    await vi.waitFor(() => expect(mail.saveMailRoute).toHaveBeenCalledWith('marshellis', 1, {
      local_part: '*', kind: 'forward', agent_slug: '', forward_to_user_id: 1, enabled: false, keep_copy: false }))
  })
  it('an admin toggles an address on and off through the same save', async () => {
    renderPage()
    const box = await screen.findByLabelText('Enabled: *@marshellis.com')
    expect(box.getAttribute('aria-checked')).toBe('true')
    fireEvent.click(box)
    await vi.waitFor(() => expect(mail.saveMailRoute).toHaveBeenCalledWith('marshellis', 1, {
      local_part: '*', kind: 'forward', agent_slug: '', forward_to_user_id: 1, enabled: false, keep_copy: false }))
  })
  it('a non-admin sees Enabled as text, with no toggle', async () => {
    vi.mocked(mail.listMailDomains).mockResolvedValueOnce({
      enabled: true, can_manage: false, team: false, team_address: '', items: [{ ...domain, can_manage: false }],
    })
    renderPage()
    await screen.findByText('*@marshellis.com')
    expect(screen.queryByLabelText('Enabled: *@marshellis.com')).toBeNull()
    expect(screen.getByText('Yes')).toBeTruthy()
  })
  it('says so when agents or members fail to load', async () => {
    vi.mocked(agentsApi.listAgents).mockRejectedValueOnce(new Error('boom'))
    vi.mocked(workspacesApi.listMembers).mockRejectedValueOnce(new Error('nope'))
    renderPage()
    const err = await screen.findByTestId('mail-lookup-error')
    await vi.waitFor(() => expect(err.textContent).toContain('Could not load members: nope'))
    expect(err.textContent).toContain('Could not load agents: boom')
  })
  it('a Copy button says Copied once the value is on the clipboard', async () => {
    const writeText = vi.fn(async () => undefined)
    Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
    renderPage()
    const btn = await screen.findByRole('button', { name: 'Copy spf value' })
    expect(btn.textContent).toBe('Copy')
    fireEvent.click(btn)
    expect(writeText).toHaveBeenCalledWith('v=spf1 include:zohomail.com include:amazonses.com -all')
    await vi.waitFor(() => expect(btn.textContent).toBe('Copied'))
  })
  it('the form has its own Enabled control, so a disabled edit is visible and reversible', async () => {
    vi.mocked(mail.listMailDomains).mockResolvedValueOnce({
      enabled: true, can_manage: true, team: false, team_address: '', items: [{ ...domain, routes: [{ ...domain.routes[0], enabled: false }] }],
    })
    renderPage()
    await screen.findByText('*@marshellis.com')
    const control = screen.getByLabelText('Enabled') as HTMLInputElement
    expect(control.checked).toBe(true)
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }))
    expect(control.checked).toBe(false)
    fireEvent.click(control)
    fireEvent.change(screen.getByLabelText('Local part'), { target: { value: 'new' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save address' }))
    await vi.waitFor(() => expect(mail.saveMailRoute).toHaveBeenCalledWith('marshellis', 1, {
      local_part: 'new', kind: 'forward', agent_slug: '', forward_to_user_id: 1, enabled: true, keep_copy: false }))
  })
  it('a shared domain shows its owner and only this workspace\'s addresses, no DNS or domain controls', async () => {
    vi.mocked(mail.listMailDomains).mockResolvedValueOnce({
      enabled: true, can_manage: true, team: false, team_address: '',
      items: [{ ...domain, name: 'dimagi.ai', status: 'verified', owned: false, owner_workspace: 'dimagi',
                records: [], routes: [], daily_send_cap: 50 }],
    })
    renderPage()
    expect(await screen.findByText('Shared from dimagi')).toBeTruthy()
    expect(screen.queryByTestId('mail-records')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Remove domain' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Re-check' })).toBeNull()
    expect(screen.getByText('This workspace may send to 50 recipients a day from dimagi.ai.')).toBeTruthy()
    // a shared domain is not this workspace's own, so it can still add one
    expect(screen.getByRole('button', { name: 'Add domain' })).toBeTruthy()
  })
  it('a superuser shares an owned domain with a workspace', async () => {
    vi.mocked(mail.listMailDomains).mockResolvedValueOnce({
      enabled: true, can_manage: true, team: false, team_address: '',
      items: [{ ...domain, can_share: true, shares: [{ workspace: 'connect', daily_send_cap: 200 }] }],
    })
    renderPage()
    expect(await screen.findByText('200/day each')).toBeTruthy()
    fireEvent.change(screen.getByLabelText('Share with workspace'), { target: { value: 'dimagi' } })
    fireEvent.click(screen.getByRole('button', { name: 'Share' }))
    await vi.waitFor(() => expect(mail.shareMailDomain).toHaveBeenCalledWith('marshellis', 1, 'dimagi'))
  })
  it('no sharing controls without can_share', async () => {
    renderPage()
    await screen.findByText('*@marshellis.com')
    expect(screen.queryByTestId('mail-shares')).toBeNull()
  })

  const headings = (c: HTMLElement) => [...c.querySelectorAll('h4')].map((h) => h.textContent)

  // DNS is set once. While a record is missing it comes before the addresses; once every
  // record checks out it folds away beneath them, and removing the domain is last.
  it('puts DNS first while a record is missing', async () => {
    const { container } = renderPage()
    await screen.findByTestId('mail-records')
    expect(headings(container).slice(0, 2)).toEqual(['DNS records', 'Addresses'])
  })

  it('folds the DNS records beneath the addresses once they all check out', async () => {
    const live = { ...domain, status: 'verified', receiving: true, records: domain.records.map((r) => ({ ...r, ok: true })) }
    vi.mocked(mail.listMailDomains).mockResolvedValueOnce({ enabled: true, can_manage: true, team: false, team_address: '', items: [live] } as never)
    const { container } = renderPage()
    expect((await screen.findByTestId('mail-records-summary')).textContent).toBe('All 2 in place')
    expect(screen.queryByTestId('mail-records')).toBeNull()
    expect(headings(container)).toEqual(['Addresses', 'Inbound mail', 'Settings', 'DNS records'])
    const text = container.textContent ?? ''
    expect(text.indexOf('DNS records')).toBeLessThan(text.indexOf('Remove domain'))
    fireEvent.click(screen.getByRole('button', { name: 'Show records' }))
    expect(screen.getByTestId('mail-records')).toBeTruthy()
  })

  // Every agent gets <slug>@domain: the owner's switch, and the addresses it made are
  // tagged and cannot be removed by hand (untick Enabled, or edit to take one over).
  it('switches every-agent addresses on, and tags the addresses it made', async () => {
    const live = {
      ...domain, agent_addresses: true, agent_addresses_skipped: ['sift'],
      routes: [{ id: 3, local_part: 'hal', address: 'hal@marshellis.com', kind: 'agent', agent_slug: 'hal',
                 forward_to_user_id: null, forward_to_email: '', enabled: true, auto: true }],
    }
    vi.mocked(mail.updateMailDomain).mockResolvedValueOnce(live as never)
    renderPage()
    const box = (await screen.findByTestId('mail-agent-addresses')).querySelector('[role=switch]') as HTMLButtonElement
    expect(box.getAttribute('aria-checked')).toBe('false')
    fireEvent.click(box)
    await waitFor(() => expect(mail.updateMailDomain).toHaveBeenCalledWith('marshellis', 1, { agent_addresses: true }))
    expect(await screen.findByText('automatic')).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Remove' })).toBeNull()
    expect(screen.getByTestId('mail-agent-addresses-skipped').textContent).toMatch(/sift/)
  })
  it('a forward can also keep a copy in the member\'s canopy inbox', async () => {
    renderPage()
    await screen.findByText('*@marshellis.com')
    fireEvent.change(screen.getByLabelText('Local part'), { target: { value: 'jj' } })
    fireEvent.change(screen.getByLabelText('Route kind'), { target: { value: 'forward' } })
    fireEvent.change(screen.getByLabelText('Member'), { target: { value: '1' } })
    const keep = screen.getByLabelText('Keep a copy in their canopy inbox') as HTMLInputElement
    expect(keep.checked).toBe(true) // on unless someone says not to
    fireEvent.click(keep)
    fireEvent.click(screen.getByRole('button', { name: 'Save address' }))
    await vi.waitFor(() => expect(mail.saveMailRoute).toHaveBeenCalledWith('marshellis', 1, {
      local_part: 'jj', kind: 'forward', agent_slug: '', forward_to_user_id: 1, enabled: true, keep_copy: false }))
  })
  it('the ledger says what happened to a forwarded copy after SES took it', async () => {
    vi.mocked(mail.listMailDomains).mockResolvedValueOnce({
      enabled: true, can_manage: true, team: false, team_address: '', items: [{ ...domain, status: 'verified', receiving: true }] } as never)
    vi.mocked(mail.fetchInboundLog).mockResolvedValueOnce({ retention_days: 30, items: [
      { id: 2, recipient: 'a@marshellis.com', original_from: 'b@x.org', subject: 'S', outcome: 'forwarded', delivery: 'bounced',
        verdicts: {}, created_at: '2026-11-02T20:00:00Z' }] })
    renderPage()
    const log = await screen.findByTestId('mail-inbound-log')
    await vi.waitFor(() => expect(within(log).getByText('Forwarded, but it bounced')).toBeTruthy())
  })
  it('an admin sees what happened to each inbound message, drops included', async () => {
    vi.mocked(mail.listMailDomains).mockResolvedValueOnce({
      enabled: true, can_manage: true, team: false, team_address: '', items: [{ ...domain, status: 'verified', receiving: true }] } as never)
    renderPage()
    const log = await screen.findByTestId('mail-inbound-log')
    await vi.waitFor(() => expect(within(log).getByText('Dropped: SES marked it spam')).toBeTruthy())
    expect(within(log).getByText('Hello')).toBeTruthy()
    expect(within(log).getByText('jjackson@marshellis.com')).toBeTruthy()
  })
  it('shows Keep a copy as its own column and flips it on a forwarding row without opening Edit', async () => {
    renderPage()
    expect(await screen.findByText('Keep a copy in canopy')).toBeTruthy()
    fireEvent.click(await screen.findByLabelText('Keep a copy in canopy: *@marshellis.com'))
    await vi.waitFor(() => expect(mail.saveMailRoute).toHaveBeenCalledWith('marshellis', 1, {
      local_part: '*', kind: 'forward', agent_slug: '', forward_to_user_id: 1, enabled: true, keep_copy: true }))
  })
  it('a team gives one address to all its agents', async () => {
    vi.mocked(mail.listMailDomains).mockResolvedValueOnce({
      enabled: true, can_manage: true, team: true, team_address: '', items: [{ ...domain, owned: false }],
    })
    renderPage()
    await screen.findByText(/one address for all its agents/)
    fireEvent.change(screen.getByLabelText('Local part'), { target: { value: 'board' } })
    fireEvent.change(screen.getByLabelText('Route kind'), { target: { value: 'team' } })
    expect(screen.getByTestId('team-address-hint').textContent).toMatch(/every agent in this team/)
    fireEvent.click(screen.getByRole('button', { name: 'Save address' }))
    await vi.waitFor(() => expect(mail.saveMailRoute).toHaveBeenCalledWith('marshellis', 1, {
      local_part: 'board', kind: 'team', agent_slug: '', forward_to_user_id: null, enabled: true, keep_copy: false }))
  })
  it('only a team is offered a team address', async () => {
    renderPage()
    const kind = await screen.findByLabelText('Route kind')
    expect(within(kind).queryByRole('option', { name: 'Whole team' })).toBeNull()
  })
})
