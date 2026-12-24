// Canopy Vault Phase 2: the zero-knowledge vault's REST calls.
// Every body here is ciphertext, a wrap or a seal: canopy-web holds no agent
// value it can read. Its own module so the vault UI can be tested without
// dragging in ./agents.
import { apiV2, WORKSPACE_HEADER } from './client.v2'
import type { components } from './generated'
import { ApiError, unwrap } from './problem'

const pinTo = (workspace?: string) => (workspace ? { headers: { [WORKSPACE_HEADER]: workspace } } : {})

type Schemas = components['schemas']
export type VaultKeysetOut = Schemas['VaultKeysetOut']
export type ZkStateOut = Schemas['ZkStateOut']
export type ZkWrapOut = Schemas['ZkWrapOut']
export type ZkTargetOut = Schemas['ZkTargetOut']
export type ZkWrapIn = Schemas['ZkWrapIn']

/** A refused call; `.code` is the server's machine-readable `error` member.
 *  The shared `ApiError` (./problem) under its old name. */
export { ApiError as VaultApiError }

function need<T>(res: { data?: unknown; error?: unknown; response?: Response }, fallback: string): T {
  return unwrap(res, fallback) as T
}

/** The caller's keyset. A 404 (`no_vault_keyset`) is "not set up yet": its
 *  body still carries user_id, prf_input and passkeys, returned as exists:false. */
export async function getKeyset(): Promise<VaultKeysetOut> {
  const res = await apiV2.GET('/api/vault/keyset')
  const err = (res as { error?: unknown }).error as (Partial<VaultKeysetOut> & { error?: string }) | undefined
  if (res.response?.status === 404 && err?.error === 'no_vault_keyset' && err.user_id) {
    return { user_id: err.user_id, prf_input: err.prf_input ?? '', exists: false, public_jwk: null, seals: [],
             passkeys: err.passkeys ?? [], test_key: false, rsa_kid: '' } as VaultKeysetOut
  }
  return need<VaultKeysetOut>(res, 'Could not load your vault key')
}

export type AppKeyCopy = components['schemas']['AppKeyCopyOut']
export type AppKeyCopyIn = components['schemas']['AppKeyCopyIn']

/** My copy of the key of each app whose encrypted data I can open. */
export async function myAppKeys(): Promise<AppKeyCopy[]> {
  return Array.from(need<AppKeyCopy[]>(await apiV2.GET('/api/vault/app-keys'), 'Could not list the apps whose encrypted data you hold a key to'))
}

export async function putKeyset(body: { public_jwk: Record<string, unknown>; seals: Record<string, unknown>[]; replace?: boolean;
                                        succession?: { issued_at: string; sig: string };
                                        rsa?: Record<string, unknown>;
                                        app_copies?: AppKeyCopyIn[]; leave_app_data?: boolean }): Promise<VaultKeysetOut> {
  return need<VaultKeysetOut>(await apiV2.PUT('/api/vault/keyset', { body: { replace: false, ...body } as never }), 'Could not save your vault key')
}

/** Register the person's RSA-4096 key beside their vault key (no step-up: the binding is the
 *  vault key's own signature). */
export async function addRsaKey(body: { public_jwk: Record<string, unknown>; binding: Record<string, unknown>;
                                        stash?: Record<string, unknown> }): Promise<VaultKeysetOut> {
  return need<VaultKeysetOut>(await apiV2.POST('/api/vault/keyset/rsa', { body }), 'Could not save your RSA key')
}

/** `workspace`: pin the read to the agent's own workspace, for a page of another
 *  organisation (a fleet's page under /w/dimagi writing into a marshellis agent's vault). */
/** `sealedOnly` (with `values`): only the values sealed to recipients, what converting
 *  re-encrypts; canopy-web records a read of those alone. */
export async function getZkState(slug: string, values = false, workspace?: string,
                                 sealedOnly = false): Promise<ZkStateOut> {
  const query = sealedOnly ? { values, sealed_only: true } : { values }
  return need<ZkStateOut>(
    await apiV2.GET('/api/agents/{slug}/vault/zk', { params: { path: { slug }, query }, ...pinTo(workspace) }),
    'Could not load the zero-knowledge state',
  )
}

/** `expect`: compare-and-swap — hex SHA-256 of the stored value being replaced
 *  ("" = none stored); a mismatch refuses the whole PUT (409 zk_value_changed). */
type Value = { name: string; value_zk: string; expect?: string | null }

export async function enableZk(slug: string, body: { kv: number; wraps: ZkWrapIn[]; values: Value[] }): Promise<ZkStateOut> {
  return need<ZkStateOut>(await apiV2.POST('/api/agents/{slug}/vault/zk/enable', { params: { path: { slug } }, body: body as never }),
    'Could not turn on zero-knowledge')
}

export async function putZkValues(slug: string, body: { kv: number; values: Value[] }, workspace?: string) {
  return need<{ kv: number; names: string[] }>(await apiV2.PUT('/api/agents/{slug}/vault/zk/values', { params: { path: { slug } }, body, ...pinTo(workspace) }),
    'Could not save the value')
}

/** `endorsements`: the granter's vouches for those wrapped to, stored with the copies (one
 *  request for the grant). `signal`: abandon the request (a grant run's timeout). */
export async function addZkWraps(slug: string, body: { kv: number; wraps: ZkWrapIn[]; endorsements?: ZkEndorsementIn[] },
                                 workspace?: string, signal?: AbortSignal): Promise<ZkStateOut> {
  return need<ZkStateOut>(await apiV2.POST('/api/agents/{slug}/vault/zk/wraps', {
    params: { path: { slug } }, body: body as never, ...pinTo(workspace), ...(signal ? { signal } : {}) }),
    'Could not grant access')
}

/** Give MY OWN approved machine the vault key, wrapped in this browser from my own copy. */
export async function addMyZkWraps(slug: string, body: { kv: number; wraps: ZkWrapIn[] }): Promise<{ granted: number }> {
  return need<{ granted: number }>(await apiV2.POST('/api/agents/{slug}/vault/zk/wraps/mine', { params: { path: { slug } }, body: body as never }),
    'Could not give your machine access')
}

export async function rotateZk(slug: string, body: { new_kv: number; wraps: ZkWrapIn[]; values: Value[] }): Promise<ZkStateOut> {
  return need<ZkStateOut>(await apiV2.POST('/api/agents/{slug}/vault/zk/rotate', { params: { path: { slug } }, body: body as never }),
    'Could not rotate the vault key')
}

/** Tell a rotation campaign this browser is rotating one of its items now, or could not
 *  (`ZkStateOut.rotation.entry`). Best effort: the rotation itself is what counts. */
export async function reportRotationEntry(entryId: string, outcome: 'started' | 'failed', detail = ''): Promise<void> {
  await apiV2.POST('/api/crypto/rotation-entries/{entry_id}/report',
    { params: { path: { entry_id: entryId } }, body: { outcome, detail: detail.slice(0, 400) } })
}

// ---- give an agent a secret ----

export type ZkRecipientsOut = Schemas['ZkRecipientsOut']
export type ZkRecipientOut = Schemas['ZkRecipientOut']
export type ZkEndorsementOut = Schemas['ZkEndorsementOut']
export type ZkEndorsementIn = Schemas['ZkEndorsementIn']
export type SecretRequestOut = Schemas['SecretRequestOut']

/** Who a sealed value is for, and who vouched for each — canopy-web's CLAIM;
 *  verify the endorsements before sealing (`./vault/trust`). */
export async function getZkRecipients(slug: string, secretRequest?: string): Promise<ZkRecipientsOut> {
  return need<ZkRecipientsOut>(await apiV2.GET('/api/agents/{slug}/vault/zk/recipients', {
    params: { path: { slug }, query: secretRequest ? { secret_request: secretRequest } : {} } }),
  'Could not load who can read this agent')
}

export async function addZkEndorsements(slug: string, endorsements: ZkEndorsementIn[],
                                        workspace?: string): Promise<{ stored: number }> {
  return need<{ stored: number }>(await apiV2.POST('/api/agents/{slug}/vault/zk/endorsements', {
    params: { path: { slug } }, body: { endorsements }, ...pinTo(workspace) }), 'Could not confirm who can read this agent')
}

/** The agent's requests still waiting for an answer (admins only) — names and reasons, never a value. */
export async function listSecretRequests(slug: string): Promise<SecretRequestOut[]> {
  return need<SecretRequestOut[]>(await apiV2.GET('/api/agents/{slug}/secret-requests', {
    params: { path: { slug } } }), 'Could not load what the agent asked for')
}

export async function getSecretRequest(slug: string, id: string): Promise<SecretRequestOut> {
  return need<SecretRequestOut>(await apiV2.GET('/api/agents/{slug}/secret-requests/{request_id}', {
    params: { path: { slug, request_id: id } } }), 'Could not load the request')
}

export async function fulfilSecretRequest(slug: string, id: string, body: { kv: number; value_zk: string }):
    Promise<SecretRequestOut> {
  return need<SecretRequestOut>(await apiV2.PUT('/api/agents/{slug}/secret-requests/{request_id}/value', {
    params: { path: { slug, request_id: id } }, body }), 'Could not store the value')
}

// ---- vault membership ----

export type VaultMembersOut = Schemas['VaultMembersOut']
export type VaultMemberOut = Schemas['VaultMemberOut']

export async function getVaultMembers(slug: string): Promise<VaultMembersOut> {
  return need<VaultMembersOut>(await apiV2.GET('/api/agents/{slug}/vault/members', { params: { path: { slug } } }),
    'Could not load who can open this vault')
}

export async function addVaultMember(slug: string, email: string, role: 'admin' | 'member'): Promise<VaultMembersOut> {
  return need<VaultMembersOut>(await apiV2.POST('/api/agents/{slug}/vault/members', {
    params: { path: { slug } }, body: { email, role } }), 'Could not add them to the vault')
}

export async function removeVaultMember(slug: string, userId: number): Promise<VaultMembersOut> {
  return need<VaultMembersOut>(await apiV2.DELETE('/api/agents/{slug}/vault/members/{user_id}', {
    params: { path: { slug, user_id: userId } } }), 'Could not remove them from the vault')
}

export async function setVaultAgentLink(slug: string, linked: boolean): Promise<VaultMembersOut> {
  return need<VaultMembersOut>(await apiV2.PUT('/api/agents/{slug}/vault/agent-link', {
    params: { path: { slug } }, body: { linked, role: 'member' } }), 'Could not change the vault’s link to this agent')
}

// ---- what a new vault key affects (vault/newKeyImpact.ts) ----
// These two REFUSE on failure, unlike listWorkspaces (./workspaces), which answers [] and
// would read as "you hold no vaults".

export async function listMyAgentsWithVaults(limit: number): Promise<{ items: { slug: string; name: string }[]; total: number }> {
  return need(await apiV2.GET('/api/me/agents/', { params: { query: { limit } } }), 'Could not list your agents')
}

export async function listMyWorkspacesWithVaults(): Promise<{ slug: string; name: string }[]> {
  return need(await apiV2.GET('/api/workspaces/'), 'Could not list your workspaces')
}

// ---- workspace vaults (spec §4): any number per workspace, layered under an agent's own ----

export type WorkspaceVaultOut = Schemas['WorkspaceVaultOut']
export type VaultSecretUseOut = Schemas['VaultSecretUseOut']

export async function listWorkspaceVaults(slug: string): Promise<WorkspaceVaultOut[]> {
  return need<WorkspaceVaultOut[]>(await apiV2.GET('/api/workspaces/{slug}/vaults', { params: { path: { slug } } }),
    'Could not load this workspace’s vaults')
}

export async function createWorkspaceVault(slug: string, name: string, approvedJobsOnly = false): Promise<WorkspaceVaultOut> {
  return need<WorkspaceVaultOut>(await apiV2.POST('/api/workspaces/{slug}/vaults', {
    params: { path: { slug } }, body: { name, approved_jobs_only: approvedJobsOnly } }), 'Could not make the vault')
}

/** One workspace vault: its members (and why), what it serves, its secrets' names. */
export async function getWorkspaceVault(vaultId: string): Promise<WorkspaceVaultOut> {
  return need<WorkspaceVaultOut>(await apiV2.GET('/api/vaults/{vault_id}', { params: { path: { vault_id: vaultId } } }),
    'Could not load the vault')
}

export type VaultLogEntryOut = Schemas['VaultLogEntryOut']

/** A workspace vault's log, newest first: each change and each read. Never a value. Its managers only. */
export async function getWorkspaceVaultLog(vaultId: string): Promise<VaultLogEntryOut[]> {
  return need<VaultLogEntryOut[]>(await apiV2.GET('/api/vaults/{vault_id}/log', {
    params: { path: { vault_id: vaultId } } }), 'Could not load the vault’s log')
}

/** A new name for a workspace vault; its values and key copies are bound to its id, so nothing is re-sealed. */
export async function renameWorkspaceVault(vaultId: string, name: string): Promise<WorkspaceVaultOut> {
  return need<WorkspaceVaultOut>(await apiV2.PATCH('/api/vaults/{vault_id}', {
    params: { path: { vault_id: vaultId } }, body: { name } }), 'Could not rename the vault')
}

export async function deleteWorkspaceVaultSecret(vaultId: string, name: string): Promise<WorkspaceVaultOut> {
  return need<WorkspaceVaultOut>(await apiV2.DELETE('/api/vaults/{vault_id}/secrets/{name}', {
    params: { path: { vault_id: vaultId, name } } }), 'Could not delete the secret')
}

/** `dry_run` attaches nothing and answers who it would add (`adds`); attaching then takes their count. */
export async function attachWorkspaceVault(vaultId: string, to: {
  agent?: string; workspace?: string; project?: string; runner?: string; dry_run?: boolean; adds_people?: number }):
    Promise<WorkspaceVaultOut> {
  return need<WorkspaceVaultOut>(await apiV2.POST('/api/vaults/{vault_id}/attachments', {
    params: { path: { vault_id: vaultId } }, body: { dry_run: false, adds_people: 0, ...to } }), 'Could not attach the vault')
}

export async function detachWorkspaceVault(vaultId: string, attachmentId: number): Promise<WorkspaceVaultOut> {
  return need<WorkspaceVaultOut>(await apiV2.DELETE('/api/vaults/{vault_id}/attachments/{attachment_id}', {
    params: { path: { vault_id: vaultId, attachment_id: attachmentId } } }), 'Could not detach the vault')
}

export async function addWorkspaceVaultMember(vaultId: string, email: string, role: 'admin' | 'member'):
    Promise<WorkspaceVaultOut> {
  return need<WorkspaceVaultOut>(await apiV2.POST('/api/vaults/{vault_id}/members', {
    params: { path: { vault_id: vaultId } }, body: { email, role } }), 'Could not add them to the vault')
}

// A workspace vault's zero-knowledge routes take the agent vault's shapes, with the
// vault's binding id as `agent_id` — so the same operations drive either.

export async function getWorkspaceVaultZk(vaultId: string, values = false, workspace?: string): Promise<ZkStateOut> {
  return need<ZkStateOut>(await apiV2.GET('/api/vaults/{vault_id}/zk', {
    params: { path: { vault_id: vaultId }, query: { values } }, ...pinTo(workspace) }), 'Could not load the vault’s key state')
}

export async function enableWorkspaceVaultZk(vaultId: string, body: { kv: number; wraps: ZkWrapIn[]; values: Value[] }):
    Promise<ZkStateOut> {
  return need<ZkStateOut>(await apiV2.POST('/api/vaults/{vault_id}/zk/enable', {
    params: { path: { vault_id: vaultId } }, body: body as never }), 'Could not make the vault’s key')
}

export async function rotateWorkspaceVaultZk(vaultId: string,
    body: { new_kv: number; wraps: ZkWrapIn[]; values: Value[] }): Promise<ZkStateOut> {
  return need<ZkStateOut>(await apiV2.POST('/api/vaults/{vault_id}/zk/rotate', {
    params: { path: { vault_id: vaultId } }, body: body as never }), 'Could not rotate the vault’s key')
}

export async function putWorkspaceVaultValues(vaultId: string, body: { kv: number; values: Value[]; copied_from?: string }) {
  return need<{ kv: number; names: string[] }>(await apiV2.PUT('/api/vaults/{vault_id}/zk/values', {
    params: { path: { vault_id: vaultId } }, body: body as never }), 'Could not save the value')
}

export async function addWorkspaceVaultWraps(vaultId: string, body: { kv: number; wraps: ZkWrapIn[] },
                                             workspace?: string, signal?: AbortSignal): Promise<ZkStateOut> {
  return need<ZkStateOut>(await apiV2.POST('/api/vaults/{vault_id}/zk/wraps', {
    params: { path: { vault_id: vaultId } }, body: body as never, ...pinTo(workspace), ...(signal ? { signal } : {}) }),
    'Could not grant the vault’s key')
}

/** MY copy of a workspace vault's key, and MY machines waiting for one (a member's view). */
export async function getMyWorkspaceVaultZk(vaultId: string): Promise<ZkStateOut> {
  return need<ZkStateOut>(await apiV2.GET('/api/vaults/{vault_id}/zk/mine', {
    params: { path: { vault_id: vaultId } } }), 'Could not load your copy of the vault’s key')
}

/** Give MY OWN approved machine a workspace vault's key, wrapped in this browser from my own copy. */
export async function addMyWorkspaceVaultWraps(vaultId: string, body: { kv: number; wraps: ZkWrapIn[] }):
    Promise<{ granted: number }> {
  return need<{ granted: number }>(await apiV2.POST('/api/vaults/{vault_id}/zk/wraps/mine', {
    params: { path: { vault_id: vaultId } }, body: body as never }), 'Could not give your machine access')
}

export async function removeWorkspaceVaultMember(vaultId: string, userId: number): Promise<WorkspaceVaultOut> {
  return need<WorkspaceVaultOut>(await apiV2.DELETE('/api/vaults/{vault_id}/members/{user_id}', {
    params: { path: { vault_id: vaultId, user_id: userId } } }), 'Could not remove them from the vault')
}

export type VaultSetupOut = Schemas['VaultSetupOut']

/** Must this person set up a passkey and vault key before anything else? */
export async function getVaultSetup(): Promise<VaultSetupOut> {
  return need<VaultSetupOut>(await apiV2.GET('/api/vault/setup'), 'Could not check your vault key')
}

export type VaultKeeperPinsIn = Schemas['VaultKeeperPinsIn']
export type VaultKeeperPinsOut = Schemas['VaultKeeperPinsOut']

/** Store the keepers' record of an agent's vault (owner/admin, after a grant). */
export async function putAgentZkPins(slug: string, body: VaultKeeperPinsIn,
                                     workspace?: string): Promise<VaultKeeperPinsOut> {
  return need<VaultKeeperPinsOut>(await apiV2.PUT('/api/agents/{slug}/vault/zk/pins', {
    params: { path: { slug } }, body, ...pinTo(workspace) }), 'Could not record the granted keys')
}

/** Store the keepers' record of a workspace vault (owner/admin, after a grant). */
export async function putWorkspaceVaultPins(vaultId: string, body: VaultKeeperPinsIn,
                                            workspace?: string): Promise<VaultKeeperPinsOut> {
  return need<VaultKeeperPinsOut>(await apiV2.PUT('/api/vaults/{vault_id}/zk/pins', {
    params: { path: { vault_id: vaultId } }, body, ...pinTo(workspace) }), 'Could not record the granted keys')
}

// ---- an agent login's TEST vault key (apps/agents/credentials/login_test_key.py) -------------

export type TestVaultKeyOut = Schemas['TestVaultKeyOut']

export async function getTestVaultKey(slug: string): Promise<TestVaultKeyOut> {
  const res = await apiV2.GET('/api/agents/{slug}/test-vault-key', { params: { path: { slug } } })
  return need<TestVaultKeyOut>(res, 'getTestVaultKey')
}

/** Turning it on needs a passkey step-up, which `apiV2` prompts for; off never does. */
export async function setTestVaultKey(slug: string, enabled: boolean): Promise<TestVaultKeyOut> {
  const res = await apiV2.PUT('/api/agents/{slug}/test-vault-key', {
    params: { path: { slug } },
    body: { enabled },
  })
  return need<TestVaultKeyOut>(res, 'setTestVaultKey')
}

export interface VaultClientReport {
  stage: string
  method: 'passkey' | 'passphrase' | 'recovery' | 'none'
  outcome: 'ok' | 'failed' | 'cancelled' | 'unsupported'
  error?: string
  browser_prf?: boolean | null
  asked?: string[]
  secret_key_remembered?: boolean
}

/** Tell the server's log what the browser saw while unlocking or setting up the
 *  vault key. Fire-and-forget and secret-free: it never throws, so a diagnostic
 *  cannot turn a failed unlock into a second failure. The page is the path alone, never a
 *  query or fragment, and both strings are cut to the server's limits: over them the report
 *  is refused, which here would be silent. */
export function reportVaultClient(report: VaultClientReport): void {
  void (async () => {
    try {
      await apiV2.POST('/api/vault/client-report', {
        body: { asked: [], ...report, error: (report.error ?? '').slice(0, 300),
                page: window.location.pathname.slice(0, 100) } as never,
      })
    } catch {
      // diagnostics only
    }
  })()
}

// ---- someone whose vault key changed: the vaults they wait in until it is confirmed ----

export type PersonVaultWaitsOut = Schemas['PersonVaultWaitsOut']
export type VaultWaitOut = Schemas['VaultWaitOut']

/** For the confirm page: the person, their key, and every vault (in `workspace` and below) they
 *  wait in because their key changed, as far as you may see them. */
export async function getPersonVaultWaits(workspace: string, userId: number): Promise<PersonVaultWaitsOut> {
  return need<PersonVaultWaitsOut>(await apiV2.GET('/api/vault-waits/{user_id}', {
    params: { path: { user_id: userId } }, headers: { [WORKSPACE_HEADER]: workspace },
  }), 'Could not load the vaults they wait in')
}

/** The vaults I wait in until someone confirms my new vault key, in every organisation I am in. */
export async function getMyVaultWaits(): Promise<PersonVaultWaitsOut> {
  return need<PersonVaultWaitsOut>(await apiV2.GET('/api/vault-waits/mine'), 'Could not load the vaults you wait in')
}

export type MyVaultGrantsOut = Schemas['MyVaultGrantsOut']
export type MyVaultGrantOut = Schemas['MyVaultGrantOut']

/** Every vault I manage where someone or some machine waits for a copy of its key, in every
 *  organisation I am in: each with exactly what its Grant pending would wrap to. */
export async function getMyVaultGrants(): Promise<MyVaultGrantsOut> {
  return need<MyVaultGrantsOut>(await apiV2.GET('/api/vault-grants/mine'), 'Could not load the vaults waiting on you')
}

export type MyLockedValuesOut = Schemas['MyLockedValuesOut']

/** Every agent vault I manage still holding values locked to the readers of the moment they
 *  were made (`zks1`/`zks3`), not under its key: names only, by who can open each. */
export async function getMyLockedValues(): Promise<MyLockedValuesOut[]> {
  return need<Schemas['MyLockedValuesListOut']>(await apiV2.GET('/api/vault-grants/locked'),
    'Could not load the values still locked').vaults.slice()
}

// ---- an agent's request to change its own vault ----

export type CredentialChangeSealedOut = Schemas['CredentialChangeSealedOut']

/** A pending credential change's values as sealed when it was filed (ciphertext only), for
 *  someone who could approve it: their browser writes them under the vault key with the approval. */
export async function getCredentialChangeSealed(slug: string, id: number, workspace?: string):
    Promise<CredentialChangeSealedOut> {
  return need<CredentialChangeSealedOut>(await apiV2.GET('/api/agents/{slug}/credential-requests/{request_id}/sealed', {
    params: { path: { slug, request_id: id } }, ...pinTo(workspace) }), 'Could not load the request\'s values')
}
