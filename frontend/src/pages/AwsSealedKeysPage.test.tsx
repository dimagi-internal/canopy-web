// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { generateKeyPair, jkt, openSealedValue } from '@/vault/zk'

const putSealedKey = vi.fn()
const roles = vi.fn()
const holders = vi.fn()
vi.mock('@/api/awsSealed', () => ({
  listSealedRoles: () => roles(),
  listSealedKeyHolders: () => holders(),
  putSealedKey: (...a: unknown[]) => putSealedKey(...a),
  deleteSealedKey: vi.fn(),
  getAgentMachines: vi.fn(),
}))
const unlock = vi.fn()
vi.mock('@/vault/useVaultUnlock', () => ({ useVaultUnlock: () => ({ unlock: () => unlock(), element: null }) }))

import { AwsSealedKeysPage } from './AwsSealedKeysPage'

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
    holders.mockResolvedValue([{ user_id: '7', email: 'jj@dimagi.com', public_jwk: me.publicJwk, jkt: await jkt(me.publicJwk) }])
    unlock.mockResolvedValue({ userId: '7', privateKey: me.privateKey, publicJwk: me.publicJwk, scalar: me.scalar })
    putSealedKey.mockResolvedValue({})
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
})
