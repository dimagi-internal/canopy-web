import { putShare, type ShareStateOut } from '@/api/connections'
import type { RsaJwk } from './registry'
import {
  buildShare, changedEndorser, chooseRecipients, leftOut, NOT_VOUCHED, openForOwner, trustFor, vouchersToDecide,
  type OpenedAccount, type ShareChoice, type Trust,
} from './connectionShare'
import { endorseReaders } from './endorsements'
import type { Unlocked } from './userKey'

// What the Share screen and the Connected screen both do with an owner's connection: open it
// with the unlocked vault key, then seal and PUT a share. The Share screen lets the owner pick
// the recipients; the Connected screen stores an agent's own connection for that agent alone,
// with no picker, through the same functions.

export interface OpenedOwned {
  account: OpenedAccount
  /** The statement the owner last signed, verified by `openForOwner`. */
  statement: Awaited<ReturnType<typeof openForOwner>>['statement']
  trust: Trust
}

/** Open `state` with the owner's key and read who this browser trusts for it. */
export async function openOwned(state: ShareStateOut, key: Unlocked, accept?: Set<string>): Promise<OpenedOwned> {
  const { account, statement } = await openForOwner(state, key)
  const trust = await trustFor(state, key, { accept })
  return { account, statement, trust }
}

/** Seal and send a share of `state` to `choice`; `trust` is the one the owner was shown. */
/** `teams`: the teams it is shared with from now on (the statement must already list their agents); left out, a
 *  share that does not speak of teams keeps them as they are (a reconnect's automatic re-share). */
export async function putOwnerShare(state: ShareStateOut, key: Unlocked, choice: ShareChoice, trust: Trust,
                                    teams?: string[]): Promise<void> {
  const { share } = await buildShare(state, key, choice, trust)
  await putShare(state.id, teams === undefined ? share : { ...share, teams })
}

/** `v` 3: a connections v3 statement, which names canopy-web by its RSA recipient kid. */
type Signed = { v?: number; agents: string[]; my_computers: string[]; canopy_web?: string } | null | undefined

/** The share the Connected screen may store without asking: what the owner last signed (a
 *  reconnect must not narrow it), or on a first connect the owner agent alone. canopy-web is
 *  named when the row has it on or the earlier statement did, and only if it can be named now
 *  (never quietly dropped, which would turn project screens off). `ask` means a person has to
 *  look: something earlier is no longer choosable, or canopy-web can't be named. */
export type AutoChoice = { kind: 'ready'; choice: ShareChoice } | { kind: 'ask' }

export function autoChoice(state: ShareStateOut, before: Signed): AutoChoice {
  const owner = state.owner_agent?.id
  if (!owner) return { kind: 'ask' }
  const listedAgents = new Set(state.agents.map((a) => a.id))
  const listedMachines = new Set(state.candidates.filter((c) => c.kind === 'device' && !c.agent_id && c.mine).map((c) => c.target))
  const agents = [...new Set([owner, ...(before?.agents ?? [])])].sort()
  const computers = [...(before?.my_computers ?? [])].sort()
  if (!agents.every((a) => listedAgents.has(a) || a === owner) || !computers.every((c) => listedMachines.has(c))) {
    return { kind: 'ask' }
  }
  const server = state.server
  const want = !!server?.on || !!before?.canopy_web
  // A v3 share names canopy-web by its RSA keys, and a connection at v3 is never shared as v1.
  const key = before?.v === 3 ? !!server?.rsa : !!server?.available || !!server?.rsa
  const canName = key && !!server?.provider_calls && !!server.statements_enabled
  if (want && !canName) return { kind: 'ask' }
  return { kind: 'ready', choice: { agents, myComputers: computers, canopyWeb: want } }
}

/** The earlier statement's key for canopy-web is not the one the row reports now. */
export function canopyWebKeyChanged(state: ShareStateOut, before: Signed, choice: ShareChoice): boolean {
  const now = before?.v === 3 ? state.server?.rsa?.kid : state.server?.thumbprint
  return !!before?.canopy_web && !!choice.canopyWeb && !!now && now !== before.canopy_web
}

/** The row was reconnected since the owner last signed: a reconnect clears the writer's signature
 *  (canopy-web may then write its own while it is unshared). */
export function wasReconnected(state: ShareStateOut, before: Signed): boolean {
  const kind = (state.sealed_sig as { by?: { kind?: string } } | null | undefined)?.by?.kind
  return !!before && state.state === 'unshared' && (state.sealed_sig == null || kind === 'device')
}

function sameAsBefore(choice: ShareChoice, before: Signed): boolean {
  if (!before) return true
  const same = (a: string[], b: string[]) => a.length === b.length && a.every((x, i) => x === b[i])
  return same(choice.agents, [...before.agents].sort()) && same(choice.myComputers, [...before.my_computers].sort())
    && !!choice.canopyWeb === !!before.canopy_web
}

/** Why `choice` cannot be stored without a person: `ask` for a decision only they can make (a
 *  changed key, a voucher to decide, a reconnect that would sign something different), `none`
 *  when there is no machine to seal to yet. `ready` otherwise. */
export type Review = 'ready' | 'ask' | 'none'

export function reviewShare(state: ShareStateOut, choice: ShareChoice, trust: Trust, before: Signed): Review {
  if (changedEndorser(trust, choice) || vouchersToDecide(trust, choice).length > 0 || leftOut(state, choice, trust).length > 0) return 'ask'
  if (canopyWebKeyChanged(state, before, choice)) return 'ask'
  if (wasReconnected(state, before) && !sameAsBefore(choice, before)) return 'ask'
  if (chooseRecipients(state, choice, trust).length <= 1) return 'none'
  return 'ready'
}

/** The machines an agent's own connection goes to, named so nobody has to guess: each runner of
 *  the owner agent, once. On a `ready` review every one of them is sealed to, so the same names
 *  say what will happen before the store and what happened after it. */
export function ownerAgentMachines(state: ShareStateOut): string[] {
  const owner = state.owner_agent?.id
  if (!owner) return []
  const names = state.candidates.filter((c) => c.kind === 'device' && c.agent_id === owner).map((c) => c.runner_name)
  return [...new Set(names)].filter(Boolean).sort()
}

type Candidate = ShareStateOut['candidates'][number]

/** A chosen agent's machine that a share would leave out only because nobody this browser trusts
 *  has vouched that it is that agent's: the one gap its owner can close here, with their own key
 *  (`vouchForMachines`), as the Security tab and the secret card do. Each machine once per agent. */
export interface Unvouched { agentId: string; agentName: string; runnerName: string; target: string; row: Candidate }

export function unvouchedMachines(state: ShareStateOut, choice: ShareChoice, trust: Trust): Unvouched[] {
  const names = new Map(state.agents.map((a) => [a.id, a.name || a.slug]))
  if (state.owner_agent) names.set(state.owner_agent.id, state.owner_agent.name || state.owner_agent.slug)
  const out: Unvouched[] = []
  for (const d of leftOut(state, choice, trust)) {
    if (d.why !== NOT_VOUCHED || !d.agent_id || !choice.agents.includes(d.agent_id)) continue
    const row = state.candidates.find((c) => c.kind === 'device' && c.target === d.target && c.agent_id === d.agent_id)
    if (row) out.push({ agentId: d.agent_id, agentName: names.get(d.agent_id) ?? '', runnerName: d.runner_name, target: d.target, row })
  }
  return out
}

/** The only reason `reviewShare` asks is machines nobody has vouched for: return them, so the page
 *  can ask the owner to vouch right there. Null when anything else needs a person (a changed key,
 *  a voucher to decide, canopy-web's key, a reconnect that would sign something different, or a
 *  machine left out for another reason). */
export function onlyUnvouched(state: ShareStateOut, choice: ShareChoice, trust: Trust, before: Signed): Unvouched[] | null {
  if (changedEndorser(trust, choice) || vouchersToDecide(trust, choice).length > 0) return null
  if (canopyWebKeyChanged(state, before, choice)) return null
  if (wasReconnected(state, before) && !sameAsBefore(choice, before)) return null
  const unvouched = unvouchedMachines(state, choice, trust)
  return unvouched.length > 0 && unvouched.length === leftOut(state, choice, trust).length ? unvouched : null
}

/** The owner confirms these machines are their agents': sign an endorsement of each with their own
 *  key, as the agent's Security tab does. From then on everything sealed to that agent reaches
 *  them too. The caller reads the share state again: its `endorsements` now name them. */
export async function vouchForMachines(state: ShareStateOut, key: Unlocked, machines: Unvouched[]): Promise<void> {
  const slugs = new Map(state.agents.map((a) => [a.id, a.slug]))
  if (state.owner_agent) slugs.set(state.owner_agent.id, state.owner_agent.slug)
  const byAgent = new Map<string, Unvouched[]>()
  for (const m of machines) byAgent.set(m.agentId, [...(byAgent.get(m.agentId) ?? []), m])
  for (const [agentId, rows] of byAgent) {
    const slug = slugs.get(agentId)
    if (!slug) throw new Error('That agent is no longer one you administer.')
    await endorseReaders(slug, agentId, key, [
      { kind: 'member', target: key.userId, publicJwk: key.publicJwk },
      ...rows.map(({ row: c }) => ({
        kind: 'device' as const, target: c.target, publicJwk: c.public_jwk as { x?: string; y?: string },
        ...(c.rsa_kid && c.rsa_public_jwk ? { rsa: { publicJwk: c.rsa_public_jwk as unknown as RsaJwk, kid: c.rsa_kid } } : {}),
      })),
    ])
  }
}
