/**
 * One email to a team's address wakes every agent of the team, each in its own
 * session. `SessionOut.bundle` (canopy_sessions/team_mail.py) names what those
 * sessions share, and every session list shows them as one bundle by the rules
 * here: headed by the team and the email's subject, folded until opened, each
 * session inside it called by its agent.
 */
export type SessionBundle = { key: string; address: string; team: string }

type Bundled = { bundle?: SessionBundle | null; title?: string | null; sensitive?: boolean }

const PREFIX = 'bundle:'

/** The group key a bundled session files under; null for any other session. */
export function bundleKey(s: Pick<Bundled, 'bundle'>): string | null {
  return s.bundle ? `${PREFIX}${s.bundle.key}` : null
}

/** "Virtual board · Fwd: Q3 board reports": the team, then the email's subject. */
export function bundleTitle(rows: readonly Bundled[]): string {
  const team = rows.find((s) => s.bundle)?.bundle?.team ?? ''
  const subject = rows.find((s) => !s.sensitive && s.title?.trim())?.title?.trim()
  return subject ? `${team} · ${subject}` : team
}

/** Is a group folded? A folder starts open and a bundle starts folded, so the set
 *  holds the groups somebody switched away from how they start. */
export function isFolded(toggled: ReadonlySet<string>, key: string): boolean {
  return key.startsWith(PREFIX) ? !toggled.has(key) : toggled.has(key)
}

/** `toggled` with one group folded or opened. */
export function withFold(toggled: ReadonlySet<string>, key: string, folded: boolean): Set<string> {
  const next = new Set(toggled)
  if (isFolded(next, key) === folded) return next
  if (next.has(key)) next.delete(key)
  else next.add(key)
  return next
}

/** The start of an agent's last reply on one line, without its markdown marks. */
export function replySnippet(reply: string | null | undefined): string {
  return (reply ?? '').replace(/[*_`#>]+/g, '').replace(/\s+/g, ' ').trim().slice(0, 200)
}

export type SessionGroup<T> = { key: string; bundle: boolean; rows: T[] }

/** A list's rows in their order, each bundle gathered where its first session is. */
export function gatherBundles<T extends Bundled & { id: string }>(rows: readonly T[]): SessionGroup<T>[] {
  const out = new Map<string, SessionGroup<T>>()
  for (const s of rows) {
    const key = bundleKey(s)
    const at = key ?? s.id
    const group = out.get(at)
    if (group) group.rows.push(s)
    else out.set(at, { key: at, bundle: key !== null, rows: [s] })
  }
  return [...out.values()]
}
