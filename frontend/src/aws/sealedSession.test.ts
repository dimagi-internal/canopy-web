// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { AwsSealing } from '@/api/awsSealed'
import type { VaultKeysetOut } from '@/api/vault'
import type { Unlocked } from '@/vault/userKey'
import { endorse, generateKeyPair, jkt, openSealedValue, sealValue } from '@/vault/zk'
import { approveSealedGrant, SealedSessionError, type ApproveDeps } from './sealedSession'

const OK = `<AssumeRoleResponse><AssumeRoleResult><Credentials><AccessKeyId>ASIAMINTED</AccessKeyId>
<SecretAccessKey>s</SecretAccessKey><SessionToken>t</SessionToken><Expiration>2030-01-01T01:00:00Z</Expiration>
</Credentials></AssumeRoleResult></AssumeRoleResponse>`

// Real keys: the approver's vault key, a machine's key they vouched for (or someone else did), the
// role key sealed to the approver. The passkey and the network are the only fakes.
async function world(opts: { endorsedBy?: 'me' | 'stranger' | 'nobody'; prf?: boolean; limits?: string[] | null; policy?: string } = {}) {
  const me = await generateKeyPair()
  const stranger = await generateKeyPair()
  const machine = await generateKeyPair()
  const agentId = '42'
  const machineJkt = await jkt(machine.publicJwk)
  const unlocked = { userId: '7', privateKey: me.privateKey, publicJwk: me.publicJwk, scalar: me.scalar } as Unlocked
  const endorser = opts.endorsedBy === 'stranger' ? stranger : me
  const endorsements = opts.endorsedBy === 'nobody' ? [] : [{
    ...(await endorse(endorser.scalar, endorser.publicJwk, agentId, 'device', machineJkt, machine.publicJwk)),
    by: opts.endorsedBy === 'stranger' ? '9' : '7', by_email: opts.endorsedBy === 'stranger' ? 'bo@dimagi.com' : 'jj@dimagi.com',
    by_public_jwk: endorser.publicJwk,
  }]
  const key = await sealValue(JSON.stringify({ AccessKeyId: 'AKIAROLEKEY', SecretAccessKey: 'role-secret' }),
                              'aws-role:labs-readwrite', 'AWS_ACCESS_KEY', 0,
                              [{ kind: 'member', target: '7', publicJwk: me.publicJwk }])
  const sealing = {
    grant: 5, role: 'labs-readwrite', key_value_zk: key, key_binding: 'aws-role:labs-readwrite', key_name: 'AWS_ACCESS_KEY',
    kv: 0, session_binding: 'aws-grant:5', session_name: 'AWS_SESSION', grant_expires_at: null,
    ...(opts.limits === null ? {} : { limits: opts.limits ?? [] }),
    sts: { role_arn: 'arn:aws:iam::1:role/labs-jj-agent-readwrite', role_session_name: 'canopy-ace',
           source_identity: 'canopy-agent-ace', tags: [{ Key: 'agent', Value: 'ace' }], duration_seconds: 3600,
           region: 'us-east-1', ...(opts.policy ? { policy: opts.policy } : {}) },
    machines: { agent: 'ace', agent_id: agentId, kv: 0, declared: [], stored: [], endorsements,
                recipients: [{ kind: 'device', target: machineJkt, label: 'box', public_jwk: machine.publicJwk,
                               key_jkt: machineJkt }] },
  } as unknown as AwsSealing
  const ks = { exists: true, user_id: '7', public_jwk: me.publicJwk, prf_input: 'cHJm',
               seals: opts.prf === false ? [{ alg: '2skd' }] : [{ alg: 'prf', cred: 'cred-1' }] } as unknown as VaultKeysetOut
  const order: string[] = []
  const fetcher = vi.fn(async () => { order.push('sts'); return new Response(OK) })
  const deps: ApproveDeps = {
    keyset: async () => ks,
    sealing: async () => sealing,
    unlockByPassphrase: async () => { order.push('passphrase'); return unlocked },
    begin: vi.fn(async () => { order.push('begin'); return { challenge: `c${order.length}` } }),
    touch: vi.fn(async (o: Record<string, unknown>) => {
      order.push('touch')
      return { cred: 'cred-1', prf: new Uint8Array(32), credential: { id: 'cred-1', challenge: o.challenge } }
    }),
    unlock: vi.fn(async () => { order.push('unlock'); return opts.prf === false ? null : unlocked }),
    finish: vi.fn<NonNullable<ApproveDeps['finish']>>(async () => {
      order.push('finish'); return { id: 9, status: 'done' } as never
    }),
    fetcher: fetcher as unknown as typeof fetch,
  }
  return { deps, order, fetcher, machine, machineJkt }
}

beforeEach(() => localStorage.clear())

describe('approving a sealed AWS grant', () => {
  it('is one passkey touch: it approves, opens the vault key, and the approval carries the sealed session', async () => {
    const w = await world()
    const out = await approveSealedGrant(9, 'ok', new Set(), w.deps)
    expect(out.kind).toBe('approved')
    expect(w.order).toEqual(['begin', 'touch', 'unlock', 'sts', 'finish'])
    expect(w.deps.touch).toHaveBeenCalledTimes(1)
    // The touch asks only the passkeys that open the vault key, for the PRF output too.
    expect(vi.mocked(w.deps.touch!).mock.calls[0][1]).toBe('cHJm')
    expect(vi.mocked(w.deps.touch!).mock.calls[0][2]).toEqual({ allow: ['cred-1'] })
    // STS was signed with the ROLE key the vault opened.
    expect((w.fetcher.mock.calls[0] as unknown[])[0]).toBe('https://sts.amazonaws.com/')
    // The approval is the same touch's assertion, with the session sealed to the vouched machine only.
    const [id, credential, body] = vi.mocked(w.deps.finish!).mock.calls[0] as [number, Record<string, unknown>, { comment: string; attachment: { value_zk: string; expires_at: string } }]
    expect([id, credential.id, body.comment, body.attachment.expires_at]).toEqual([9, 'cred-1', 'ok', '2030-01-01T01:00:00Z'])
    const opened = JSON.parse(await openSealedValue(body.attachment.value_zk, 'aws-grant:5', 'AWS_SESSION', 'device',
                                                    w.machineJkt, w.machine.privateKey))
    expect(opened).toMatchObject({ AccessKeyId: 'ASIAMINTED', SessionToken: 't' })
    expect(body.attachment.value_zk).not.toContain('role-secret')
  })

  it('asks about people not trusted yet before any challenge or touch', async () => {
    const w = await world({ endorsedBy: 'stranger' })
    const first = await approveSealedGrant(9, '', new Set(), w.deps)
    expect(first).toMatchObject({ kind: 'trust', people: [{ email: 'bo@dimagi.com' }] })
    expect(w.order).toEqual([])
    expect((await approveSealedGrant(9, '', new Set(['9']), w.deps)).kind).toBe('approved')
  })

  it('never seals to a machine nobody vouched for, and touches nothing', async () => {
    const w = await world({ endorsedBy: 'nobody' })
    await expect(approveSealedGrant(9, '', new Set(), w.deps)).rejects.toBeInstanceOf(SealedSessionError)
    expect(w.order).toEqual([])
  })

  it('with no passkey that opens the vault key: the passphrase first, so no challenge waits on typing', async () => {
    const w = await world({ prf: false })
    w.deps.unlock = undefined
    await approveSealedGrant(9, '', new Set(), w.deps)
    expect(w.order).toEqual(['passphrase', 'begin', 'touch', 'sts', 'finish'])
  })

  it('a touch that did not open the key: the passphrase, then a fresh challenge for the approval', async () => {
    const w = await world()
    w.deps.unlock = vi.fn(async () => { w.order.push('unlock'); return null })
    await approveSealedGrant(9, '', new Set(), w.deps)
    expect(w.order).toEqual(['begin', 'touch', 'unlock', 'passphrase', 'begin', 'touch', 'sts', 'finish'])
    const credential = vi.mocked(w.deps.finish!).mock.calls[0][1]
    expect(credential.challenge).toBe('c5')   // the second challenge's assertion
  })

  it('limited keys: STS gets the policy canopy sent', async () => {
    const w = await world({ limits: ['ssm:SendCommand, only on i-0abc'], policy: '{"Statement":[]}' })
    expect((await approveSealedGrant(9, '', new Set(), w.deps)).kind).toBe('approved')
    const init = (w.fetcher.mock.calls[0] as unknown[])[1] as RequestInit
    expect(new URLSearchParams(init.body as string).get('Policy')).toBe('{"Statement":[]}')
  })

  it.each([
    ['limits named and no policy', { limits: ['ssm:SendCommand, only on i-0abc'] }],
    ['a canopy-web too old to say', { limits: null }],
  ])('%s: no touch, no keys, no approval', async (_name, opts) => {
    const w = await world(opts)
    await expect(approveSealedGrant(9, '', new Set(), w.deps)).rejects.toThrow(/No keys were made/)
    expect(w.order).toEqual([])
    expect(w.fetcher).not.toHaveBeenCalled()
  })

  it('limits AWS cannot take: the approval is not sent', async () => {
    const w = await world({ limits: ['x'], policy: '{"Statement":[]}' })
    w.fetcher.mockImplementation(async () => new Response('<ErrorResponse><Error><Code>PackedPolicyTooLarge</Code><Message>m</Message></Error></ErrorResponse>'))
    await expect(approveSealedGrant(9, '', new Set(), w.deps)).rejects.toThrow(/too long for AWS/)
    expect(w.fetcher).toHaveBeenCalledTimes(1)
    expect(w.deps.finish).not.toHaveBeenCalled()
  })
})
