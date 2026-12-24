// @vitest-environment jsdom
//
// A workspace vault's page (VaultPage.tsx): what it serves, who is in it and why, its key
// made in the browser, and — for an owner or admin — the controls. Values never appear.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { openMenu } from '@/testing/interact'
import type * as VaultApi from '@/api/vault'
import type { WorkspaceVaultOut } from '@/api/vault'
import type { ZkTargetOut } from '@/api/vault'
import type * as WorkspacesApi from '@/api/workspaces'
import { makeWorkspace } from '@/testing/factories'
import { partial } from '@/testing/partial'

const api = vi.hoisted(() => ({
  attachWorkspaceVault: vi.fn<typeof VaultApi.attachWorkspaceVault>(), detachWorkspaceVault: vi.fn<typeof VaultApi.detachWorkspaceVault>(), addWorkspaceVaultMember: vi.fn<typeof VaultApi.addWorkspaceVaultMember>(),
  removeWorkspaceVaultMember: vi.fn<typeof VaultApi.removeWorkspaceVaultMember>(), deleteWorkspaceVaultSecret: vi.fn<typeof VaultApi.deleteWorkspaceVaultSecret>(), getWorkspaceVaultZk: vi.fn<typeof VaultApi.getWorkspaceVaultZk>(),
  getMyWorkspaceVaultZk: vi.fn<typeof VaultApi.getMyWorkspaceVaultZk>(),
}))
vi.mock(import('@/api/vault'), () => api)
const ops = vi.hoisted(() => ({
  makeWorkspaceVaultKey: vi.fn(), grantWorkspaceVaultPending: vi.fn(), sealWorkspaceVaultValue: vi.fn(),
  grantMyMachinesWorkspaceVault: vi.fn(), revealWorkspaceVaultValue: vi.fn(),
}))
vi.mock('@/vault/operations', () => ops)
const dir = vi.hoisted(() => ({
  agents: [
    { slug: 'ace', name: 'Ace', workspace: 'dimagi' },
    { slug: 'otto', name: 'otto', workspace: 'connect' },
    { slug: 'stray', name: 'Stray', workspace: 'elsewhere' },
  ],
  projects: [{ id: 1, workspace: 'dimagi', handle: 'canopy-support', address: 'dimagi/canopy-support', name: 'Canopy support' }],
  people: [], labels: [],
}))
vi.mock('@/components/work/useDirectory', () => ({ useDirectory: () => dir }))
vi.mock(import('@/api/workspaces'), () => ({
  listWorkspaces: vi.fn<typeof WorkspacesApi.listWorkspaces>().mockResolvedValue([
    makeWorkspace({ slug: 'dimagi', display_name: 'Dimagi', parent: null }),
    makeWorkspace({ slug: 'connect', display_name: 'Connect', parent: 'dimagi' }),
    makeWorkspace({ slug: 'elsewhere', display_name: 'Elsewhere', parent: null }),
  ]),
}))

const { VaultMachinesTab, VaultMakeKey, VaultPeopleTab, VaultSecretsTab, VaultServedTab } = await import('./VaultTabs')
const { renderWithRouter, withRouter } = await import('@/testing/render')

const SHARED = partial<WorkspaceVaultOut>({
  vault_id: 'v1', workspace: 'dimagi', name: 'Shared', kv: 1, secrets: ['gog-oauth-client'],
  attachments: [{ id: 3, agent: null, workspace: 'dimagi' }], you: 'owner',
  holders: { has_key: true, people: ['jj@dimagi.com'], keepers: [] },
  members: [
    { user_id: 1, email: 'jj@dimagi.com', role: 'owner', sources: ['workspace_owners:dimagi'], has_vault_key: true },
    { user_id: 2, email: 'st@dimagi.com', role: 'member', sources: ['attached:ace'], has_vault_key: false },
  ],
})
const ME = { userId: '1' }

function ctx(over: Record<string, unknown> = {}) {
  return { vault: { ...SHARED, ...over } as never, onChange: vi.fn(), reload: vi.fn(), unlock: vi.fn().mockResolvedValue(ME) }
}

const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('vault page', () => {
  it('lists each kind on its own tab; its runners are machines, not on any of them', async () => {
    const c = ctx({ attachments: [
      { id: 3, agent: null, workspace: 'dimagi' }, { id: 4, agent: null, workspace: null, runner: 'r1', runner_name: 'cloud-ec2-2' },
    ] })
    renderWithRouter(
      <><VaultServedTab {...c} kind="workspaces" /><VaultServedTab {...c} kind="agents" /><VaultServedTab {...c} kind="projects" /></>,
    )
    await waitFor(() => expect(screen.getByTestId('ws-vault-serves-workspaces').textContent).toContain('Dimagi and below'))
    expect(screen.getByTestId('ws-vault-serves-agents').textContent).toContain('No agent gets this vault on its own.')
    for (const k of ['workspaces', 'agents', 'projects']) {
      expect(screen.getByTestId(`ws-vault-serves-${k}`).textContent).not.toContain('cloud-ec2-2')
    }
  })

  it('says which of a project\u2019s member agents it serves and which it cannot, and attaches "project:ws/handle"', async () => {
    api.getWorkspaceVaultZk.mockResolvedValue(partial({ pending: [] }))
    api.attachWorkspaceVault.mockResolvedValue(SHARED)
    renderWithRouter(<VaultServedTab kind="projects" {...ctx({ attachments: [
      { id: 5, agent: null, workspace: null, project: 'dimagi/canopy-support', served: ['ada', 'hal'], not_served: ['lab'],
        project_outside_tree: false },
    ] })} />)
    const row = screen.getByTestId('ws-vault-project-5').textContent
    expect(screen.getByTestId('ws-vault-serves-projects').textContent).toContain('Canopy support')
    expect(row).toContain('serves ada, hal')
    expect(row).toContain("not served (outside the vault's tree): lab")
  })

  it('lists its runners under Machines: where each key lives, its access, and Give access for that runner only', async () => {
    const waiting = partial<ZkTargetOut[]>([
      { kind: 'device', target: 'k2', public_jwk: {}, runner: 'r2', runner_name: 'demo-a' },
      { kind: 'device', target: 'k3', public_jwk: {}, runner: 'r3', runner_name: 'demo-b' },
    ])
    ops.grantWorkspaceVaultPending.mockResolvedValue({})
    api.getWorkspaceVaultZk.mockResolvedValue(partial({ pending: waiting }))
    const c = ctx({
      attachments: [
        { id: 3, agent: null, workspace: 'dimagi' },
        { id: 4, runner: 'r1', runner_name: 'cloud-ec2-2', access: 'has', key_place: 'aws-kms' },
        { id: 5, runner: 'r2', runner_name: 'demo-a', access: 'waiting', key_place: 'kms-broker' },
        { id: 6, runner: 'r3', runner_name: 'demo-b', access: 'none', key_place: '' },
      ] })
    renderWithRouter(<VaultMachinesTab {...c} />)
    expect(screen.getByTestId('ws-vault-runner-4').textContent).toContain('key held by AWS')
    expect(screen.getByTestId('ws-vault-access-4').textContent).toBe('has access')
    expect(screen.getByTestId('ws-vault-runner-5').textContent).toContain('key held by AWS')
    expect(screen.getByTestId('ws-vault-access-6').textContent).toContain('no access yet')
    fireEvent.click(screen.getByTestId('ws-vault-grant-5'))
    await waitFor(() => expect(ops.grantWorkspaceVaultPending).toHaveBeenCalled())
    const only = ops.grantWorkspaceVaultPending.mock.calls[0][2]
    expect(waiting.filter(only).map((t) => t.runner)).toEqual(['r2'])
    // The tab reloads once the grant comes back, not when it is sent.
    await waitFor(() => expect(c.reload).toHaveBeenCalled())
  })

  it('lists machines that reach it through what it serves, each with its own Give access', async () => {
    const pending = partial<ZkTargetOut[]>([
      { kind: 'member', target: 'u7', public_jwk: {}, email: 'st@dimagi.com' },
      { kind: 'device', target: 'k1', public_jwk: {}, runner: 'r1', runner_name: 'cloud-ec2-2' },
      { kind: 'device', target: 'k8', public_jwk: {}, runner: 'r8', runner_name: 'DIM-W153', label: 'DIM-W153' },
      { kind: 'device', target: 'k9', public_jwk: {}, runner: 'r9', runner_name: 'cloud-zdr-1' },
    ])
    ops.grantWorkspaceVaultPending.mockClear()
    ops.grantWorkspaceVaultPending.mockResolvedValue({})
    api.getWorkspaceVaultZk.mockResolvedValue(partial({ pending }))
    const c = ctx({ attachments: [{ id: 4, runner: 'r1', runner_name: 'cloud-ec2-2', access: 'waiting', key_place: 'aws-kms' }] })
    renderWithRouter(<VaultMachinesTab {...c} />)
    const list = await screen.findByTestId('ws-vault-waiting-machines')
    // The attached runner keeps its own row; the person is granted on the key tab.
    expect(list.textContent).toContain('DIM-W153')
    expect(list.textContent).toContain('cloud-zdr-1')
    expect(list.textContent).not.toContain('cloud-ec2-2')
    expect(screen.queryByTestId('ws-vault-waiting-u7')).toBeNull()
    fireEvent.click(screen.getByTestId('ws-vault-give-k8'))
    await waitFor(() => expect(ops.grantWorkspaceVaultPending).toHaveBeenCalled())
    const only = ops.grantWorkspaceVaultPending.mock.calls[0][2]
    expect(pending.filter(only).map((t) => t.target)).toEqual(['k8'])
    await waitFor(() => expect(screen.queryByTestId('ws-vault-waiting-k8')).toBeNull())
    expect(c.reload).toHaveBeenCalled()
  })

  it('asks again who is waiting once something new is attached', async () => {
    // Attaching a workspace is what makes the machines running its agents eligible: a list
    // read before the attach must not stay empty.
    api.getWorkspaceVaultZk.mockReset()
    api.getWorkspaceVaultZk.mockResolvedValueOnce(partial({ pending: [] })).mockResolvedValueOnce(partial({
      pending: [{ kind: 'device', target: 'k1', public_jwk: {}, runner: 'r1', runner_name: 'cloud-ec2-2-marshellis' }] }))
    const c = ctx({ attachments: [] })
    const { rerender } = renderWithRouter(<VaultMachinesTab {...c} />)
    await waitFor(() => expect(api.getWorkspaceVaultZk).toHaveBeenCalledTimes(1))
    expect(screen.queryByTestId('ws-vault-waiting-machines')).toBeNull()
    const attached = ctx({ attachments: [{ id: 31, workspace: 'marshellis', runner: null }] })
    rerender(withRouter(<VaultMachinesTab {...attached} />))
    const list = await screen.findByTestId('ws-vault-waiting-machines')
    expect(list.textContent).toContain('cloud-ec2-2-marshellis')
  })

  it('a member who holds a copy gives their OWN waiting machine access from it, never the managers\u2019 grant', async () => {
    const pending = partial<ZkTargetOut[]>([{ kind: 'device', target: 'k5', public_jwk: {}, runner: 'r5', runner_name: 'lilianna-desktop-chj4eun' }])
    ops.grantMyMachinesWorkspaceVault.mockResolvedValue(1)
    api.getMyWorkspaceVaultZk.mockResolvedValue(partial({ kv: 1, pending, wraps: [{ kind: 'member', target: '2', kv: 1 }] }))
    const c = ctx({ you: 'member', attachments: [] })
    renderWithRouter(<VaultMachinesTab {...c} />)
    const list = await screen.findByTestId('ws-vault-waiting-machines')
    expect(list.textContent).toContain('lilianna-desktop-chj4eun')
    expect(list.textContent).toContain('give them one yourself')
    expect(api.getWorkspaceVaultZk).not.toHaveBeenCalled()      // a member never reads the full state
    fireEvent.click(screen.getByTestId('ws-vault-give-k5'))
    await waitFor(() => expect(ops.grantMyMachinesWorkspaceVault).toHaveBeenCalled())
    expect(ops.grantWorkspaceVaultPending).not.toHaveBeenCalled()
    const only = ops.grantMyMachinesWorkspaceVault.mock.calls[0][2]
    expect(pending.filter(only).map((t) => t.target)).toEqual(['k5'])
    await waitFor(() => expect(screen.queryByTestId('ws-vault-waiting-k5')).toBeNull())
    expect(c.reload).toHaveBeenCalled()
  })

  it('a member with no copy sees their machine waiting, and who gives it one, with no button', async () => {
    const pending = partial<ZkTargetOut[]>([{ kind: 'device', target: 'k5', public_jwk: {}, runner: 'r5', runner_name: 'lilianna-desktop-chj4eun' }])
    api.getMyWorkspaceVaultZk.mockResolvedValue(partial({ kv: 1, pending, wraps: [] }))
    renderWithRouter(<VaultMachinesTab {...ctx({ you: 'member', attachments: [] })} />)
    const list = await screen.findByTestId('ws-vault-waiting-machines')
    expect(list.textContent).toContain('an admin of the vault, or a keeper')
    expect(screen.queryByTestId('ws-vault-give-k5')).toBeNull()
  })

  it('gives every waiting machine access at once, never a person', async () => {
    const pending = partial<ZkTargetOut[]>([
      { kind: 'device', target: 'k8', public_jwk: {}, runner: 'r8', runner_name: 'DIM-W153' },
      { kind: 'device', target: 'k9', public_jwk: {}, runner: 'r9', runner_name: 'cloud-zdr-1' },
      { kind: 'member', target: 'u7', public_jwk: {}, email: 'st@dimagi.com' },
    ])
    ops.grantWorkspaceVaultPending.mockClear()
    ops.grantWorkspaceVaultPending.mockResolvedValue({})
    api.getWorkspaceVaultZk.mockClear()
    api.getWorkspaceVaultZk.mockResolvedValue(partial({ pending }))
    renderWithRouter(<VaultMachinesTab {...ctx({ attachments: [] })} />)
    fireEvent.click(await screen.findByTestId('ws-vault-give-all-machines'))
    await waitFor(() => expect(ops.grantWorkspaceVaultPending).toHaveBeenCalled())
    const only = ops.grantWorkspaceVaultPending.mock.calls[0][2]
    expect(pending.filter(only).map((t) => t.target)).toEqual(['k8', 'k9'])
  })

  it('makes its key in the browser with one unlock', async () => {
    const c = ctx({ kv: 0 })
    renderWithRouter(<VaultMakeKey {...c} />)
    fireEvent.click(screen.getByTestId('vault-make-key'))
    await waitFor(() => expect(ops.makeWorkspaceVaultKey).toHaveBeenCalledWith('v1', ME))
    expect(c.reload).toHaveBeenCalled()
  })

  it('names who gets a copy only once they set up a vault key', () => {
    renderWithRouter(<VaultMakeKey {...ctx({ kv: 0, members: [
      { user_id: 1, email: 'lead@dimagi.com', role: 'owner', sources: [], has_vault_key: true, has_copy: false },
      { user_id: 12, email: 'amie@dimagi.com', role: 'admin', sources: [], has_vault_key: false, has_copy: false },
    ] })} />)
    expect(screen.getByTestId('vault-no-key-later').textContent).toBe(
      'amie@dimagi.com has not set up a vault key yet, so gets a copy once they do.')
  })

  it('gives an agent, project or workspace picked from real lists in the vault\u2019s tree, saying first what it gives', async () => {
    api.attachWorkspaceVault.mockResolvedValue({ ...SHARED, adds: ['ann@dimagi.com', 'bo@dimagi.com'] })
    api.getWorkspaceVaultZk.mockResolvedValue(partial({ pending: [] }))
    renderWithRouter(<VaultServedTab kind="agents" {...ctx({ attachments: [] })} />)
    expect(screen.queryByRole('textbox')).toBeNull()
    await openMenu(screen.getByLabelText('Give an agent Shared'))
    expect(await screen.findByText('Ace')).toBeTruthy()
    expect(screen.queryByText('Stray')).toBeNull()
    fireEvent.click(await screen.findByText('otto'))
    await waitFor(() => expect(api.attachWorkspaceVault).toHaveBeenCalledWith('v1', { agent: 'otto', adds_people: 2 }))
    expect(api.attachWorkspaceVault.mock.calls[0]).toEqual(['v1', { agent: 'otto', dry_run: true }])
    expect(confirm.mock.calls[0][0]).toContain('Give otto Shared?')
    expect(confirm.mock.calls[0][0]).toContain('It gets: gog-oauth-client.')
    expect(confirm.mock.calls[0][0]).toContain('2 people become members of this vault and can open it: ann@dimagi.com, bo@dimagi.com.')
    cleanup()
    renderWithRouter(<VaultServedTab kind="projects" {...ctx({ attachments: [] })} />)
    await openMenu(screen.getByLabelText('Give a project Shared'))
    fireEvent.click(await screen.findByText('Canopy support'))
    await waitFor(() => expect(api.attachWorkspaceVault).toHaveBeenCalledWith('v1', { project: 'dimagi/canopy-support', adds_people: 2 }))
    cleanup()
    renderWithRouter(<VaultServedTab kind="workspaces" {...ctx({ attachments: [] })} />)
    await openMenu(await screen.findByLabelText('Give a whole workspace Shared'))
    fireEvent.click(await screen.findByText('Connect'))
    await waitFor(() => expect(api.attachWorkspaceVault).toHaveBeenCalledWith('v1', { workspace: 'connect', adds_people: 2 }))
  })

  it('offers the key to the machines an attach leaves waiting', async () => {
    api.attachWorkspaceVault.mockResolvedValue({ ...SHARED, adds: [] })
    api.getWorkspaceVaultZk.mockResolvedValue(partial({ pending: [
      { kind: 'device', target: 'd1', runner: 'r1', runner_name: 'cloud-ec2-live', label: '' },
      { kind: 'device', target: 'd2', runner: 'r2', runner_name: 'hal-mbp', label: '' },
      { kind: 'member', target: '9', label: 'ann@dimagi.com' },
    ] }))
    const c = ctx({ attachments: [] })
    renderWithRouter(<VaultServedTab kind="agents" {...c} />)
    await openMenu(screen.getByLabelText('Give an agent Shared'))
    fireEvent.click(await screen.findByText('otto'))
    const give = await screen.findByTestId('ws-vault-give-machines')
    expect(give.textContent).toBe('Give all 2 machines access')
    fireEvent.click(give)
    await waitFor(() => expect(ops.grantWorkspaceVaultPending).toHaveBeenCalled())
    const only = ops.grantWorkspaceVaultPending.mock.calls[0][2]
    expect([{ target: 'd1' }, { target: '9' }].map(only)).toEqual([true, false])
    await waitFor(() => expect(screen.queryByTestId('ws-vault-give-machines')).toBeNull())
    expect(c.reload).toHaveBeenCalled()
  })

  it('gives nothing when the reader backs out of the confirm', async () => {
    confirm.mockReturnValueOnce(false)
    api.attachWorkspaceVault.mockResolvedValue({ ...SHARED, adds: [] })
    renderWithRouter(<VaultServedTab kind="agents" {...ctx({ attachments: [] })} />)
    await openMenu(screen.getByLabelText('Give an agent Shared'))
    fireEvent.click(await screen.findByText('otto'))
    await waitFor(() => expect(confirm).toHaveBeenCalled())
    expect(api.attachWorkspaceVault.mock.calls).toEqual([['v1', { agent: 'otto', dry_run: true }]])
  })

  it('does not offer what it already serves', async () => {
    renderWithRouter(<VaultServedTab kind="agents" {...ctx({ attachments: [{ id: 7, agent: 'ace', workspace: null }] })} />)
    expect(screen.getByTestId('ws-vault-serves-agents').textContent).toContain('Ace')
    await openMenu(screen.getByLabelText('Give an agent Shared'))
    expect(await screen.findByText('otto')).toBeTruthy()
    expect(screen.getAllByText('Ace')).toHaveLength(1)
  })

  it('names the machines holding a copy of the key', () => {
    renderWithRouter(<VaultMachinesTab {...ctx({ holders: { has_key: true, people: [], keepers: ['cloud-ec2-live'] } })} />)
    expect(screen.getByTestId('ws-vault-keepers').textContent).toContain('cloud-ec2-live')
  })

  it('says why each person is in it', () => {
    render(<VaultPeopleTab {...ctx()} />)
    expect(screen.getByTestId('ws-vault-member-1').textContent).toContain('Owner of dimagi')
    expect(screen.getByTestId('ws-vault-member-2').textContent).toContain('Full access to ace')
    expect(screen.getByTestId('ws-vault-member-2').textContent).toContain('hasn’t set up their vault key')
  })

  it('seals a secret in the browser, by name only', async () => {
    const c = ctx()
    render(<VaultSecretsTab {...c} />)
    expect(screen.getByTestId('vault-editor').textContent).toContain('gog-oauth-client')
    fireEvent.click(screen.getByTestId('vault-add'))
    fireEvent.change(screen.getByLabelText('New secret name'), { target: { value: 'OCS_TOKEN' } })
    fireEvent.change(screen.getByLabelText('New secret value'), { target: { value: 's3cret' } })
    fireEvent.submit(screen.getByLabelText('New secret name').closest('form')!)
    await waitFor(() => expect(ops.sealWorkspaceVaultValue).toHaveBeenCalledWith('v1', 'OCS_TOKEN', 's3cret', ME))
    expect(c.reload).toHaveBeenCalled()
  })

  it('loads a key file as a secret’s value, and changes an existing one', async () => {
    render(<VaultSecretsTab {...ctx()} />)
    fireEvent.click(screen.getByTestId('vault-add'))
    fireEvent.change(screen.getByLabelText('New secret name'), { target: { value: 'CWS_SERVICE_ACCOUNT_JSON' } })
    // A JSON key lands on one line (a value with a line break never reaches an agent's env);
    // the `\n` escaped inside the private key string is kept.
    const json = '{\n  "type": "service_account",\n  "private_key": "-----BEGIN-----\\nabc\\n-----END-----\\n"\n}\n'
    const flat = '{"type": "service_account","private_key": "-----BEGIN-----\\nabc\\n-----END-----\\n"}'
    fireEvent.change(screen.getByTestId('upload-new'), { target: { files: [new File([json], 'key.json')] } })
    await waitFor(() => expect((screen.getByLabelText('New secret value') as HTMLTextAreaElement).value).toBe(flat))
    expect(JSON.parse(flat)).toEqual(JSON.parse(json))
    fireEvent.submit(screen.getByLabelText('New secret name').closest('form')!)
    await waitFor(() => expect(ops.sealWorkspaceVaultValue)
      .toHaveBeenCalledWith('v1', 'CWS_SERVICE_ACCOUNT_JSON', flat, ME))
  })

  it('says when each secret changed and was last read', () => {
    const recent = new Date(Date.now() - 3 * 60_000).toISOString()
    render(<VaultSecretsTab {...ctx({ secret_rows: [{
      name: 'gog-oauth-client', updated_at: recent, updated_by: 'jj@dimagi.com', last_read_at: null, read_count: 0,
    }] })} />)
    const row = screen.getByTestId('vault-editor').textContent ?? ''
    expect(row).toContain('jj')
    expect(row).toContain('never')
    expect(row).toMatch(/\d+\s*m/)
  })

  it('names a runner credential by its entry ("ace · token 2 in dimagi credentials"), linked to where it is changed, and finds it by that name', async () => {
    renderWithRouter(<VaultSecretsTab {...ctx({
      secrets: ['claude-token:3374cda1', 'gog-oauth-client'],
      secret_rows: [
        { name: 'claude-token:3374cda1', used_by: [{ name: 'ace', kind: 'token', cli: 'claude-code', position: 2,
          list_name: 'dimagi credentials', account_list: true, runner: 'r1', runner_workspace: 'dimagi' }] },
        { name: 'gog-oauth-client', used_by: [] },
      ],
    })} />)
    const note = screen.getByTestId('vault-note-claude-token:3374cda1')
    expect(note.textContent).toBe('ace · token 2 in the shared account list dimagi credentials')
    expect(note.querySelector('a')?.getAttribute('href')).toBe('/w/dimagi/runners/r1/credentials')
    expect(screen.queryByTestId('vault-note-gog-oauth-client')).toBeNull()
    fireEvent.change(screen.getByLabelText('Search secrets'), { target: { value: 'ace' } })
    expect(screen.getByTestId('vault-row-claude-token:3374cda1')).toBeTruthy()
    expect(screen.queryByTestId('vault-row-gog-oauth-client')).toBeNull()
  })

  it('puts a pasted JSON key on one line, and leaves a PEM as it is', async () => {
    const { oneLineIfJson } = await import('@/components/vault/VaultEditor')
    expect(oneLineIfJson('{\n  "a": 1,\n  "b": [1,\n 2]\n}')).toBe('{"a": 1,"b": [1,2]}')
    const pem = '-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----'
    expect(oneLineIfJson(pem)).toBe(pem)
    expect(oneLineIfJson('plain')).toBe('plain')
  })

  it('deletes a secret through the shared table', async () => {
    api.deleteWorkspaceVaultSecret.mockResolvedValue({ ...SHARED, secrets: [] })
    const c = ctx()
    render(<VaultSecretsTab {...c} />)
    fireEvent.click(screen.getByRole('button', { name: /delete/i }))
    await waitFor(() => expect(api.deleteWorkspaceVaultSecret).toHaveBeenCalledWith('v1', 'gog-oauth-client'))
    await waitFor(() => expect(c.onChange).toHaveBeenCalled())
  })

  it('reveals a value in the browser to someone who manages the vault', async () => {
    ops.revealWorkspaceVaultValue.mockResolvedValue('{"client_id":"x"}')
    const c = ctx()
    render(<VaultSecretsTab {...c} />)
    fireEvent.click(screen.getByRole('button', { name: /reveal/i }))
    await waitFor(() => expect(ops.revealWorkspaceVaultValue).toHaveBeenCalledWith('v1', 'gog-oauth-client', ME))
    expect(await screen.findByText('{"client_id":"x"}')).toBeTruthy()
  })

  it('shows no controls to someone who only uses a vault', () => {
    renderWithRouter(<VaultServedTab kind="workspaces" {...ctx({ you: 'member' })} />)
    expect(screen.queryByTestId('ws-vault-attach-workspaces')).toBeNull()
    expect(screen.queryByTestId('ws-vault-detach-3')).toBeNull()
    cleanup()
    render(<VaultPeopleTab {...ctx({ you: 'member' })} />)
    expect(screen.queryByTestId('ws-vault-add-member')).toBeNull()
    cleanup()
    render(<VaultSecretsTab {...ctx({ you: 'member' })} />)
    expect(screen.queryByTestId('vault-add')).toBeNull()
    expect(screen.queryByRole('button', { name: /delete/i })).toBeNull()
    expect(screen.queryByRole('button', { name: /reveal/i })).toBeNull()
  })
})
