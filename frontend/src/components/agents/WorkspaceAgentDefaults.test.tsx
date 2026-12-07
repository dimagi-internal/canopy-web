// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { AccessLineOut, AgentDefaultsOut } from '@/api/agents'

const listAgentDefaults = vi.fn()
const addAgentDefault = vi.fn()
const removeAgentDefault = vi.fn()
const setMembersInherit = vi.fn()
vi.mock('@/api/agents', async (orig) => ({
  ...(await orig<typeof import('@/api/agents')>()),
  listAgentDefaults: (...a: unknown[]) => listAgentDefaults(...a),
  addAgentDefault: (...a: unknown[]) => addAgentDefault(...a),
  removeAgentDefault: (...a: unknown[]) => removeAgentDefault(...a),
  setMembersInherit: (...a: unknown[]) => setMembersInherit(...a),
}))
vi.mock('@/workspace/WorkspaceProvider', () => ({
  useWorkspace: () => ({ workspaces: [{ slug: 'connect', display_name: 'Connect', role: 'admin' }], active: 'connect', loading: false, refresh: vi.fn() }),
}))

const { WorkspaceAgentDefaults } = await import('./WorkspaceAgentDefaults')

const LINE: AccessLineOut = {
  id: 7, scope: 'workspace', scope_workspace: 'connect', kind: 'workspace', who: 'Everyone in connect', role: 'read_only', host_site: '', include_below: false,
  user_id: null, subject_workspace: 'connect', at_least: '', domain: '', verified: false, manual_only: false, note: '',
  granted_by_email: null, granted_at: null, can_edit: true, warning: '', managed: '',
}

const ROLES: AgentDefaultsOut['roles'] = [
  { role: 'owner', can: ['ask', 'drive the whole agent', 'change its skills and settings', 'configure it', 'transfer or delete it'], permissions: [], label: 'Owner', description: '', contains_write: true, defined_on: '', fixed: true },
  { role: 'admin', can: ['ask', 'drive the whole agent', 'change its skills and settings', 'configure it'], permissions: [], label: 'Admin', description: '', contains_write: true, defined_on: '', fixed: true },
  { role: 'editor', can: ['ask', 'drive the whole agent', 'change its skills and settings'], permissions: [], label: 'Editor', description: '', contains_write: true, defined_on: 'dimagi', fixed: false },
  { role: 'read_write', can: ['ask', 'drive the whole agent'], permissions: [], label: 'Read & write', description: '', contains_write: true, defined_on: 'dimagi', fixed: false },
  { role: 'read_only', can: ['ask'], permissions: [], label: 'Read only', description: '', contains_write: false, defined_on: 'dimagi', fixed: false },
]
const defaults = (lines: AccessLineOut[], o: Partial<AgentDefaultsOut> = {}): AgentDefaultsOut =>
  ({ lines, roles: ROLES, can_edit: true, can_give_write: false, members_inherit: false, ...o })

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('WorkspaceAgentDefaults', () => {
  it('lets the workspace owner turn on members inheriting agent access, off by default', async () => {
    listAgentDefaults.mockResolvedValue(defaults([], { can_give_write: true }))
    setMembersInherit.mockResolvedValue(defaults([{ ...LINE, managed: 'members_inherit', can_edit: false }],
      { can_give_write: true, members_inherit: true }))
    render(<WorkspaceAgentDefaults workspace="connect" />)
    const box = (await screen.findByRole('checkbox', { name: /Members inherit agent access/ })) as HTMLInputElement
    expect(box.checked).toBe(false)
    fireEvent.click(box)
    await waitFor(() => expect(setMembersInherit).toHaveBeenCalledWith('connect', true))
    expect((await screen.findByTestId('agent-default')).textContent).toContain('kept by "Members inherit agent access"')
    expect(screen.queryByRole('button', { name: /Remove default/ })).toBeNull()
  })

  it('shows members inheriting agent access as the owner\'s call to an admin', async () => {
    listAgentDefaults.mockResolvedValue(defaults([]))
    render(<WorkspaceAgentDefaults workspace="connect" />)
    const box = (await screen.findByRole('checkbox', { name: /Members inherit agent access/ })) as HTMLInputElement
    expect(box.disabled).toBe(true)
    expect(screen.getByTestId('members-inherit').textContent).toContain('Only a workspace owner can change it.')
  })

  it('lists the defaults and lets a workspace admin remove one', async () => {
    listAgentDefaults.mockResolvedValue(defaults([LINE]))
    removeAgentDefault.mockResolvedValue(undefined)
    render(<WorkspaceAgentDefaults workspace="connect" />)
    expect((await screen.findByTestId('agent-default')).textContent).toContain('Everyone in connect')
    fireEvent.click(screen.getByRole('button', { name: 'Remove default for Everyone in connect' }))
    await waitFor(() => expect(removeAgentDefault).toHaveBeenCalledWith('connect', 7))
  })

  it('offers every role that drives the whole agent only to the workspace owner', async () => {
    listAgentDefaults.mockResolvedValue(defaults([]))
    const { unmount } = render(<WorkspaceAgentDefaults workspace="connect" />)
    for (const name of [/editor/i, /Read & write/]) {
      expect(((await screen.findByRole('radio', { name })) as HTMLInputElement).disabled).toBe(true)
    }
    expect(((await screen.findByRole('radio', { name: /Read only/ })) as HTMLInputElement).disabled).toBe(false)
    unmount()
    listAgentDefaults.mockResolvedValue(defaults([], { can_give_write: true }))
    render(<WorkspaceAgentDefaults workspace="connect" />)
    for (const name of [/editor/i, /Read & write/]) {
      expect(((await screen.findByRole('radio', { name })) as HTMLInputElement).disabled).toBe(false)
    }
  })

  it('adds a default and shows a refusal inline', async () => {
    listAgentDefaults.mockResolvedValue(defaults([]))
    addAgentDefault.mockRejectedValueOnce(new Error('changing a workspace\'s default access takes a workspace admin'))
    render(<WorkspaceAgentDefaults workspace="connect" />)
    fireEvent.change(await screen.findByLabelText('Who'), { target: { value: 'workspace' } })
    fireEvent.click(screen.getByRole('radio', { name: /Read only/ }))
    fireEvent.click(screen.getByRole('button', { name: 'Add default' }))
    expect((await screen.findByRole('alert')).textContent).toContain('takes a workspace admin')
    addAgentDefault.mockResolvedValueOnce(LINE)
    fireEvent.click(screen.getByRole('button', { name: 'Add default' }))
    await waitFor(() =>
      expect(addAgentDefault).toHaveBeenLastCalledWith('connect', expect.objectContaining({ kind: 'workspace', workspace: 'connect', role: 'read_only' })),
    )
  })

  it('has no controls for someone who cannot manage members', async () => {
    listAgentDefaults.mockResolvedValue(defaults([{ ...LINE, can_edit: false }], { can_edit: false }))
    render(<WorkspaceAgentDefaults workspace="connect" />)
    await screen.findByTestId('agent-default')
    expect(screen.queryByTestId('access-line-form')).toBeNull()
    expect(screen.queryByRole('button')).toBeNull()
  })
})
