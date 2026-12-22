/**
 * A fleet charter's second signature: the signer also approves the fleet's RSA-4096 key.
 *
 * It names the charter's own signature (`c.sig`), so it cannot be carried to another charter and
 * ends when that one is withdrawn. The same statement is built by canopy-web
 * (`fleet_charters.rsa_msg`) and by every keeper (canopy `vault_zk.charter_rsa_msg`).
 */
import { ES256, RSA_OAEP_4096, kid, type RsaJwk } from './registry'
import { jkt, signWithScalar } from './zk'

type Ec = { x?: string; y?: string }
export interface CharterRef { tree_root: string; fleet_id: string; ecdh_jkt: string; sig: string }

export const charterRsaMsg = (c: CharterRef, rsaKid: string) =>
  `canopy-vault/v3/charter|${c.tree_root}|${c.fleet_id}|${c.ecdh_jkt}|${RSA_OAEP_4096}|${rsaKid}|${ES256}|${c.sig}`

/** Sign it with my vault key, after checking `rsaPub` is the key `rsaKid` names. */
export async function signCharterRsa(scalar: Uint8Array, signerPub: Ec, c: CharterRef, rsaKid: string, rsaPub: RsaJwk):
    Promise<{ by_jkt: string; sig: string }> {
  if (!c.sig || (await kid(rsaPub)) !== rsaKid) throw new Error('The fleet RSA key shown is not the key this would approve.')
  return { by_jkt: await jkt(signerPub), sig: await signWithScalar(scalar, signerPub, charterRsaMsg(c, rsaKid)) }
}
