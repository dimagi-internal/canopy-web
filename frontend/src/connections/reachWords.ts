// Why an agent a connection is lent to can't use it yet (the server's `unreachable`), in the words every connection
// screen uses: the connection's page beside each agent, and Settings → Connections.

export type UnreachableReason = 'unvouched' | 'share_again' | 'no_machine' | 'lapsed'

/** One agent's reason, as a short note beside its name. */
export const CANT_USE: Record<UnreachableReason, string> = {
  unvouched: "Can't use it yet: confirm the runners it runs on",
  share_again: "Can't use it yet: share again with your passkey",
  no_machine: "Can't use it yet: no runner that may hold it runs this agent",
  lapsed: 'No longer in force',
}

/** "2 agents can't use it yet. Confirm the runners they run on.": the prompt above who has it. */
export function confirmPrompt(n: number): string {
  return n === 1
    ? "1 agent can't use it yet. Confirm the runners it runs on."
    : `${n} agents can't use it yet. Confirm the runners they run on.`
}

/** The one step left when a fleet the owner approved runs the agents (`share_again`), and/or agents' vaults
 *  have no key yet that this share can make (`vault_setup`, by slug): one passkey touch does both. The vaults are
 *  named, since setting one up changes who can read it. */
export function shareAgainPrompt(agents: number, vaults: readonly string[]): string {
  const who = agents === 1 ? "1 agent can't use it yet" : `${agents} agents can't use it yet`
  const keys = vaults.length === 1 ? `the vault of ${vaults[0]}` : `the vaults of ${vaults.join(', ')}`
  const need = vaults.length === 1 ? 'needs' : 'need'
  if (agents && vaults.length) return `${who}, and ${keys} ${need} setting up. Share again with your passkey to do both.`
  if (agents) return `${who}. A fleet you approved runs ${agents === 1 ? 'it' : 'them'}: share again with your passkey.`
  return `T${keys.slice(1)} ${need} setting up. Share again with your passkey to do it.`
}

/** What a share that sets up agents' vaults says before the passkey: which, and what that does. */
export function vaultSetUpWarning(slugs: readonly string[]): string {
  const which = slugs.length === 1 ? `${slugs[0]}’s vault` : `the vaults of ${slugs.join(', ')}`
  return `This share also sets up ${which}: ${slugs.length === 1 ? 'it gets its' : 'each gets its'} first key, `
    + 'and its stored secrets are moved under it. Everyone who could read them before (you, its other admins, the '
    + 'runners it runs on) gets that key in the same step.'
}

/** What confirming a machine means, said before the owner confirms one. */
export function confirmWarning(agentNames: readonly string[]): string {
  const names = [...new Set(agentNames.filter(Boolean))]
  return `Confirm only if you know they run ${names.join(' and ') || 'those agents'}. Once you do, they also receive `
    + `what is shared with ${names.length === 1 ? 'that agent' : 'those agents'} from now on.`
}

/** The same reason as a sentence naming the agent, for a list that is not beside the agent's own row. */
export function agentCantUse(agent: string, reason: UnreachableReason): string {
  if (reason === 'lapsed') return `${agent}: no longer in force.`
  return `${agent} can't use it yet: ${CANT_USE[reason].replace(/^Can't use it yet: /, '')}.`
}

/** A machine that keeps a connection but whose canopy can't read a fleet approval in it yet (the server's
 *  `needs_update`). */
export interface NeedsUpdate { readonly runner: string; readonly version: string; readonly needs: string; readonly offline: boolean }

/** "jj-mbp-cdp is offline, on canopy 0.2.1025: it keeps the account and picks up the change when it updates to
 *  canopy 0.2.1034 or later.": one such machine, in runner words. Nothing is taken from it and nobody shares again. */
export function needsUpdateNote(m: NeedsUpdate): string {
  const where = m.version ? `on canopy ${m.version}` : 'on an older canopy'
  const state = m.offline ? `is offline, ${where}` : `is ${where}`
  return `${m.runner} ${state}: it keeps the account and picks up the change when it updates to canopy `
    + `${m.needs} or later.`
}

/** What the page says about all of them: a sharing step never waits for them, nothing is lost, nobody shares again.
 *  `before`: said before the share that signs a fleet approval in. */
export function needsUpdateLead(n: number, before: boolean): string {
  const them = n === 1 ? 'it' : 'them'
  return before
    ? `Sharing again doesn't wait for ${n === 1 ? 'this runner' : 'these runners'}, and takes nothing from ${them}:`
    : `${n === 1 ? 'This runner' : 'These runners'} can't use it until updated. Nothing is lost and nobody needs to `
      + 'share again:'
}
