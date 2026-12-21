/**
 * Which agents a picker that STARTS a new chat or session offers: the general-purpose
 * ones. An agent with `general_purpose: false` is a specialist people reach another
 * way (by email, a team address, a link — the virtual board advisors), so it is left
 * out of these pickers only. Every other list (the directory, settings, sharing,
 * routing, its own page) shows it, and a menu opened on that agent still starts one.
 * A missing flag (an older server) counts as general purpose.
 */
export function offeredForNewSessions<A extends { general_purpose?: boolean | null }>(
  agents: readonly A[],
): A[] {
  return agents.filter((a) => a.general_purpose !== false)
}
