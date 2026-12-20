// Why an agent a connection is lent to can't use it yet (the server's `unreachable`), in the words every connection
// screen uses: the connection's page beside each agent, and Settings → Connections.

export type UnreachableReason = 'unvouched' | 'share_again' | 'no_machine' | 'lapsed'

/** One agent's reason, as a short note beside its name. */
export const CANT_USE: Record<UnreachableReason, string> = {
  unvouched: "Can't use it yet: confirm the computers it runs on",
  share_again: "Can't use it yet: share again with your passkey",
  no_machine: "Can't use it yet: no computer that may hold it runs this agent",
  lapsed: 'No longer in force',
}

/** "2 agents can't use it yet. Confirm the computers they run on.": the prompt above who has it. */
export function confirmPrompt(n: number): string {
  return n === 1
    ? "1 agent can't use it yet. Confirm the computers it runs on."
    : `${n} agents can't use it yet. Confirm the computers they run on.`
}

/** The one step left when a fleet the owner approved runs the agents (`share_again`), and/or agents' vaults
 *  have no key yet that this share can make (`vault_setup`): one passkey touch does both. */
export function shareAgainPrompt(agents: number, vaults: number): string {
  const who = agents === 1 ? "1 agent can't use it yet" : `${agents} agents can't use it yet`
  const keys = vaults === 1 ? '1 agent’s vault' : `${vaults} agents’ vaults`
  if (agents && vaults) return `${who}, and ${keys} need setting up. Share again with your passkey to do both.`
  if (agents) return `${who}. A fleet you approved runs ${agents === 1 ? 'it' : 'them'}: share again with your passkey.`
  return `${keys} ${vaults === 1 ? 'needs' : 'need'} setting up. Share again with your passkey to do it.`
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
