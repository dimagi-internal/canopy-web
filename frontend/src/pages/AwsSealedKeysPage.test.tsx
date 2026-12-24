// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { kid } from '@/vault/registry'
import { b64u, endorse, generateKeyPair, jkt, openSealedValue } from '@/vault/zk'

const putSealedKey = vi.fn<typeof AwsSealedApi.putSealedKey>()
const roles = vi.fn<typeof AwsSealedApi.listSealedRoles>()
const holders = vi.fn<typeof AwsSealedApi.listSealedKeyHolders>()
vi.mock(import('@/api/awsSealed'), () => ({
  listSealedRoles: (...a) => roles(...a),
  listSealedKeyHolders: (...a) => holders(...a),
  putSealedKey: (...a) => putSealedKey(...a),
  deleteSealedKey: vi.fn<typeof AwsSealedApi.deleteSealedKey>(),
  getAgentMachines: (...a) => getAgentMachines(...a),
}))
const getAgentMachines = vi.fn<typeof AwsSealedApi.getAgentMachines>()
const addZkEndorsements = vi.fn<typeof VaultApi.addZkEndorsements>()
const getKeyset = vi.fn<typeof VaultApi.getKeyset>()
vi.mock(import('@/api/vault'), async (real) => ({ ...(await real()), getKeyset: (...a) => getKeyset(...a), addZkEndorsements: (...a) => addZkEndorsements(...a) }))
const unlock = vi.fn()
vi.mock('@/vault/useVaultUnlock', () => ({ useVaultUnlock: () => ({ unlock: () => unlock(), element: null }) }))

import { AwsSealedKeysPage } from './AwsSealedKeysPage'
import type * as AwsSealedApi from '@/api/awsSealed'
import type * as VaultApi from '@/api/vault'
import { partial } from '@/testing/partial'

const ROLE = { role: 'labs-readwrite', role_arn: 'arn:aws:iam::1:role/labs-jj-agent-readwrite', summary: '', standing: [],
               keys: [], key_name: 'AWS_ACCESS_KEY', approvers_binding: 'aws-role:labs-readwrite', standing_bindings: {} }

beforeEach(() => localStorage.clear())
afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('AwsSealedKeysPage', () => {
  it('seals the pasted key in this browser, to you, under the seal canopy-web names, and clears the secret', async () => {
    const me = await generateKeyPair()
    roles.mockResolvedValue([ROLE])
    holders.mockResolvedValue(partial([{ user_id: '7', email: 'jj@dimagi.com', public_jwk: me.publicJwk, jkt: await jkt(me.publicJwk) }]))
    getKeyset.mockResolvedValue(partial({ user_id: '7', public_jwk: me.publicJwk }))
    unlock.mockResolvedValue({ userId: '7', privateKey: me.privateKey, publicJwk: me.publicJwk, scalar: me.scalar })
    putSealedKey.mockResolvedValue(partial({}))
    render(<AwsSealedKeysPage />)
    fireEvent.change(await screen.findByLabelText('Role'), { target: { value: 'labs-readwrite' } })
    fireEvent.change(screen.getByLabelText('Access key id'), { target: { value: 'AKIAEXAMPLEEXAMPLE12' } })
    fireEvent.change(screen.getByLabelText('Secret access key'), { target: { value: 'not-a-real-secret' } })
    fireEvent.click(screen.getByTestId('aws-sealed-seal'))
    await waitFor(() => expect(putSealedKey).toHaveBeenCalled())
    const [role, body] = putSealedKey.mock.calls[0] as [string, { access_key_id: string; value_zk: string; agent: string }]
    expect([role, body.access_key_id, body.agent]).toEqual(['labs-readwrite', 'AKIAEXAMPLEEXAMPLE12', ''])
    expect(body.value_zk).not.toContain('not-a-real-secret')
    const opened = JSON.parse(await openSealedValue(body.value_zk, 'aws-role:labs-readwrite', 'AWS_ACCESS_KEY',
                                                    'member', '7', me.privateKey))
    expect(opened).toEqual({ AccessKeyId: 'AKIAEXAMPLEEXAMPLE12', SecretAccessKey: 'not-a-real-secret' })
    // The form clears once the save comes back, a render after the call.
    await waitFor(() => expect((screen.getByLabelText('Secret access key') as HTMLInputElement).value).toBe(''))
  })

  it('a standing agent\'s machine with an RSA key nobody confirmed: shown first, then sealed to and vouched for', async () => {
    const me = await generateKeyPair()
    const box = await generateKeyPair()
    const target = await jkt(box.publicJwk)
// Sealed to, never opened here: any 4096-bit odd modulus serves as the public key.
    const publicJwk = { kty: 'RSA' as const, n: b64u(new Uint8Array(512).fill(0xff)), e: 'AQAB' }
    const rsa = { publicJwk, kid: await kid(publicJwk) }
    roles.mockResolvedValue([{ ...ROLE, standing: ['ada'], standing_bindings: { ada: 'aws-role:labs-readwrite@ada' } }])
    holders.mockResolvedValue([])
    getAgentMachines.mockResolvedValue(partial({
      agent: 'ada', agent_id: '5', kv: 0, declared: [], stored: [],
      recipients: [{ kind: 'device', target, label: 'fleet-1 · key', public_jwk: box.publicJwk, key_jkt: target, rsa_public_jwk: rsa.publicJwk,
                     rsa_kid: rsa.kid, kem_algs: ['rsa-oaep-4096', 'ecdh-es'], reads_v3: true }],
      endorsements: [{ ...(await endorse(me.scalar, me.publicJwk, '5', 'device', target, box.publicJwk)), by: '7',
                       by_email: 'jj@dimagi.com', by_public_jwk: me.publicJwk }],
    }))
    getKeyset.mockResolvedValue(partial({ user_id: '7', public_jwk: me.publicJwk }))
    unlock.mockResolvedValue({ userId: '7', privateKey: me.privateKey, publicJwk: me.publicJwk, scalar: me.scalar })
    putSealedKey.mockResolvedValue(partial({}))
    addZkEndorsements.mockResolvedValue({ stored: 1 })
    render(<AwsSealedKeysPage />)
    fireEvent.change(await screen.findByLabelText('Role'), { target: { value: 'labs-readwrite' } })
    fireEvent.change(screen.getByLabelText('Sealed to'), { target: { value: 'ada' } })
    fireEvent.change(screen.getByLabelText('Access key id'), { target: { value: 'AKIAEXAMPLEEXAMPLE12' } })
    fireEvent.change(screen.getByLabelText('Secret access key'), { target: { value: 'not-a-real-secret' } })
    fireEvent.click(screen.getByTestId('aws-sealed-seal'))
    fireEvent.click(await screen.findByTestId('confirm-machine-keys-accept'))
    await waitFor(() => expect(addZkEndorsements).toHaveBeenCalled())
    expect((putSealedKey.mock.calls[0][1] as { value_zk: string }).value_zk.startsWith('zks3:')).toBe(true)
    expect(unlock).toHaveBeenCalledTimes(1)   // asked before the touch, so one touch in all
    expect(addZkEndorsements.mock.calls[0]).toMatchObject(['ada', [{ kind: 'device', target: rsa.kid, v: 3 }]])
  })
})
