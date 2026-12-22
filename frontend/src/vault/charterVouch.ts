/**
 * The machines I approved vouch for their new key, checked with my own vault key.
 *
 * I approved a fleet's P-256 key once (a fleet charter). Its machines say which RSA-4096 key is
 * theirs with a MAC under a key from ECDH(their approved key, my vault key), over a statement that
 * names my approval and the RSA key (canopy `vault_zk.charter_vouch_mac`). Only they and I can
 * compute it, so canopy-web, which carries it and serves this page's data, can neither make one nor
 * swap the key it is about. It holds as long as the approval itself does: whoever holds the approved
 * key could already open what the new one will.
 */
import { RSA_OAEP_4096, kid, type RsaJwk } from './registry'
import type { Unlocked } from './userKey'
import { charterMsg, concat, ecdhZ, hkdf, jkt, jwkToPoint, unb64u, verifySignature, type CharterFields } from './zk'

type Ec = { x?: string; y?: string }

/** My approval as canopy-web hands it back: the signed fields, my signature, and the vouch. */
export interface VouchedCharter extends CharterFields {
  by_jkt: string; sig: string; rsa_vouch_kid?: string; rsa_vouch?: string
}

export const vouchMsg = (c: Pick<VouchedCharter, 'tree_root' | 'fleet_id' | 'ecdh_jkt' | 'by_jkt' | 'sig'>, rsaKid: string) =>
  `canopy-vault/v3/charter-rsa-vouch|${c.tree_root}|${c.fleet_id}|${c.ecdh_jkt}|${RSA_OAEP_4096}|${rsaKid}|${c.by_jkt}|${c.sig}`

/** Did the machines whose key `c` approves vouch, to me, for `rsaPub`? `c` must be my own
 *  approval, signed by the key I just unlocked. Never throws. */
export async function vouchedFor(me: Unlocked, c: VouchedCharter, fleetPub: Ec, rsaKid: string, rsaPub: RsaJwk):
    Promise<boolean> {
  try {
    if (!c.rsa_vouch || !rsaKid || c.rsa_vouch_kid !== rsaKid || (await kid(rsaPub)) !== rsaKid) return false
    if (c.by_jkt !== (await jkt(me.publicJwk)) || !(await verifySignature(me.publicJwk, c.sig, charterMsg(c)))) return false
    if ((await jkt(fleetPub)) !== c.ecdh_jkt) return false
    const raw = await hkdf(await ecdhZ(me.privateKey, fleetPub), concat(jwkToPoint(fleetPub), jwkToPoint(me.publicJwk)),
                           'canopy-vault/v3/charter-rsa-vouch-key')
    const subtle = globalThis.crypto.subtle
    const key = await subtle.importKey('raw', raw, { name: 'HMAC', hash: 'SHA-256' }, false, ['verify'])
    return await subtle.verify('HMAC', key, unb64u(c.rsa_vouch), new TextEncoder().encode(vouchMsg(c, rsaKid)))
  } catch {
    return false
  }
}
