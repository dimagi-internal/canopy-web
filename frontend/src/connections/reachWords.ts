// Why an agent a connection is lent to can't use it yet (the server's `unreachable`), in the words every connection
// screen uses: the connection's page beside each agent, and Settings → Connections.

export type UnreachableReason = 'unvouched' | 'no_machine' | 'lapsed'

/** One agent's reason, as a short note beside its name. */
export const CANT_USE: Record<UnreachableReason, string> = {
  unvouched: "Can't use it yet: confirm the computers it runs on",
  no_machine: "Can't use it yet: no computer that may hold it runs this agent",
  lapsed: 'No longer in force',
}

/** "2 agents can't use it yet. Confirm the computers they run on.": the prompt above who has it. */
export function confirmPrompt(n: number): string {
  return n === 1
    ? "1 agent can't use it yet. Confirm the computers it runs on."
    : `${n} agents can't use it yet. Confirm the computers they run on.`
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
