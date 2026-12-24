// @vitest-environment jsdom
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import type { ReactElement } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { AccessLineOut, AgentDefaultsOut } from '@/api/agents'
import { makeWorkspace } from '@/testing/factories'
import { renderApp } from '@/testing/render'
import type * as AgentsApi from '@/api/agents'

const listAgentDefaults = vi.fn<typeof AgentsApi.listAgentDefaults>()
const addAgentDefault = vi.fn<typeof AgentsApi.addAgentDefault>()
const removeAgentDefault = vi.fn<typeof AgentsApi.removeAgentDefault>()
vi.mock(import('@/api/agents'), async (orig) => ({
  ...(await orig()),
  listAgentDefaults: (...a) => listAgentDefaults(...a),
  addAgentDefault: (...a) => addAgentDefault(...a),
  removeAgentDefault: (...a) => removeAgentDefault(...a),
}))

const { WorkspaceAgentDefaults } = await import('./WorkspaceAgentDefaults')

const renderDefaults = (ui: ReactElement) =>
  renderApp(ui, { workspaces: [makeWorkspace({ slug: 'connect', display_name: 'Connect', role: 'admin' })], active: 'connect' })

const LINE: AccessLineOut = {
  id: 7, scope: 'workspace', scope_workspace: 'connect', kind: 'workspace', who: 'Everyone in connect', role: 'read_only', host_site: '', include_below: false,
  user_id: null, subject_workspace: 'connect', at_least: '', domain: '', app: '', app_role: '', verified: false, manual_only: false, note: '',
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
  ({ lines, roles: ROLES, can_edit: true, can_give_write: false, ...o })

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('WorkspaceAgentDefaults', () => {
  it('lists the defaults and lets a workspace admin remove one', async () => {
    listAgentDefaults.mockResolvedValue(defaults([LINE]))
    removeAgentDefault.mockResolvedValue(undefined)
    renderDefaults(<WorkspaceAgentDefaults workspace="connect" />)
    expect((await screen.findByTestId('agent-default')).textContent).toContain('Everyone in connect')
    fireEvent.click(screen.getByRole('button', { name: 'Remove default for Everyone in connect' }))
    await waitFor(() => expect(removeAgentDefault).toHaveBeenCalledWith('connect', 7))
  })

  it('offers every role that drives the whole agent only to the workspace owner', async () => {
    listAgentDefaults.mockResolvedValue(defaults([]))
    const { unmount } = renderDefaults(<WorkspaceAgentDefaults workspace="connect" />)
    for (const name of [/editor/i, /Read & write/]) {
      expect(((await screen.findByRole('radio', { name })) as HTMLInputElement).disabled).toBe(true)
    }
    expect(((await screen.findByRole('radio', { name: /Read only/ })) as HTMLInputElement).disabled).toBe(false)
    unmount()
    listAgentDefaults.mockResolvedValue(defaults([], { can_give_write: true }))
    renderDefaults(<WorkspaceAgentDefaults workspace="connect" />)
    for (const name of [/editor/i, /Read & write/]) {
      expect(((await screen.findByRole('radio', { name })) as HTMLInputElement).disabled).toBe(false)
    }
  })

  it('adds a default and shows a refusal inline', async () => {
    listAgentDefaults.mockResolvedValue(defaults([]))
    addAgentDefault.mockRejectedValueOnce(new Error('changing a workspace\'s default access takes a workspace admin'))
    renderDefaults(<WorkspaceAgentDefaults workspace="connect" />)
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
    renderDefaults(<WorkspaceAgentDefaults workspace="connect" />)
    await screen.findByTestId('agent-default')
    expect(screen.queryByTestId('access-line-form')).toBeNull()
    expect(screen.queryByRole('button')).toBeNull()
  })
})
