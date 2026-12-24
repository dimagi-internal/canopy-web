// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'

const { listMyConnections, disconnectMine, turnOffServerUse, endTemporaryAccess, setGrantTools } = vi.hoisted(() => ({
  listMyConnections: vi.fn<typeof ConnectionsApi.listMyConnections>(),
  disconnectMine: vi.fn<typeof ConnectionsApi.disconnectMine>(),
  turnOffServerUse: vi.fn<typeof ConnectionsApi.turnOffServerUse>(),
  endTemporaryAccess: vi.fn<typeof ConnectionsApi.endTemporaryAccess>(),
  setGrantTools: vi.fn<typeof ConnectionsApi.setGrantTools>(),
}))
vi.mock(import('@/api/connections'), async (orig) => ({
  ...(await orig()),
  listMyConnections,
  disconnectMine,
  turnOffServerUse,
  endTemporaryAccess,
  setGrantTools,
}))

import { ConnectionsPanel } from './ConnectionsPanel'
import type * as ConnectionsApi from '@/api/connections'
import type { ConnectionOut } from '@/api/connections'
import { partial, type DeepPartial } from '@/testing/partial'

const PROVIDER = { name: 'salesforce', title: 'Salesforce', workspace: 'w', workspace_name: 'W', configured: true }
function conn(over: DeepPartial<ConnectionOut> = {}) {
  return partial<ConnectionOut>({
    id: '7', provider: 'salesforce', title: 'Salesforce', account_label: 'jj@dimagi.com', workspace: 'w', workspace_name: 'W',
    instance_url: 'https://dimagi.my.salesforce.com', needs_reconnect: false, usable: true, missing_scopes: [],
    connected_at: '2026-10-01T00:00:00Z', last_used_at: null, connected_by_email: 'jj@dimagi.com',
    granted_from: null, state: 'active', statement: { version: 1, agents: [], my_computers: [], endorsers: [] },
    holders: [], waiting: [], my_machines: [], ...over,
  })
}
const at = (url: string) =>
  renderWithRouter(<ConnectionsPanel />, { at: url })

beforeEach(() => { vi.clearAllMocks(); disconnectMine.mockResolvedValue({ outcome: 'revoking', machine_revokes: true }) })
afterEach(cleanup)

describe('ConnectionsPanel', () => {
  it('offers Connect, carrying return_to, when nothing is connected', async () => {
    listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [] }))
    at('/settings/connections')
    const a = (await screen.findByRole('link', { name: 'Connect Salesforce' })) as HTMLAnchorElement
    expect(a.getAttribute('href')).toContain('/auth/connections/salesforce/w/start/?return_to=%2Fsettings%2Fconnections')
    expect(a.getAttribute('href')).not.toContain('agent=')
  })

  it('shows account and instance when connected, and disconnect calls DELETE', async () => {
    listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [conn()] }))
    disconnectMine.mockResolvedValue({ outcome: 'revoking', machine_revokes: true })
    at('/settings')
    expect(await screen.findByText('jj@dimagi.com')).toBeTruthy()
    expect(screen.getByText(/dimagi\.my\.salesforce\.com/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Disconnect' }))
    await waitFor(() => expect(disconnectMine).toHaveBeenCalledWith('7'))
    expect(await screen.findByText('Disconnected. A machine will revoke it shortly.')).toBeTruthy()
  })

  it('warns when a connection is sealed to a key its owner replaced, and says to revoke it by hand if nothing will', async () => {
    listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [conn({ owner_key_replaced: true })] }))
    disconnectMine.mockResolvedValue({ outcome: 'deleted', machine_revokes: false })
    at('/settings')
    expect(await screen.findByText('Sealed to a vault key you replaced. New tokens stay readable by the old key until you disconnect and connect again. If it may have leaked, disconnect now.')).toBeTruthy()
    fireEvent.click(await screen.findByRole('button', { name: 'Disconnect' }))
    expect(await screen.findByText('Disconnected. Salesforce or Google may keep the old sign-in alive until it idles out. Revoke it at Salesforce or Google yourself.')).toBeTruthy()
  })

  it('a machine revoking it needs no such note', async () => {
    listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [conn({ owner_key_replaced: true })] }))
    at('/settings')
    fireEvent.click(await screen.findByRole('button', { name: 'Disconnect' }))
    expect(await screen.findByText('Disconnected. A machine will revoke it shortly.')).toBeTruthy()
  })

  it('says plainly when nothing will revoke it', async () => {
    listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [conn()] }))
    disconnectMine.mockResolvedValue({ outcome: 'deleted', machine_revokes: false })
    at('/settings')
    fireEvent.click(await screen.findByRole('button', { name: 'Disconnect' }))
    expect(await screen.findByText('Disconnected. Salesforce or Google may keep the old sign-in alive until it idles out.')).toBeTruthy()
  })

  it('says plainly when canopy-web ended the sign-in, with nothing left to do even after a key change', async () => {
    listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [conn({ owner_key_replaced: true })] }))
    disconnectMine.mockResolvedValue({ outcome: 'revoked', machine_revokes: false })
    at('/settings')
    fireEvent.click(await screen.findByRole('button', { name: 'Disconnect' }))
    expect(await screen.findByText('Disconnected. The sign-in has been ended at Salesforce or Google.')).toBeTruthy()
    expect(screen.queryByText(/idles out|yourself/)).toBeNull()
  })

  it('names no machine when none holds it: a failed revoke of canopy-web\'s own', async () => {
    listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [conn()] }))
    disconnectMine.mockResolvedValue({ outcome: 'revoking', machine_revokes: false })
    at('/settings')
    fireEvent.click(await screen.findByRole('button', { name: 'Disconnect' }))
    expect(await screen.findByText('Disconnected. canopy will keep trying to end this sign-in.')).toBeTruthy()
    expect(screen.queryByText(/A machine/)).toBeNull()
  })

  it("says which lent agent can't use it yet, with a link to confirm its computers on the connection's page", async () => {
    listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [conn({
      id: 'c1', statement: { version: 1, agents: ['eva'], my_computers: [], endorsers: [] },
      unreachable: [{ agent: 'eva', reason: 'unvouched' }],
    })] }))
    at('/settings')
    const line = (await screen.findByText(/eva can't use it yet: confirm the runners it runs on\./))
    const link = line.querySelector('a')
    expect(link?.textContent).toBe('Confirm runners')
    expect(link?.getAttribute('href')).toContain('/connections/c1?')
  })

  it('folds the runners that need a newer canopy into one line, and still offers Share again', async () => {
    listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [conn({
      id: 'c1', statement: { version: 3, agents: ['eva', 'ben'], my_computers: [], endorsers: [] },
      unreachable: [{ agent: 'ben', reason: 'share_again' }],
      needs_update: [
        { runner: 'jj-mbp-cdp', version: '0.2.1025', needs: '0.2.1034', last_heard_at: '2026-12-18T10:00:00Z', offline: true },
        { runner: 'haldimagi-mbp-cdp', version: '', needs: '0.2.1034', last_heard_at: null, offline: true },
      ],
    })] }))
    at('/settings')
    expect(await screen.findByText('2 runners need a canopy update before they can use this')).toBeTruthy()
    expect(screen.getByText('jj-mbp-cdp: offline, on canopy 0.2.1025 (needs 0.2.1034)')).toBeTruthy()
    expect(screen.getByText('haldimagi-mbp-cdp: offline, canopy version not reported (needs 0.2.1034)')).toBeTruthy()
    expect((screen.getByTestId('needs-update') as HTMLDetailsElement).open).toBe(false)
    const line = screen.getByText(/ben can't use it yet: share again with your passkey\./)
    expect(line.querySelector('a')?.textContent).toBe('Share again')
  })

  it('keeps the runners that hold it folded under Details', async () => {
    listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [conn({
      id: 'c1', statement: { version: 1, agents: ['eva'], my_computers: [], endorsers: [] }, holders: ['b1', 'b2', 'b3', 'b4'],
    })] }))
    at('/settings')
    expect(await screen.findByText('b1, b2, b3, b4')).toBeTruthy()
    expect((screen.getByTestId('connection-details') as HTMLDetailsElement).open).toBe(false)
  })

  it('names the owner_changed refusal exactly', async () => {
    listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [] }))
    at('/settings?connection=salesforce&status=error&reason=owner_changed')
    expect(await screen.findByText('This account is connected with a vault key that is not yours now. Disconnect it first, then connect again.')).toBeTruthy()
  })

  it('says what it can reach in words, with the provider’s own names under Details', async () => {
    listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [conn({ scopes: ['https://www.googleapis.com/auth/gmail.send', 'x/drive.readonly'], reaches: ['Gmail', 'Drive (read only)'] })] }))
    at('/settings')
    expect((await screen.findByText('Gmail, Drive (read only)')).closest('details')).toBeNull()
    expect(screen.getByText('gmail.send, x/drive.readonly').closest('details')?.open).toBe(false)
  })

  it('offers Reconnect when the grant needs it', async () => {
    listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [conn({ needs_reconnect: true })] }))
    at('/settings')
    expect(await screen.findByRole('link', { name: 'Reconnect' })).toBeTruthy()
  })

  it('disables Connect when the provider is not configured', async () => {
    listMyConnections.mockResolvedValue(partial({ providers: [{ ...PROVIDER, configured: false }], connections: [] }))
    at('/settings')
    const b = (await screen.findByRole('button', { name: 'Connect Salesforce' })) as HTMLButtonElement
    expect(b.disabled).toBe(true)
    expect(screen.getByText('Not set up in your workspaces')).toBeTruthy()
    expect(document.body.textContent).not.toMatch(/deployment/)
  })

  it('reports the callback result', async () => {
    listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [] }))
    at('/settings?connection=salesforce&status=error&reason=access_denied')
    expect(await screen.findByText(/Salesforce was not approved/)).toBeTruthy()
  })

  it('names the wrong_account refusal instead of a generic failure', async () => {
    listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [] }))
    at('/settings?connection=salesforce&status=error&reason=wrong_account')
    expect(await screen.findByText(
      'Salesforce was signed in with an account this connection may not use — sign in as the agent’s own account, or one in the workspace’s allowed domains.',
    )).toBeTruthy()
    expect(document.body.textContent).not.toMatch(/failed\. Try again/)
  })

  it.each([
    ['provider_error', 'Salesforce or Google refused this sign-in. Check the app’s settings, then try again.'],
    ['no_vault_key', 'Salesforce needs your vault key first. Set up your vault key in Settings, then connect again.'],
    ['revoking', 'Salesforce is being disconnected. Wait for that to finish, then connect again.'],
  ])('names the %s refusal instead of a generic failure', async (reason, sentence) => {
    listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [] }))
    at(`/settings?connection=salesforce&status=error&reason=${reason}`)
    expect(await screen.findByText(sentence)).toBeTruthy()
    expect(document.body.textContent).not.toMatch(/failed\. Try again/)
  })

  it('words forbidden neutrally: it is also what someone who left the workspace sees', async () => {
    listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [] }))
    at('/settings?connection=salesforce&status=error&reason=forbidden')
    expect(await screen.findByText('Salesforce is no longer allowed for this account or workspace.')).toBeTruthy()
  })

  it('shows a connection in a workspace I left as not working, with Disconnect only', async () => {
    listMyConnections.mockResolvedValue(partial({
      providers: [PROVIDER],
      connections: [conn({ usable: false, needs_reconnect: true, workspace: 'old', workspace_name: 'Old Co' })],
    }))
    at('/settings')
    expect(await screen.findByText(/You are no longer in Old Co/)).toBeTruthy()
    expect(screen.queryByRole('link', { name: 'Reconnect' })).toBeNull()
    expect(screen.getByRole('button', { name: 'Disconnect' })).toBeTruthy()
  })

  it('prompts to reconnect for a scope the app added since', async () => {
    listMyConnections.mockResolvedValue(partial({
      providers: [PROVIDER],
      connections: [conn({ missing_scopes: [{ scope: 'https://www.googleapis.com/auth/gmail.send', label: 'Send mail' }] })],
    }))
    at('/settings')
    expect(await screen.findByText('Reconnect to allow: Send mail')).toBeTruthy()
    const a = screen.getByRole('link', { name: 'Reconnect' }) as HTMLAnchorElement
    expect(a.getAttribute('href')).toContain('/auth/connections/salesforce/w/start/')
  })

  it('renders whatever providers the API lists, with no API host for a fixed-host one', async () => {
    const gmail = { name: 'gmail', title: 'Gmail', workspace: 'w', workspace_name: 'W', configured: true }
    listMyConnections.mockResolvedValue(partial({
      providers: [gmail, PROVIDER],
      connections: [conn({ id: '9', provider: 'gmail', title: 'Gmail', instance_url: '', account_label: 'jj@gmail.test' })],
    }))
    at('/settings')
    expect(await screen.findByTestId('connection-provider-gmail')).toBeTruthy()
    expect(screen.getByText('jj@gmail.test')).toBeTruthy()
    expect(screen.getByText('Not used yet').textContent).toBe('Not used yet')   // no leading " · "
    const a = screen.getByRole('link', { name: 'Connect Salesforce' }) as HTMLAnchorElement
    expect(a.getAttribute('href')).toContain('/auth/connections/salesforce/w/start/')
  })

  it('one Connect per workspace that set the provider up, each naming its workspace and using its start URL', async () => {
    listMyConnections.mockResolvedValue(partial({
      providers: [PROVIDER, { ...PROVIDER, workspace: 'b', workspace_name: 'B' }], connections: [],
    }))
    at('/settings')
    expect(await screen.findAllByTestId('connection-provider-salesforce')).toHaveLength(1)
    const w = screen.getByRole('link', { name: 'Connect Salesforce in W' }) as HTMLAnchorElement
    const b = screen.getByRole('link', { name: 'Connect Salesforce in B' }) as HTMLAnchorElement
    expect(w.getAttribute('href')).toContain('/auth/connections/salesforce/w/start/')
    expect(b.getAttribute('href')).toContain('/auth/connections/salesforce/b/start/')
  })

  it('leaves the workspace out of Connect when only one of the person\'s workspaces set the provider up', async () => {
    listMyConnections.mockResolvedValue(partial({
      providers: [PROVIDER, { name: 'google', title: 'Google', workspace: 'b', workspace_name: 'B', configured: true }],
      connections: [],
    }))
    at('/settings')
    expect(await screen.findByRole('link', { name: 'Connect Salesforce' })).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Connect Google' })).toBeTruthy()
    expect(screen.queryByText(/ in [WB]$/)).toBeNull()
  })

  it('a workspace already connected in shows the connection, and Connect only for the other', async () => {
    listMyConnections.mockResolvedValue(partial({
      providers: [PROVIDER, { ...PROVIDER, workspace: 'b', workspace_name: 'B' }],
      connections: [conn({ id: '1', workspace: 'w', workspace_name: 'W' })],
    }))
    at('/settings')
    expect(await screen.findByRole('link', { name: 'Connect Salesforce in B' })).toBeTruthy()
    expect(screen.queryByRole('link', { name: 'Connect Salesforce in W' })).toBeNull()
  })

  it('names each connection\'s workspace only when the person has connections in more than one', async () => {
    listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [conn()] }))
    at('/settings')
    await screen.findByText('jj@dimagi.com')
    expect(screen.queryByText(/^In W/)).toBeNull()
    cleanup()

    listMyConnections.mockResolvedValue(partial({
      providers: [PROVIDER, { ...PROVIDER, workspace: 'b', workspace_name: 'B' }],
      connections: [conn({ id: '1', account_label: 'a@dimagi.com' }),
        conn({ id: '2', workspace: 'b', workspace_name: 'B', account_label: 'b@dimagi.com', needs_reconnect: true })],
    }))
    at('/settings')
    await screen.findByText('b@dimagi.com')
    expect(screen.getByText(/^In W · /)).toBeTruthy()
    expect(screen.getByText(/^In B · /)).toBeTruthy()
    // Reconnect goes to the connection's own workspace.
    expect(screen.getByRole('link', { name: 'Reconnect' }).getAttribute('href'))
      .toContain('/auth/connections/salesforce/b/start/')
  })

  it('says what an insufficient_scope connect means', async () => {
    listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [] }))
    at('/settings?connection=salesforce&status=error&reason=insufficient_scope')
    expect(await screen.findByText(/Salesforce was connected without every permission canopy needs/)).toBeTruthy()
  })

  describe('sharing', () => {
    const SHARE = '/w/w/connections/7?return_to=%2Fsettings'
    const href = (name: string | RegExp) => (screen.getByRole('link', { name }) as HTMLAnchorElement).getAttribute('href')

    it('says an unshared connection is not shared yet, and Share goes to the share page', async () => {
      listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [conn({ state: 'unshared' })] }))
      at('/settings')
      expect(await screen.findByText('Not shared yet: no agent or computer can use it.')).toBeTruthy()
      expect(href('Share')).toBe(SHARE)
    })

    it('shows who it is lent to, the computers it is used on, and who holds it', async () => {
      listMyConnections.mockResolvedValue(partial({
        providers: [PROVIDER],
        connections: [conn({
          statement: { version: 2, agents: ['eva', 'echo'], my_computers: ['j'], endorsers: [] },
          my_machines: [{ jkt: 'j', name: 'Laptop', fingerprint: 'aaaa bbbb' }],
          holders: ['eva box'],
        })],
      }))
      at('/settings')
      expect((await screen.findByTestId('shared-with')).textContent).toBe('Shared witheva; echo · Change')
      expect(screen.getByText('Laptop (aaaa bbbb)')).toBeTruthy()
      expect(screen.getByText('eva box').closest('details')).toBeTruthy()
      expect(href('Change who can use it')).toBe(SHARE)
      expect(screen.queryByText(/Not shared yet/)).toBeNull()
    })

    it('says what each lent agent may do with the tools, and an admin changes it per agent', async () => {
      listMyConnections.mockResolvedValue(partial({
        providers: [PROVIDER],
        connections: [conn({
          id: 'c9', statement: { version: 2, agents: ['eva', 'echo'], my_computers: [], endorsers: [] },
          agent_tools: [{ agent: 'echo', tool_classes: ['read'] }, { agent: 'eva', tool_classes: ['read', 'reach'] }],
        })],
      }))
      setGrantTools.mockResolvedValue(partial({}))
      at('/settings')
      const echo = (await screen.findByLabelText('echo')) as HTMLSelectElement
      expect(echo.selectedOptions[0].textContent).toBe('Read only')
      // A mix no preset names is shown as it is, never silently re-labelled.
      const eva = screen.getByLabelText('eva') as HTMLSelectElement
      expect(eva.selectedOptions[0].textContent).toBe('read, reach')
      fireEvent.change(echo, { target: { value: '1' } })
      await waitFor(() => expect(setGrantTools).toHaveBeenCalledWith('c9', 'echo', ['read', 'change']))
    })

    it('sums up each team and lent agent once, with what they may do', async () => {
      const tools = (agent: string, ...tool_classes: string[]) => ({ agent, tool_classes })
      listMyConnections.mockResolvedValue(partial({
        providers: [PROVIDER],
        connections: [conn({
          statement: { version: 2, agents: ['ann', 'ben', 'cat', 'dan', 'echo'], my_computers: [], endorsers: [] },
          team_shares: [
            { team: 'board', name: 'Board', agents: ['ann', 'ben'], waiting: [], waiting_count: 0 },
            { team: 'ops', name: 'Ops', agents: ['cat', 'dan'], waiting: [], waiting_count: 0 },
          ],
          agent_tools: [tools('ann', 'read'), tools('ben', 'read'), tools('cat', 'read'), tools('dan', 'read', 'change'), tools('echo', 'read')],
        })],
      }))
      at('/settings')
      expect((await screen.findByTestId('shared-with')).textContent)
        .toBe('Shared withBoard (2 agents): read only; Ops (2 agents): access differs by agent; echo: read only · Change')
    })

    it('names the machines still waiting and sends Give waiting machines a copy to the share page', async () => {
      listMyConnections.mockResolvedValue(partial({
        providers: [PROVIDER],
        connections: [conn({ waiting: [{ agent: 'eva', runner: 'eva box' }, { agent: '', runner: 'Laptop' }] })],
      }))
      at('/settings')
      expect(await screen.findByText(/^Waiting for a machine that holds it: eva box \(eva\), Laptop/)).toBeTruthy()
      expect(href('Give waiting machines a copy')).toBe(SHARE)
    })

    it('has one link to the connection’s page, where everything about it is changed', async () => {
      listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [conn()] }))
      at('/settings')
      expect(await screen.findByRole('link', { name: 'Change who can use it' })).toBeTruthy()
      expect(href('Change who can use it')).toBe(SHARE)
      expect(screen.getAllByRole('link').filter((a) => a.getAttribute('href') === SHARE)).toHaveLength(1)
    })

    it('marks a connection still shared with classical keys, and only that one', async () => {
      listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [
        conn({ statement_v: 1 }), conn({ id: '8', account_label: 'v3@dimagi.com', statement_v: 3, workspace: 'x' })] }))
      at('/settings')
      await screen.findByText('v3@dimagi.com')
      const badges = screen.getAllByTestId('classical-badge')
      expect(badges.map((b) => b.textContent)).toEqual(['Classical (P-256)'])
      expect(badges[0].closest('p')?.textContent).toContain('jj@dimagi.com')
    })

    it('offers Re-share to upgrade, to the share page, only when it would become RSA-4096', async () => {
      listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [conn({ statement_v: 1, v3_ready: true })] }))
      at('/settings')
      expect(await screen.findByRole('link', { name: 'Re-share to upgrade' })).toBeTruthy()
      expect(href('Re-share to upgrade')).toBe(SHARE)
      cleanup()
      listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [conn({ statement_v: 1, v3_ready: false })] }))
      at('/settings')
      await screen.findByRole('link', { name: 'Change who can use it' })
      expect(screen.queryByRole('link', { name: 'Re-share to upgrade' })).toBeNull()
    })

    it('says Reconnect required and lends nothing to change', async () => {
      listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [conn({ needs_reconnect: true })] }))
      at('/settings')
      expect(await screen.findByText('Reconnect required.')).toBeTruthy()
      expect(screen.queryByRole('link', { name: 'Change who can use it' })).toBeNull()
      expect(screen.queryByRole('link', { name: 'Share' })).toBeNull()
      expect(href('Reconnect')).toContain('/auth/connections/salesforce/w/start/')
    })

    it('never lists a connection that is being disconnected', async () => {
      listMyConnections.mockResolvedValue(partial({
        providers: [PROVIDER], connections: [conn({ state: 'revoking', account_label: 'gone@dimagi.com' })],
      }))
      at('/settings')
      await screen.findByTestId('connection-provider-salesforce')
      expect(screen.queryByText('gone@dimagi.com')).toBeNull()
    })
  })
})

describe('ConnectionsPanel: Project screens', () => {
  const WHY = 'With Project screens on, projects and apps can use this account with nobody present. '
    + 'If canopy-web were ever hacked, this account could be taken until you disconnect it.'
  const sw = () => screen.queryByRole('switch', { name: 'Project screens' }) as HTMLButtonElement | null

  beforeEach(() => { turnOffServerUse.mockResolvedValue(conn()) })

  it('no switch for Google (a provider canopy-web never calls)', async () => {
    listMyConnections.mockResolvedValue(partial({
      providers: [{ ...PROVIDER, name: 'google', title: 'Google' }],
      connections: [conn({ provider: 'google', provider_calls: false, server_use: false })],
    }))
    at('/settings')
    await screen.findByText('jj@dimagi.com')
    expect(screen.queryByText(/Project screens/)).toBeNull()
    expect(screen.queryByText(WHY)).toBeNull()
  })

  it('turning off an unshared connection calls server-use', async () => {
    listMyConnections.mockResolvedValue(partial({
      providers: [PROVIDER], connections: [conn({ state: 'unshared', provider_calls: true, server_use: true, server_reachable: true })],
    }))
    at('/settings')
    expect(await screen.findByText(WHY)).toBeTruthy()
    expect(sw()?.getAttribute('aria-checked')).toBe('true')
    fireEvent.click(sw()!)
    await waitFor(() => expect(turnOffServerUse).toHaveBeenCalledWith('7'))
    await waitFor(() => expect(listMyConnections).toHaveBeenCalledTimes(2))
  })

  it('turning off a shared one goes to Share', async () => {
    listMyConnections.mockResolvedValue(partial({
      providers: [PROVIDER], connections: [conn({ state: 'active', provider_calls: true, server_use: true, server_reachable: true })],
    }))
    at('/settings/connections')
    expect(await screen.findByText(WHY)).toBeTruthy()
    expect(sw()).toBeNull()
    const a = screen.getByRole('link', { name: 'Turn off Project screens' })
    expect(a.getAttribute('href')).toBe('/w/w/connections/7?return_to=%2Fsettings%2Fconnections')
    expect(turnOffServerUse).not.toHaveBeenCalled()
  })

  it.each(['unshared', 'active'] as const)('turning it on (%s) always goes to Share', async (state) => {
    listMyConnections.mockResolvedValue(partial({
      providers: [PROVIDER], connections: [conn({ state, provider_calls: true, server_use: false })],
    }))
    at('/settings/connections')
    const a = await screen.findByRole('link', { name: 'Turn on Project screens' })
    expect(a.getAttribute('href')).toBe('/w/w/connections/7?return_to=%2Fsettings%2Fconnections&turn_on=canopy-web')
    expect(sw()).toBeNull()
    expect(turnOffServerUse).not.toHaveBeenCalled()
  })

  it('shows a failed turn-off and leaves the switch', async () => {
    turnOffServerUse.mockRejectedValue(new Error('Could not turn this off.'))
    listMyConnections.mockResolvedValue(partial({
      providers: [PROVIDER], connections: [conn({ state: 'unshared', provider_calls: true, server_use: true, server_reachable: true })],
    }))
    at('/settings')
    await screen.findByText(WHY)
    fireEvent.click(sw()!)
    expect(await screen.findByText('Could not turn this off.')).toBeTruthy()
    expect(sw()?.getAttribute('aria-checked')).toBe('true')
  })

  it('on but unreachable reads Not working beside Turn off, with the connect-again text', async () => {
    listMyConnections.mockResolvedValue(partial({
      providers: [PROVIDER],
      connections: [conn({ state: 'unshared', provider_calls: true, server_use: true, server_reachable: false })],
    }))
    at('/settings')
    expect(await screen.findByText("canopy-web couldn't be reached when this was connected. Connect again to fix it.")).toBeTruthy()
    expect(screen.queryByText(/Share it again/)).toBeNull()
    expect(screen.getByText('Not working')).toBeTruthy()
    expect(screen.queryByText('Off')).toBeNull()
    expect(screen.queryByText('On')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Turn off Project screens' }))
    await waitFor(() => expect(turnOffServerUse).toHaveBeenCalledWith('7'))
  })

  it('on and shared but unreachable also reads Not working beside Turn off', async () => {
    listMyConnections.mockResolvedValue(partial({
      providers: [PROVIDER],
      connections: [conn({ state: 'active', provider_calls: true, server_use: true, server_reachable: false })],
    }))
    at('/settings')
    expect(await screen.findByText('Not working')).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Turn off Project screens' })).toBeTruthy()
    expect(screen.getByText("canopy-web can't open this sign-in. Share it again to fix it; connecting again would stop your machines.")).toBeTruthy()
    expect(screen.queryByText(/Connect again to fix it/)).toBeNull()
  })

  describe('the key cannot be read right now (null)', () => {
    const CLEARS = "canopy-web can't be reached right now. Nothing needs doing; this usually clears on its own."

    it('an active row reads On, with no reconnect prompt', async () => {
      listMyConnections.mockResolvedValue(partial({
        providers: [PROVIDER],
        connections: [conn({ state: 'active', provider_calls: true, server_use: true, server_reachable: null })],
      }))
      at('/settings')
      expect(await screen.findByText(CLEARS)).toBeTruthy()
      expect(screen.getByText('On')).toBeTruthy()
      expect(screen.queryByText(/Connect again/)).toBeNull()
      expect(screen.queryByText('Not working')).toBeNull()
      expect(screen.queryByRole('link', { name: 'Reconnect' })).toBeNull()
    })

    it('an unshared row keeps its switch on and no warning', async () => {
      listMyConnections.mockResolvedValue(partial({
        providers: [PROVIDER],
        connections: [conn({ state: 'unshared', provider_calls: true, server_use: true, server_reachable: null })],
      }))
      at('/settings')
      expect(await screen.findByText(CLEARS)).toBeTruthy()
      expect(screen.getByRole('switch', { name: 'Project screens' }).getAttribute('aria-checked')).toBe('true')
      expect(screen.queryByText(/Not shared yet/)).toBeNull()
      expect(screen.getByText(/No agents or computers can use it yet/)).toBeTruthy()
      expect(screen.queryByText(/Project screens and apps can use it/)).toBeNull()
    })
  })

  it('with no switch (no key set up), the row and the claim at the top are as they were', async () => {
    listMyConnections.mockResolvedValue(partial({
      providers: [PROVIDER],
      connections: [conn({ state: 'unshared', provider_calls: false, server_use: false, server_reachable: false })],
    }))
    at('/settings')
    expect(await screen.findByText(/Not shared yet: no agent or computer can use it/)).toBeTruthy()
    expect(screen.queryByText('Project screens')).toBeNull()
    expect(screen.queryByRole('switch')).toBeNull()
    expect(screen.getByText(/sealed to your vault key, so canopy cannot read them\. You choose/)).toBeTruthy()
  })

  it('does not claim canopy cannot read an account that has Project screens on', async () => {
    listMyConnections.mockResolvedValue(partial({
      providers: [PROVIDER],
      connections: [conn({ state: 'unshared', provider_calls: true, server_use: true, server_reachable: true })],
    }))
    at('/settings')
    expect(await screen.findByText(/so canopy cannot read them, except any with Project screens on\./)).toBeTruthy()
  })

  it('a dead sign-in says what that means where canopy-web can use one', async () => {
    listMyConnections.mockResolvedValue(partial({
      providers: [PROVIDER], connections: [conn({ provider_calls: true, needs_reconnect: true })],
    }))
    at('/settings')
    expect(await screen.findByText('Reconnect required. This sign-in stopped working, so nothing can use it until you connect it again.')).toBeTruthy()
  })

  it('an unshared row canopy-web can use says so, neutrally', async () => {
    listMyConnections.mockResolvedValue(partial({
      providers: [PROVIDER],
      connections: [conn({ state: 'unshared', provider_calls: true, server_use: true, server_reachable: true })],
    }))
    at('/settings')
    expect(await screen.findByText('Project screens and apps can use it. No agents or computers can yet.')).toBeTruthy()
    expect(screen.queryByText(/Not shared yet/)).toBeNull()
  })

  it('other unshared rows keep the warning', async () => {
    listMyConnections.mockResolvedValue(partial({
      providers: [PROVIDER],
      connections: [conn({ state: 'unshared', provider_calls: true, server_use: true, server_reachable: false })],
    }))
    at('/settings')
    expect(await screen.findByText(/Not shared yet: no agent or computer can use it/)).toBeTruthy()
  })

  it('lists what is allowed for a while, with when it ends, and ends it now', async () => {
    const grant = {
      id: 'g1', provider: 'salesforce', workspace: 'w', agent: null, for_app: '', for_app_title: null,
      account_label: 'jj@example.org', expires_at: '2026-12-02T15:00:00Z', renews: true,
    }
    const forSales = { ...grant, id: 'g2', for_app: 'w/sales', for_app_title: 'Sales' }
    listMyConnections.mockResolvedValueOnce({ providers: [PROVIDER], connections: [], temporary: [grant, forSales] })
    listMyConnections.mockResolvedValue({ providers: [PROVIDER], connections: [], temporary: [] })
    endTemporaryAccess.mockResolvedValue({ outcome: 'revoked' })
    at('/settings')
    const section = await screen.findByTestId('allowed-for-a-while')
    expect(section.textContent).toContain('Salesforce (jj@example.org)')
    expect(section.textContent).toContain('For your pages in w that are not part of an app. Ends ')
    expect(section.textContent).toContain('For the Sales app, in w. Ends ')
    fireEvent.click(screen.getAllByRole('button', { name: 'End now' })[0])
    await waitFor(() => expect(endTemporaryAccess).toHaveBeenCalledWith('g1'))
    expect(await screen.findByText('Ended. Salesforce has been told, and canopy no longer holds it.')).toBeTruthy()
    await waitFor(() => expect(screen.queryByTestId('allowed-for-a-while')).toBeNull())
  })

  it('says an account was allowed when a grant lands back here', async () => {
    listMyConnections.mockResolvedValue({ providers: [PROVIDER], connections: [], temporary: [] })
    at('/settings?connection=salesforce&status=ok')
    expect(await screen.findByText('Salesforce allowed. It is listed under Allowed for a while, with when it ends.')).toBeTruthy()
  })

  it('explains a length that cannot be allowed', async () => {
    listMyConnections.mockResolvedValue(partial({ providers: [PROVIDER], connections: [] }))
    at('/settings?connection=salesforce&status=error&reason=bad_duration')
    expect(await screen.findByText('Salesforce can be allowed for 5 minutes up to 30 days. Choose again.')).toBeTruthy()
  })
})
