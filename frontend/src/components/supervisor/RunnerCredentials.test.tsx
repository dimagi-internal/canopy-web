// @vitest-environment jsdom
//
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { RunnerCredentialEntry } from '@/api/harness'
import { renderWithRouter } from '@/testing/render'
import {
  boxLoginAccount,
  credentialWarning,
  moved,
  probeFor,
  probeLabel,
  RunnerCredentials,
  type CredentialStatus,
} from './RunnerCredentials'
import type * as HarnessApi from '@/api/harness'
import type * as VaultApi from '@/api/vault'
import { partial } from '@/testing/partial'

const api = vi.hoisted(() => ({
  getRunnerCredentialStatus: vi.fn<typeof HarnessApi.getRunnerCredentialStatus>(),
  addRunnerLogin: vi.fn<typeof HarnessApi.addRunnerLogin>(),
  renameRunnerCredential: vi.fn<typeof HarnessApi.renameRunnerCredential>(),
  removeRunnerCredential: vi.fn<typeof HarnessApi.removeRunnerCredential>(),
  orderRunnerCredentials: vi.fn<typeof HarnessApi.orderRunnerCredentials>(),
  getRunnerMint: vi.fn<typeof HarnessApi.getRunnerMint>(),
  startRunnerMint: vi.fn<typeof HarnessApi.startRunnerMint>(),
  submitRunnerMintCode: vi.fn<typeof HarnessApi.submitRunnerMintCode>(),
  createRunnerVault: vi.fn<typeof HarnessApi.createRunnerVault>(),
  addVaultedRunnerCredential: vi.fn<typeof HarnessApi.addVaultedRunnerCredential>(),
  listRunnerAccountLists: vi.fn<typeof HarnessApi.listRunnerAccountLists>(),
  shareRunnerCredentials: vi.fn<typeof HarnessApi.shareRunnerCredentials>(),
  setRunnerAccountList: vi.fn<typeof HarnessApi.setRunnerAccountList>(),
}))
vi.mock(import('@/api/harness'), () => api)
const vaultApi = vi.hoisted(() => ({ getKeyset: vi.fn<typeof VaultApi.getKeyset>(), getWorkspaceVaultZk: vi.fn<typeof VaultApi.getWorkspaceVaultZk>() }))
vi.mock(import('@/api/vault'), () => vaultApi)
const ops = vi.hoisted(() => ({
  makeWorkspaceVaultKey: vi.fn(),
  grantWorkspaceVaultPending: vi.fn(),
  sealWorkspaceVaultValue: vi.fn(),
  revealWorkspaceVaultValue: vi.fn(),
  stepUpAndUnlock: vi.fn(),
  unlockVaultKey: vi.fn(),
}))
vi.mock('@/vault/operations', () => ops)

function entry(over: Partial<RunnerCredentialEntry> & Pick<RunnerCredentialEntry, 'key' | 'kind'>): RunnerCredentialEntry {
  return { cli: 'claude-code', name: '', account: '', signed_in: false, has_value: false, in_vault: false, vault_secret: '', reported_at: null, ...over }
}

function status(credentials: RunnerCredentialEntry[]): CredentialStatus {
  return {
    credentials,
    has_claude_token: false,
    has_claude_token_secondary: false,
    has_claude_api_key: false,
    claude_token_label: '',
    claude_token_secondary_label: '',
    logins: [],
    vaults: [],
    updated_at: null,
  }
}

const LOGIN = entry({ key: 'default', kind: 'login', signed_in: true, account: 'a@dimagi.com' })
const TOKEN = entry({ key: 'tt', kind: 'token', has_value: true, name: 'ace' })
const KEY = entry({ key: 'kk', kind: 'api_key', has_value: true, name: 'ZDR org' })
const MIXED = status([KEY, LOGIN, TOKEN])

beforeEach(() => {
  api.getRunnerMint.mockResolvedValue(null)
  vaultApi.getWorkspaceVaultZk.mockResolvedValue(partial({ pending: [] }))
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  vi.restoreAllMocks()
})

describe('credentialWarning', () => {
  it('warns only when nothing on the list can run a turn', () => {
    expect(credentialWarning(status([]))).toMatch(/No working credential/)
    expect(credentialWarning(status([entry({ key: 'x', kind: 'login' })]))).toMatch(/No working credential/)
  })

  it('counts an API key — a box running on one key is not credential-less', () => {
    expect(credentialWarning(status([KEY]))).toBeNull()
  })

  it('counts a box the runner says is signed in before the list has it', () => {
    expect(credentialWarning(status([]), true)).toBeNull()
  })
})

describe('probe labels', () => {
  it('match the labels the box reports each entry under', () => {
    expect(probeLabel(LOGIN)).toBe('box-login')
    expect(probeLabel({ kind: 'login', key: 'ab12' })).toBe('box-login:ab12')
    expect(probeLabel(TOKEN)).toBe('token:tt')
    expect(probeLabel(KEY)).toBe('api-key:kk')
  })

  it('reads one probe out of the health checks', () => {
    const checks = { 'claude.probe.token:tt': { status: 'warn', detail: 'at its usage cap' } }
    expect(probeFor(checks, 'token:tt')).toEqual({ tone: 'warn', detail: 'at its usage cap' })
    expect(probeFor(checks, 'api-key:kk')).toEqual({ tone: null, detail: '' })
  })
})

describe('moved', () => {
  it('moves one key to a new place', () => {
    expect(moved(['a', 'b', 'c'], 'c', 0)).toEqual(['c', 'a', 'b'])
    expect(moved(['a', 'b', 'c'], 'a', 9)).toEqual(['b', 'c', 'a'])
  })
})

describe('boxLoginAccount', () => {
  it('reads the account out of the claude.login health check', () => {
    expect(boxLoginAccount('signed in on this box as ace@dimagi-ai.com — claude.ai connectors available'))
      .toBe('ace@dimagi-ai.com')
    expect(boxLoginAccount(undefined)).toBe('')
  })
})

/** Open the one Add button's choices, and pick `kind`. */
async function choose(kind: string) {
  fireEvent.click(await screen.findByTestId('cred-add'))
  fireEvent.click(screen.getByTestId(`cred-add-${kind}`))
}

describe('RunnerCredentials', () => {
  it('shows one list of every kind, in order, with no warning when one works', async () => {
    api.getRunnerCredentialStatus.mockResolvedValue(MIXED)
    renderWithRouter(<RunnerCredentials runnerId="r1" />)
    await screen.findByTestId('cred-list')
    expect(['kk', 'default', 'tt'].map((k) => screen.getByTestId(`cred-kind-${k}`).textContent))
      .toEqual(['API key', 'Login', 'Token'])
    expect(screen.getByTestId('cred-account-default').textContent).toBe('a@dimagi.com')
    expect(screen.getByTestId('cred-name-kk').textContent).toContain('ZDR org')
    expect(screen.queryByTestId('runner-credentials-warning')).toBeNull()
    expect(screen.queryByText(/last resort/i)).toBeNull()
  })

  it('moves any entry up or down across kinds', async () => {
    api.getRunnerCredentialStatus.mockResolvedValue(MIXED)
    api.orderRunnerCredentials.mockResolvedValue(MIXED)
    renderWithRouter(<RunnerCredentials runnerId="r1" />)
    fireEvent.click(await screen.findByTestId('cred-down-kk'))
    await waitFor(() => expect(api.orderRunnerCredentials).toHaveBeenCalledWith('r1', ['default', 'kk', 'tt']))
    // The buttons are disabled while that save is in flight: a click then is ignored.
    await waitFor(() => expect((screen.getByTestId('cred-up-tt') as HTMLButtonElement).disabled).toBe(false))
    fireEvent.click(screen.getByTestId('cred-up-tt'))
    await waitFor(() => expect(api.orderRunnerCredentials).toHaveBeenLastCalledWith('r1', ['kk', 'tt', 'default']))
  })

  it('removes an entry after confirming, and shows why when the server refuses', async () => {
    api.getRunnerCredentialStatus.mockResolvedValue(MIXED)
    api.removeRunnerCredential.mockRejectedValue(new Error("That is this runner's last token or API key."))
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    renderWithRouter(<RunnerCredentials runnerId="r1" />)
    fireEvent.click(await screen.findByTestId('cred-remove-kk'))
    await waitFor(() => expect(api.removeRunnerCredential).toHaveBeenCalledWith('r1', 'kk'))
    expect((await screen.findByTestId('runner-credentials-error')).textContent).toMatch(/last token or API key/)
  })

  it('does not remove when the confirm is declined', async () => {
    api.getRunnerCredentialStatus.mockResolvedValue(MIXED)
    vi.spyOn(window, 'confirm').mockReturnValue(false)
    renderWithRouter(<RunnerCredentials runnerId="r1" />)
    fireEvent.click(await screen.findByTestId('cred-remove-tt'))
    expect(api.removeRunnerCredential).not.toHaveBeenCalled()
  })

  it('adds every kind from one button, a token first, each saying what it is for', async () => {
    api.getRunnerCredentialStatus.mockResolvedValue({ ...status([]), vaults: [{ vault_id: 'v1', name: 'v', kv: 1 }] })
    renderWithRouter(<RunnerCredentials runnerId="r1" />)
    expect(screen.queryByTestId('cred-add-choices')).toBeNull()
    fireEvent.click(await screen.findByTestId('cred-add'))
    const choices = [...screen.getByTestId('cred-add-choices').querySelectorAll('button')]
    expect(choices.map((b) => b.dataset.testid)).toEqual(['cred-add-token', 'cred-add-api_key', 'cred-add-login'])
    expect(choices.every((b) => !b.disabled)).toBe(true)
    expect(choices[0].textContent).toContain('a token for a year')
  })

  it('offers no token or API key until the vault has a key, and says so on each', async () => {
    api.getRunnerCredentialStatus.mockResolvedValue(status([]))
    renderWithRouter(<RunnerCredentials runnerId="r1" />)
    fireEvent.click(await screen.findByTestId('cred-add'))
    for (const kind of ['token', 'api_key']) {
      const b = screen.getByTestId(`cred-add-${kind}`) as HTMLButtonElement
      expect(b.disabled).toBe(true)
      expect(b.textContent).toContain('Make the vault’s key (above) first')
    }
    expect((screen.getByTestId('cred-add-login') as HTMLButtonElement).disabled).toBe(false)
  })

  it('offers no login to a runner on an account list, saying why, before the server has to refuse it', async () => {
    api.getRunnerCredentialStatus.mockResolvedValue({
      ...status([]), vaults: [{ vault_id: 'v1', name: 'v', kv: 1 }],
      account_list: { id: 's1', name: 'jj credentials', workspace: 'dimagi', entries: [], candidates: [], runners: [], vaults: [] },
    })
    renderWithRouter(<RunnerCredentials runnerId="r1" />)
    fireEvent.click(await screen.findByTestId('cred-add'))
    const login = screen.getByTestId('cred-add-login') as HTMLButtonElement
    expect(login.disabled).toBe(true)
    expect(login.textContent).toContain('a login can’t be shared')
    expect((screen.getByTestId('cred-add-token') as HTMLButtonElement).disabled).toBe(false)
  })

  it('adds a login by starting its sign-in', async () => {
    api.getRunnerCredentialStatus.mockResolvedValue(status([]))
    api.addRunnerLogin.mockResolvedValue(status([entry({ key: 'n1', kind: 'login' })]))
    renderWithRouter(<RunnerCredentials runnerId="r1" />)
    await choose('login')
    await waitFor(() => expect(api.addRunnerLogin).toHaveBeenCalledWith('r1'))
    expect((await screen.findByTestId('cred-account-n1')).textContent).toBe('not signed in yet')
  })

  it('adds a token by starting a token sign-in straight away', async () => {
    api.getRunnerCredentialStatus.mockResolvedValue({ ...status([]), vaults: [{ vault_id: 'v1', name: 'v', kv: 1 }] })
    api.startRunnerMint.mockResolvedValue(partial({ id: 'm', status: 'requested', slot: 'token', login_key: '' }))
    renderWithRouter(<RunnerCredentials runnerId="r1" />)
    await choose('token')
    await waitFor(() => expect(api.startRunnerMint).toHaveBeenCalledWith('r1', 'token', ''))
    // The sign-in replaces the Add button until it ends or is put away.
    expect(screen.queryByTestId('cred-add')).toBeNull()
    fireEvent.click(screen.getByTestId('cred-new-token-cancel'))
    expect(await screen.findByTestId('cred-add')).toBeTruthy()
  })

  it('renames a token', async () => {
    api.getRunnerCredentialStatus.mockResolvedValue(MIXED)
    api.renameRunnerCredential.mockResolvedValue(MIXED)
    renderWithRouter(<RunnerCredentials runnerId="r1" />)
    fireEvent.click(await screen.findByTestId('cred-name-tt'))
    const input = screen.getByTestId('cred-name-input-tt')
    fireEvent.change(input, { target: { value: 'jj' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(api.renameRunnerCredential).toHaveBeenCalledWith('r1', 'tt', 'jj'))
  })

  it('offers only API keys on a sensitive-data runner: the one button is that, with no choices', async () => {
    api.getRunnerCredentialStatus.mockResolvedValue({ ...status([KEY]), vaults: [{ vault_id: 'v1', name: 'v', kv: 1 }] })
    renderWithRouter(<RunnerCredentials runnerId="r1" apiKeysOnly />)
    const add = await screen.findByTestId('cred-add')
    expect(add.textContent).toBe('+ Add API key')
    fireEvent.click(add)
    expect(screen.queryByTestId('cred-add-choices')).toBeNull()
    expect(screen.getByLabelText('API key')).toBeTruthy()
  })

  it('colours an entry by what the box last proved about it', async () => {
    api.getRunnerCredentialStatus.mockResolvedValue(MIXED)
    renderWithRouter(<RunnerCredentials runnerId="r1" healthChecks={{
      'claude.probe.token:tt': { status: 'warn', detail: 'at its usage cap — resets Monday' },
      'claude.probe.api-key:kk': { status: 'fail', detail: 'invalid key' },
    }} />)
    expect((await screen.findByTestId('cred-dot-tt')).className).toContain('text-warning')
    expect(screen.getByTestId('cred-probe-tt').textContent).toMatch(/resets Monday/)
    expect(screen.getByTestId('cred-dot-kk').className).toContain('text-destructive')
  })

  it('shows a box signed in before there was a list, as the account it reports', async () => {
    api.getRunnerCredentialStatus.mockResolvedValue(status([]))
    renderWithRouter(<RunnerCredentials runnerId="r1" signedIn signedInAs="ace@dimagi-ai.com" />)
    expect((await screen.findByTestId('cred-login-pending-adopt')).textContent).toContain('ace@dimagi-ai.com')
    expect(screen.queryByTestId('runner-credentials-warning')).toBeNull()
  })
})

describe('the runner\'s own vault', () => {
  const ME = { userId: '1' }
  const withVault = (kv: number, credentials: RunnerCredentialEntry[] = []): CredentialStatus =>
    ({ ...status(credentials), vaults: [{ vault_id: 'v1', name: 'ec2-box Claude credentials', kv }] })

  beforeEach(() => {
    vaultApi.getKeyset.mockResolvedValue(partial({ exists: true }))
    ops.stepUpAndUnlock.mockResolvedValue(ME)
    vaultApi.getWorkspaceVaultZk.mockResolvedValue(partial({ pending: [] }))
  })

  it('offers to keep the runner\'s tokens in a vault', async () => {
    api.getRunnerCredentialStatus.mockResolvedValueOnce(status([])).mockResolvedValue(withVault(0))
    api.createRunnerVault.mockResolvedValue({ vault_id: 'v1', name: 'x', kv: 0 })
    renderWithRouter(<RunnerCredentials runnerId="r1" />)
    fireEvent.click(await screen.findByTestId('runner-vault-create'))
    await waitFor(() => expect(api.createRunnerVault).toHaveBeenCalledWith('r1'))
    await screen.findByTestId('runner-vault-no-key')
  })

  it('makes the vault\'s key with one passkey touch', async () => {
    api.getRunnerCredentialStatus.mockResolvedValueOnce(withVault(0)).mockResolvedValue(withVault(1))
    renderWithRouter(<RunnerCredentials runnerId="r1" />)
    fireEvent.click(await screen.findByTestId('runner-vault-make-key'))
    await waitFor(() => expect(ops.makeWorkspaceVaultKey).toHaveBeenCalledWith('v1', ME))
    await screen.findByTestId('runner-vault')
  })

  it('lets a box waiting for its copy of the key in', async () => {
    vaultApi.getWorkspaceVaultZk.mockResolvedValue(partial({ pending: [{ kind: 'device', target: 'k1' }] }))
    api.getRunnerCredentialStatus.mockResolvedValue(withVault(1))
    renderWithRouter(<RunnerCredentials runnerId="r1" />)
    fireEvent.click(await screen.findByTestId('runner-vault-grant'))
    await waitFor(() => expect(ops.grantWorkspaceVaultPending).toHaveBeenCalledWith('v1', ME))
  })

  it('seals a pasted API key into the vault in the browser, never sending it', async () => {
    api.getRunnerCredentialStatus.mockResolvedValue(withVault(1))
    api.addVaultedRunnerCredential.mockResolvedValue({ key: 'kk', secret_name: 'anthropic-api-key:kk', vault_id: 'v1', kv: 1 })
    renderWithRouter(<RunnerCredentials runnerId="r1" />)
    await choose('api_key')
    fireEvent.change(screen.getByLabelText('Name'), { target: { value: 'ZDR org' } })
    fireEvent.change(screen.getByLabelText('API key'), { target: { value: 'sk-ant-api-1' } })
    fireEvent.click(screen.getByTestId('cred-new-api-key-save'))
    await waitFor(() => expect(ops.sealWorkspaceVaultValue).toHaveBeenCalledWith('v1', 'anthropic-api-key:kk', 'sk-ant-api-1', ME))
    expect(api.addVaultedRunnerCredential).toHaveBeenCalledWith('r1', 'api_key', 'ZDR org')
  })

  it('replaces an API key by sealing the new one into the vault, never showing the old', async () => {
    const key = entry({ key: 'kk', kind: 'api_key', has_value: true, in_vault: true, vault_secret: 'anthropic-api-key:kk' })
    api.getRunnerCredentialStatus.mockResolvedValue(withVault(1, [key]))
    renderWithRouter(<RunnerCredentials runnerId="r1" />)
    fireEvent.click(await screen.findByTestId('cred-replace-kk'))
    fireEvent.change(screen.getByLabelText('New API key'), { target: { value: 'sk-ant-new' } })
    fireEvent.click(screen.getByText('Save'))
    await waitFor(() => expect(ops.sealWorkspaceVaultValue).toHaveBeenCalledWith('v1', 'anthropic-api-key:kk', 'sk-ant-new', ME))
  })

  it('marks what the vault holds', async () => {
    const sealed = entry({ key: 'tt', kind: 'token', has_value: true, in_vault: true, vault_secret: 'claude-token:tt' })
    api.getRunnerCredentialStatus.mockResolvedValue(withVault(1, [sealed]))
    renderWithRouter(<RunnerCredentials runnerId="r1" />)
    await screen.findByTestId('cred-in-vault-tt')
  })
})


describe('a shared credential list', () => {
  const marshVault = { vault_id: 'vm', name: 'jj credentials', kv: 1 }
  const missingToken = entry({ key: 'tt', kind: 'token', has_value: false, vault_secret: 'claude-token:tt' })
  const onSet = (): CredentialStatus => ({
    ...status([missingToken]),
    vaults: [marshVault],
    account_list: {
      id: 's1', name: 'jj credentials', workspace: 'dimagi',
      entries: [{ name: 'jj max', kind: 'token' }],
      candidates: [
        { id: 'r3', name: 'free-box', workspace: 'dimagi', root: 'dimagi', new_tree: false, refusal: null },
        { id: 'r4', name: 'busy-box', workspace: 'dimagi', root: 'dimagi', new_tree: false, refusal: 'has accounts of its own: remove them first' },
      ],
      runners: [{ id: 'r1', name: 'cloud-ec2-2-marsh', workspace: 'marsh' }, { id: 'r2', name: 'dimagi-0abc', workspace: 'dimagi' }],
      vaults: [
        { vault_id: 'vd', name: 'jj credentials', workspace: 'dimagi', root: 'dimagi', kv: 1, missing: [], stale: [],
          can_read: false, can_write: false },
        { ...marshVault, workspace: 'marsh', root: 'marsh', missing: ['claude-token:tt'], stale: [],
          can_read: false, can_write: false },
      ],
    },
  })
  /** The same set, with what you could do by hand in each tree's vault. */
  const withAccess = (dimagi: Partial<{ can_read: boolean; can_write: boolean; missing: string[]; stale: string[] }>,
    marsh: Partial<{ can_read: boolean; can_write: boolean; kv: number; missing: string[]; stale: string[] }>): CredentialStatus => {
    const s = onSet()
    const [d, m] = s.account_list!.vaults
    return { ...s, account_list: { ...s.account_list!, vaults: [{ ...d, ...dimagi }, { ...m, ...marsh }] } }
  }

  it('names the list, its list, who reads it, and what this tree has no value for yet', async () => {
    api.getRunnerCredentialStatus.mockResolvedValue(onSet())
    renderWithRouter(<RunnerCredentials runnerId="r1" />)
    // A count, with the machines' names one click away: a fleet makes the list long.
    const others = await screen.findByTestId('account-list-others')
    expect(others.querySelector('summary')?.textContent).toBe('Read by this runner and 1 other')
    expect(others.textContent).toContain('dimagi-0abc')
    expect(screen.getByTestId('account-list-missing').textContent).toContain('The token: no secret in this workspace’s vault yet')
    // Each tree's vault is named and linked, this runner's first.
    expect(screen.getByTestId('account-list-vault').getAttribute('href')).toBe(`/w/marsh/vaults/${marshVault.vault_id}`)
    const dimagi = screen.getByTestId('account-list-tree-dimagi')
    expect(dimagi.textContent).toContain('Runners in dimagi use jj credentials: every secret set')
    expect(dimagi.querySelector('a')?.getAttribute('href')).toBe('/w/dimagi/vaults/vd')
    // A token with no value in this tree is one to get, not to replace.
    screen.getByText('Get a token')
  })

  it('reads one of your lists', async () => {
    api.getRunnerCredentialStatus.mockResolvedValue(status([]))
    api.listRunnerAccountLists.mockResolvedValue([onSet().account_list!])
    api.setRunnerAccountList.mockResolvedValue(onSet())
    renderWithRouter(<RunnerCredentials runnerId="r1" />)
    fireEvent.click(await screen.findByTestId('account-list-use'))
    fireEvent.change(await screen.findByTestId('account-list-pick'), { target: { value: 's1' } })
    await waitFor(() => expect(api.setRunnerAccountList).toHaveBeenCalledWith('r1', 's1'))
    await screen.findByTestId('account-list')
  })

  it('adds another runner to the list, and says why one cannot be added', async () => {
    api.getRunnerCredentialStatus.mockResolvedValue(onSet())
    api.setRunnerAccountList.mockResolvedValue(onSet())
    renderWithRouter(<RunnerCredentials runnerId="r1" />)
    const pick = await screen.findByTestId('account-list-add')
    const busy = [...pick.querySelectorAll('option')].find((o) => o.value === 'r4')!
    expect(busy.disabled).toBe(true)
    expect(busy.textContent).toContain('has accounts of its own')
    fireEvent.change(pick, { target: { value: 'r3' } })
    await waitFor(() => expect(api.setRunnerAccountList).toHaveBeenCalledWith('r3', 's1'))
  })

  describe('copying a value this tree lacks from another tree', () => {
    const ME = { userId: '1' }
    beforeEach(() => {
      vaultApi.getKeyset.mockResolvedValue(partial({ exists: true }))
      ops.stepUpAndUnlock.mockResolvedValue(ME)
      ops.revealWorkspaceVaultValue.mockResolvedValue('opened-in-browser')
      ops.sealWorkspaceVaultValue.mockResolvedValue({ kv: 1, names: ['claude-token:tt'] })
    })

    it('opens it from the tree that has it and seals it into this one, in the browser', async () => {
      api.getRunnerCredentialStatus.mockResolvedValue(withAccess({ can_read: true }, { can_write: true }))
      renderWithRouter(<RunnerCredentials runnerId="r1" />)
      const button = await screen.findByTestId('account-list-copy-claude-token:tt')
      expect(button.textContent).toBe('Copy the token from dimagi')
      expect(screen.getByTestId('account-list-missing').textContent).toContain('Copy it from another workspace below')
      fireEvent.click(button)
      // Sealed as a copy of dimagi's, so it keeps dimagi's "set at" and neither tree looks old after.
      await waitFor(() => expect(ops.sealWorkspaceVaultValue)
        .toHaveBeenCalledWith('vm', 'claude-token:tt', 'opened-in-browser', ME, 'vd'))
      expect(ops.revealWorkspaceVaultValue).toHaveBeenCalledWith('vd', 'claude-token:tt', ME)
      // Then the list is read again, so the entry shows its value.
      await waitFor(() => expect(api.getRunnerCredentialStatus).toHaveBeenCalledTimes(2))
    })

    it('says a value replaced in another tree is old here, and offers the newer one', async () => {
      api.getRunnerCredentialStatus.mockResolvedValue(
        withAccess({ can_read: true }, { can_write: true, missing: [], stale: ['claude-token:tt'] }))
      renderWithRouter(<RunnerCredentials runnerId="r1" />)
      const button = await screen.findByTestId('account-list-copy-claude-token:tt')
      expect(button.textContent).toBe('Copy the newer token from dimagi')
      expect(screen.getByTestId('account-list-stale').textContent).toContain('this workspace still has the old one')
      expect(screen.queryByTestId('account-list-missing')).toBeNull()
      fireEvent.click(button)
      await waitFor(() => expect(ops.sealWorkspaceVaultValue)
        .toHaveBeenCalledWith('vm', 'claude-token:tt', 'opened-in-browser', ME, 'vd'))
    })

    it('never offers to copy an old value over a newer one', async () => {
      // This tree holds the newer value; dimagi's is the old one.
      api.getRunnerCredentialStatus.mockResolvedValue(
        withAccess({ can_read: true, stale: ['claude-token:tt'] }, { can_write: true, missing: [] }))
      renderWithRouter(<RunnerCredentials runnerId="r1" />)
      await screen.findByTestId('account-list')
      expect(screen.queryByTestId('account-list-copy-claude-token:tt')).toBeNull()
      expect(screen.getByTestId('account-list-tree-dimagi').textContent).toContain('1 out of date')
    })

    it.each([
      ['you cannot open the other tree\'s values', withAccess({ can_read: false }, { can_write: true })],
      ['you cannot seal into this tree', withAccess({ can_read: true }, { can_write: false })],
      ['this tree has no key yet', withAccess({ can_read: true }, { can_write: true, kv: 0 })],
      ['no other tree has the value either', withAccess({ can_read: true, missing: ['claude-token:tt'] }, { can_write: true })],
    ])('offers no copy when %s', async (_why, s) => {
      api.getRunnerCredentialStatus.mockResolvedValue(s)
      renderWithRouter(<RunnerCredentials runnerId="r1" />)
      await screen.findByTestId('account-list')
      expect(screen.queryByTestId('account-list-copy-claude-token:tt')).toBeNull()
      expect(ops.revealWorkspaceVaultValue).not.toHaveBeenCalled()
    })
  })

  it('stops reading it after asking', async () => {
    api.getRunnerCredentialStatus.mockResolvedValue(onSet())
    api.setRunnerAccountList.mockResolvedValue(status([]))
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    renderWithRouter(<RunnerCredentials runnerId="r1" />)
    fireEvent.click(await screen.findByTestId('account-list-leave'))
    await waitFor(() => expect(api.setRunnerAccountList).toHaveBeenCalledWith('r1', null))
  })
})
