// @vitest-environment jsdom
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { enabled } from '@/testing/interact'
import { makeWorkspace } from '@/testing/factories'
import { renderApp } from '@/testing/render'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { AccessLineOut, AccessListOut, AgentAccessOut } from '@/api/agents'
import type * as AgentsApi from '@/api/agents'

const getAccessList = vi.fn<typeof AgentsApi.getAccessList>()
const getAgentAccess = vi.fn<typeof AgentsApi.getAgentAccess>()
const addAccessLine = vi.fn<typeof AgentsApi.addAccessLine>()
const changeAccessLine = vi.fn<typeof AgentsApi.changeAccessLine>()
const removeAccessLine = vi.fn<typeof AgentsApi.removeAccessLine>()
const setInheritWorkspaceDefaults = vi.fn<typeof AgentsApi.setInheritWorkspaceDefaults>()
const setAcceptTreeMembers = vi.fn<typeof AgentsApi.setAcceptTreeMembers>()
vi.mock(import('@/api/agents'), async (orig) => ({
  ...(await orig()),
  getAccessList: (...a) => getAccessList(...a),
  getAgentAccess: (...a) => getAgentAccess(...a),
  addAccessLine: (...a) => addAccessLine(...a),
  changeAccessLine: (...a) => changeAccessLine(...a),
  removeAccessLine: (...a) => removeAccessLine(...a),
  setInheritWorkspaceDefaults: (...a) => setInheritWorkspaceDefaults(...a),
  setAcceptTreeMembers: (...a) => setAcceptTreeMembers(...a),
}))

const { AgentAccessList } = await import('./AgentAccessList')

const line = (o: Partial<AccessLineOut>): AccessLineOut => ({
  id: 1, scope: 'agent', scope_workspace: null, kind: 'person', who: 'ann@dimagi.com', role: 'read_write', host_site: '', include_below: false, user_id: 9,
  subject_workspace: null, at_least: '', domain: '', app: '', app_role: '', verified: true, manual_only: false, note: '',
  granted_by_email: null, granted_at: null, can_edit: true, warning: '', managed: '', ...o,
})

const LIST = (o: Partial<AccessListOut> = {}): AccessListOut => ({
  inherit_workspace_defaults: true,
  accept_tree_members: false,
  tree_root: 'dimagi',
  can_edit: true,
  host_sites: [],
  lines: [
    line({ id: 1, who: 'ann@dimagi.com', role: 'read_write' }),
    line({ id: 2, kind: 'domain', who: 'Anyone at @partner.org (verified)', role: 'read_only', domain: 'partner.org' }),
    line({ id: 4, kind: 'person', who: 'cy@dimagi.com', role: '', host_site: 'connect' }),
    line({ id: 3, scope: 'workspace', scope_workspace: 'dimagi', kind: 'workspace', who: 'Everyone in dimagi or any workspace below it', role: 'read_only', include_below: true, can_edit: false }),
  ],
  implicit: [
    { who: 'op@dimagi.com', role: 'owner', why: 'Owns this agent' },
    { who: 'boss@dimagi.com', role: 'admin', why: 'Owns the workspace' },
  ],
  roles: [
    { role: 'owner', can: ['ask', 'drive the whole agent', 'transfer or delete it'], permissions: [], label: 'Owner', description: '', contains_write: true, defined_on: '', fixed: true },
    { role: 'admin', can: ['ask', 'drive the whole agent', 'configure it'], permissions: [], label: 'Admin', description: '', contains_write: true, defined_on: '', fixed: true },
    { role: 'editor', can: ['ask', 'drive the whole agent', 'change its skills'], permissions: [], label: 'Editor', description: '', contains_write: true, defined_on: 'dimagi', fixed: false },
    { role: 'read_write', can: ['ask', 'drive the whole agent'], permissions: [], label: 'Read & write', description: '', contains_write: true, defined_on: 'dimagi', fixed: false },
    { role: 'read_only', can: ['ask'], permissions: [], label: 'Read only', description: '', contains_write: false, defined_on: 'dimagi', fixed: false },
  ],
  ...o,
})

const ROSTER = {
  members: [
    { user_id: 1, email: 'op@dimagi.com', name: 'Op', workspace_role: 'editor', agent_role: 'owner', basis: 'Owns this agent', granted_at: null, access: 'full', profiles: [], manual_only: false, may_request_auto: false, role: 'owner', source: 'owner', via: 'Owns this agent' },
    { user_id: 4, email: 'ed@dimagi.com', name: 'Ed', workspace_role: 'editor', agent_role: 'member', basis: 'Workspace member', granted_at: null, access: 'full', profiles: [], manual_only: true, may_request_auto: false, role: 'editor', source: 'workspace-editor', via: 'The role this workspace gives an editor' },
    { user_id: 6, email: 'no@partner.org', name: 'No', workspace_role: 'viewer', agent_role: 'member', basis: 'Workspace member', granted_at: null, access: 'none', profiles: [], manual_only: false, may_request_auto: false, role: null, source: '', via: '' },
  ],
  slack_enabled: false,
} as unknown as AgentAccessOut

function show() {
  return renderApp(<AgentAccessList agentSlug="ace" agentName="Ace" workspace="connect" canManageAdmins />, {
    workspaces: [
      makeWorkspace({ slug: 'connect', display_name: 'Connect', role: 'admin' }),
      makeWorkspace({ slug: 'dimagi', display_name: 'Dimagi', role: 'viewer' }),
    ],
    active: 'connect',
  })
}

beforeEach(() => {
  getAccessList.mockResolvedValue(LIST())
  getAgentAccess.mockResolvedValue(ROSTER)
})
afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('AgentAccessList', () => {
  it('says the roles in plain words, lowest first, from the server', async () => {
    show()
    const legend = await screen.findByTestId('access-legend')
    expect(legend.textContent).toBe(
      'Read onlycan ask' + 'Read & writecan ask, drive the whole agent' +
        'Editorcan ask, drive the whole agent, change its skills' +
        'Agent admincan ask, drive the whole agent, configure it' +
        'Ownercan ask, drive the whole agent, transfer or delete it',
    )
    expect(legend.textContent).not.toMatch(/viewer|user/i
    )
  })

  it('lists the owner and admins as read-only, its own lines as editable, and inherited ones as set elsewhere', async () => {
    show()
    const implicit = await screen.findAllByTestId('access-line-implicit')
    expect(implicit.map((r) => r.textContent)).toEqual([
      'op@dimagi.comOwnerOwns this agent · not a line, cannot be removed here',
      'boss@dimagi.comAgent adminOwns the workspace · not a line, cannot be removed here',
    ])
    const own = screen.getAllByTestId('access-line')
    expect(own).toHaveLength(3)
    expect((within(own[0]).getByLabelText('Role for ann@dimagi.com') as HTMLSelectElement).value).toBe('read_write')
    // a line that opens one host site says so, and has no role to change or approval gate to flip
    expect(own[2].textContent).toContain('Only the “connect” host site')
    expect(within(own[2]).queryByRole('combobox')).toBeNull()
    const inherited = screen.getByTestId('access-line-inherited')
    expect(inherited.textContent).toContain('Everyone in dimagi or any workspace below it')
    expect(inherited.textContent).toContain('set on dimagi')
    expect(within(inherited).queryByRole('button')).toBeNull()
    expect(within(inherited).queryByRole('combobox')).toBeNull()
    expect(within(inherited).getByRole('link', { name: 'change there' }).getAttribute('href')).toBe('/w/dimagi/settings/members')
    // never the raw words
    expect(document.body.textContent).not.toMatch(/manual_only|subject_key/)
  })

  it('lets an agent admin accept members from across its workspace tree, off by default', async () => {
    setAcceptTreeMembers.mockResolvedValue(LIST({ accept_tree_members: true }))
    show()
    const box = (await screen.findByRole('switch', { name: /Accept members from across the dimagi tree/ })) as HTMLInputElement
    expect(box.getAttribute('aria-checked')).toBe('false')
    fireEvent.click(box)
    await waitFor(() => expect(setAcceptTreeMembers).toHaveBeenCalledWith('ace', true))
  })

  it('shows a line the tree setting keeps without the controls to change it', async () => {
    getAccessList.mockResolvedValue(LIST({
      accept_tree_members: true,
      lines: [line({ id: 9, kind: 'workspace', who: 'Everyone in dimagi or any workspace below it (the agent accepts members from across its workspace tree)', role: 'read_write', include_below: true, can_edit: false, managed: 'tree_members' })],
    }))
    show()
    const row = (await screen.findAllByTestId('access-line'))[0]
    expect(within(row).queryByRole('button', { name: /^Remove / })).toBeNull()
  })

  it('changes a role, flips the approval flag, and removes a line', async () => {
    changeAccessLine.mockResolvedValue(line({}))
    removeAccessLine.mockResolvedValue(undefined)
    show()
    const row = (await screen.findAllByTestId('access-line'))[0]
    fireEvent.change(within(row).getByLabelText('Role for ann@dimagi.com'), { target: { value: 'editor' } })
    await waitFor(() => expect(changeAccessLine).toHaveBeenCalledWith('ace', 1, { role: 'editor' }))
    fireEvent.click(await enabled(within(row).getByLabelText('Needs approval before anything goes out for ann@dimagi.com')))
    await waitFor(() => expect(changeAccessLine).toHaveBeenCalledWith('ace', 1, { manual_only: true }))
    fireEvent.click(await enabled(within(row).getByRole('button', { name: 'Remove ann@dimagi.com' })))
    await waitFor(() => expect(removeAccessLine).toHaveBeenCalledWith('ace', 1))
    await waitFor(() => expect(getAccessList.mock.calls.length).toBeGreaterThan(3))
  })

  it('does not let an address-only line be raised to a role that drives the whole agent', async () => {
    show()
    const row = (await screen.findAllByTestId('access-line'))[1]
    for (const name of ['Editor', 'Read & write']) {
      expect((within(row).getByRole('option', { name }) as HTMLOptionElement).disabled).toBe(true)
    }
    expect((within(row).getByRole('option', { name: 'Read only' }) as HTMLOptionElement).disabled).toBe(false)
  })

  it('adds a person by email', async () => {
    addAccessLine.mockResolvedValue(line({}))
    show()
    await screen.findByTestId('access-line-form')
    fireEvent.change(screen.getByLabelText('Their email'), { target: { value: 'new@dimagi.com' } })
    // Nothing is pre-selected (read only turns on asking): Add waits for a choice.
    expect((screen.getByRole('button', { name: 'Add' }) as HTMLButtonElement).disabled).toBe(true)
    expect(screen.queryAllByRole('radio').some((r) => (r as HTMLInputElement).checked)).toBe(false)
    fireEvent.click(screen.getByRole('radio', { name: /Read & write/ }))
    fireEvent.click(within(screen.getByTestId('access-line-form')).getByLabelText('Needs approval before anything goes out'))
    fireEvent.click(screen.getByRole('button', { name: 'Add' }))
    await waitFor(() =>
      expect(addAccessLine).toHaveBeenCalledWith('ace', expect.objectContaining({
        kind: 'person', role: 'read_write', email: 'new@dimagi.com', manual_only: true,
      })),
    )
    await waitFor(() => expect((screen.getByLabelText('Their email') as HTMLInputElement).value).toBe(''))
  })

  it('shows the server’s advice when the line it added can never match as written', async () => {
    addAccessLine.mockResolvedValue(line({ warning: 'Mail from no-dmarc.example can never prove who sent it' }))
    show()
    fireEvent.change(await screen.findByLabelText('Who'), { target: { value: 'domain' } })
    fireEvent.change(screen.getByLabelText('Email domain'), { target: { value: 'no-dmarc.example' } })
    fireEvent.click(screen.getByRole('radio', { name: /Read only/ }))
    fireEvent.click(screen.getByRole('button', { name: 'Add' }))
    expect((await screen.findByTestId('access-line-warning')).textContent).toContain('can never prove who sent it')
  })

  it('adds everyone in a workspace at least a workspace role, at a domain', async () => {
    addAccessLine.mockResolvedValue(line({}))
    show()
    fireEvent.change(await screen.findByLabelText('Who'), { target: { value: 'workspace' } })
    fireEvent.change(screen.getByLabelText('Workspace'), { target: { value: 'dimagi' } })
    fireEvent.change(screen.getByLabelText('Which people'), { target: { value: 'editor' } })
    fireEvent.change(screen.getByLabelText('Only addresses at this domain'), { target: { value: 'dimagi.com' } })
    fireEvent.click(screen.getByLabelText('or any workspace below it'))
    fireEvent.click(screen.getByRole('radio', { name: /editor/i }))
    fireEvent.click(screen.getByRole('button', { name: 'Add' }))
    await waitFor(() =>
      expect(addAccessLine).toHaveBeenCalledWith('ace', expect.objectContaining({
        kind: 'workspace', workspace: 'dimagi', at_least: 'editor', domain: 'dimagi.com', role: 'editor',
        include_below: true,
      })),
    )
  })

  it('adds one host site, picked from the agent\'s own, instead of a role', async () => {
    addAccessLine.mockResolvedValue(line({}))
    getAccessList.mockResolvedValue(LIST({ host_sites: [{ name: 'canopy', site: 'canopy-web' }, { name: 'connect', site: 'connect-labs' }] }))
    show()
    fireEvent.change(await screen.findByLabelText('Their email'), { target: { value: 'cy@dimagi.com' } })
    fireEvent.click(screen.getByRole('radio', { name: /One host site/ }))
    expect(screen.queryByLabelText('Internal name of the site')).toBeNull()          // no free-text name
    expect((screen.getByRole('button', { name: 'Add' }) as HTMLButtonElement).disabled).toBe(true)   // needs a pick
    const pick = screen.getByLabelText('Host site') as HTMLSelectElement
    expect([...pick.options].map((o) => o.value)).toEqual(['', 'canopy', 'connect'])
    expect([...pick.options].map((o) => o.textContent)).toEqual(['Pick a site…', 'canopy-web', 'connect-labs'])
    fireEvent.change(pick, { target: { value: 'connect' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add' }))
    await waitFor(() =>
      expect(addAccessLine).toHaveBeenCalledWith('ace', expect.objectContaining({
        kind: 'person', host_site: 'connect', email: 'cy@dimagi.com', manual_only: false,
      })),
    )
    expect(addAccessLine.mock.calls[0][1].role).toBeUndefined()
  })

  it('disables roles that drive the whole agent for a domain or a known visitor, and clears them', async () => {
    show()
    fireEvent.change(await screen.findByLabelText('Who'), { target: { value: 'workspace' } })
    fireEvent.click(screen.getByRole('radio', { name: /editor/i }))
    expect((screen.getByRole('radio', { name: /editor/i }) as HTMLInputElement).checked).toBe(true)
    for (const kind of ['domain', 'contact']) {
      fireEvent.change(screen.getByLabelText('Who'), { target: { value: kind } })
      expect((screen.getByRole('radio', { name: /editor/i }) as HTMLInputElement).disabled).toBe(true)
      expect((screen.getByRole('radio', { name: /Read & write/ }) as HTMLInputElement).disabled).toBe(true)
      expect((screen.getByRole('radio', { name: /Read only/ }) as HTMLInputElement).disabled).toBe(false)
      expect((screen.getByRole('radio', { name: /editor/i }) as HTMLInputElement).checked).toBe(false)
    }
  })

  it("shows the server's refusal next to the form", async () => {
    const { ApiError } = await import('@/api/problem')
    addAccessLine.mockRejectedValue(new ApiError(422, 'no such person among the workspaces you can see', undefined))
    show()
    fireEvent.change(await screen.findByLabelText('Their email'), { target: { value: 'nobody@x.org' } })
    fireEvent.click(screen.getByRole('radio', { name: /Read only/ }))
    fireEvent.click(screen.getByRole('button', { name: 'Add' }))
    const form = screen.getByTestId('access-line-form')
    expect((await within(form).findByRole('alert')).textContent).toBe('no such person among the workspaces you can see')
  })

  it('toggles taking the workspace defaults', async () => {
    setInheritWorkspaceDefaults.mockResolvedValue(LIST({ inherit_workspace_defaults: false }))
    show()
    const box = (await screen.findByLabelText(/Also take Connect.s default access/)) as HTMLInputElement
    expect(box.getAttribute('aria-checked')).toBe('true')
    fireEvent.click(box)
    await waitFor(() => expect(setInheritWorkspaceDefaults).toHaveBeenCalledWith('ace', false))
  })

  it('draws what each person gets now from the roster, in words', async () => {
    show()
    fireEvent.click(await screen.findByTestId('agent-access-show-all'))
    const rows = await screen.findAllByTestId('agent-access-row')
    expect(rows).toHaveLength(3)
    const ed = rows.find((r) => r.textContent?.includes('ed@dimagi.com')) as HTMLElement
    expect(ed.textContent).toContain('Editor')
    expect(ed.textContent).toContain('A workspace editor: every run needs approval')
    const no = rows.find((r) => r.textContent?.includes('no@partner.org')) as HTMLElement
    expect(no.textContent).toContain('No access')
    expect(screen.queryAllByRole('combobox', { name: /Change role/ })).toHaveLength(0)
  })

  it('is read-only for someone who is not an agent admin', async () => {
    getAccessList.mockResolvedValue(LIST({ can_edit: false }))
    show()
    await screen.findAllByTestId('access-line')
    expect(screen.queryByTestId('access-line-form')).toBeNull()
    expect(screen.queryByLabelText('Role for ann@dimagi.com')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Remove ann@dimagi.com' })).toBeNull()
    expect((screen.getByLabelText(/Also take Connect/) as HTMLInputElement).disabled).toBe(true)
  })
})
