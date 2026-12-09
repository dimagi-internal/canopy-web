import { Link, useParams } from 'react-router-dom'
import { useAuth } from '@/auth/AuthProvider'
import { confirmVaultKeyHref } from '@/lib/scopedLinks'
import { fingerprint } from './zk'

// Who is waiting for a vault's key, and who can pass it on. A member can open the
// vault only once a copy of its key reaches them: a keeper (a runner holding it)
// passes it on by itself while online; a person holding it can grant it with one
// passkey touch, and is emailed after someone has waited 15 minutes.
//
// Except a member whose vault key CHANGED (`waiting_reason`): no keeper passes the key
// to a changed key, since that is also what a swapped one looks like. Only someone who
// manages the vault can, on the person's confirm page, after checking the fingerprint
// with them — so say that, never that a keeper will. And a member no keeper has a record
// of (`not_pinned`): keepers pass the key only to keys already in the vault's record, so
// someone who manages the vault gives them access once, which records it.

export type WaitingReason = 'key_changed' | 'pin_conflict' | 'not_pinned'

type Member = {
  readonly email: string
  readonly has_vault_key: boolean
  readonly has_copy?: boolean
  readonly user_id?: number
  readonly waiting_reason?: WaitingReason | null
  readonly key_changed_at?: string | null
  readonly key_jkt?: string
}
type Holders = { readonly has_key?: boolean; readonly people?: readonly string[]; readonly keepers?: readonly string[] }

/** The short status after a member's sources: nothing when they can open it. */
export function memberWaiting(m: Member, holders: Holders | undefined): string | null {
  if (!m.has_vault_key) return 'hasn’t set up their vault key'
  if (holders?.has_key && !m.has_copy) {
    if (m.waiting_reason === 'key_changed') return 'made a new vault key: an admin must confirm it'
    if (m.waiting_reason === 'pin_conflict') return 'waiting for an admin to confirm their key'
    if (m.waiting_reason === 'not_pinned') return 'waiting for an admin to give them access'
    return 'waiting for the key'
  }
  return null
}

function list(names: readonly string[]): string {
  return names.length <= 2 ? names.join(' and ') : `${names.slice(0, -1).join(', ')} and ${names.at(-1)}`
}

/** "on Dec 1, 2026", or nothing when the date is unknown. */
export function onDate(at: string | null | undefined): string {
  if (!at) return ''
  const d = new Date(at)
  return Number.isNaN(d.getTime()) ? '' : `on ${d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' })}`
}

/** The plain sentence for one person whose key changed: what happened, why keepers wait,
 *  and the fingerprint to check. `me`: said to the person themselves. */
export function keyChangedSentence(m: Pick<Member, 'email' | 'waiting_reason' | 'key_changed_at' | 'key_jkt'>,
                                   me: boolean): string {
  const who = me ? 'You' : m.email
  const them = me ? 'you' : 'them'
  const print = m.key_jkt ? ` Fingerprint: ${fingerprint(m.key_jkt)}.` : ''
  if (m.waiting_reason === 'pin_conflict') {
    return `The keepers’ record of ${me ? 'your' : `${m.email}’s`} vault key disagrees with the key ${me ? 'you have' : 'they have'} now, ` +
      `so keepers won’t pass the key on until an admin confirms it’s really ${them}.${print}`
  }
  const when = onDate(m.key_changed_at)
  return `${who} created a new vault key${when ? ` ${when}` : ''}. Keepers won’t pass the key to a changed key ` +
    `until an admin confirms it’s really ${them}.${print}`
}

/** The waiting person's own line, with the link to send an admin. */
function MyKeyChanged({ m, workspace }: { m: Member; workspace: string }) {
  const href = workspace && m.user_id != null ? confirmVaultKeyHref(workspace, m.user_id) : ''
  const url = href ? `${window.location.origin}${href}` : ''
  return (
    <span data-testid="vault-waiting-key-changed-me">
      {keyChangedSentence(m, true)}{' '}
      {url && <>Ask an admin to confirm your new key: send them this link{' '}
        <a href={href} className="break-all font-mono text-foreground underline">{url}</a></>}
    </span>
  )
}

/** One line under the members table saying how the waiting get in — or that nobody can let them. */
export function VaultWaitingNote({ members, holders, testId }:
    { members: readonly Member[]; holders: Holders | undefined; testId: string }) {
  const { user } = useAuth()
  const { workspace = '' } = useParams()
  if (!holders?.has_key) return null
  const allWaiting = members.filter((m) => m.has_vault_key && !m.has_copy)
  if (allWaiting.length === 0) return null
  const isMe = (m: Member) => Boolean(user?.email && m.email.toLowerCase() === user.email.toLowerCase())
  const changed = allWaiting.filter((m) => m.waiting_reason && m.waiting_reason !== 'not_pinned')
  const firstGrant = allWaiting.filter((m) => m.waiting_reason === 'not_pinned')
  const waiting = allWaiting.filter((m) => !m.waiting_reason)
  const keepers = holders.keepers ?? []
  const people = holders.people ?? []
  let plain: string | null = null
  if (waiting.length) {
    const me = waiting.some(isMe)
    const who = me ? 'You are waiting for this vault’s key.' : `${list(waiting.map((m) => m.email))} ${waiting.length === 1 ? 'is' : 'are'} waiting for this vault’s key.`
    let how: string
    if (keepers.length) {
      how = `${list(keepers)} ${keepers.length === 1 ? 'passes' : 'pass'} it on by itself within a couple of minutes while online` +
        (people.length ? `; otherwise ${list(people)} can grant it, and ${people.length === 1 ? 'is' : 'are'} emailed after 15 minutes.` : '.')
    } else if (people.length) {
      how = `No runner holding it is set to pass it on, so ${list(people)} must grant it (one passkey touch), and ${people.length === 1 ? 'is' : 'are'} emailed after 15 minutes.`
    } else {
      how = 'Nobody who holds it can pass it on right now — open the vault with its recovery code, or add a runner that holds it.'
    }
    plain = `${who} ${how}`
  }
  let first: string | null = null
  if (firstGrant.length) {
    const who = firstGrant.some(isMe) ? 'You are' : `${list(firstGrant.map((m) => m.email))} ${firstGrant.length === 1 ? 'is' : 'are'}`
    first = `${who} waiting for this vault’s key. Keepers pass it only to people already in the vault’s record, so ` +
      (people.length ? `${list(people)} must give access once (one passkey touch); keepers pass it on from then on.`
        : 'someone who manages the vault and holds its key must give access once.')
  }
  const anyone = keepers.length || people.length
  return (
    <div className="mt-2 space-y-1 text-[12px]" data-testid={testId}>
      {changed.map((m) => (
        <p key={m.email} className="m-0 text-warning" data-testid={`${testId}-key-changed`}>
          {isMe(m) ? <MyKeyChanged m={m} workspace={workspace} /> : (
            <>
              {keyChangedSentence(m, false)}
              {people.length ? ` ${list(people)} can confirm it.` : ''}{' '}
              {workspace && m.user_id != null && (
                <Link to={confirmVaultKeyHref(workspace, m.user_id)} className="text-foreground underline"
                      data-testid={`${testId}-confirm-link`}>
                  Confirm their new key
                </Link>
              )}
            </>
          )}
        </p>
      ))}
      {first && <p className={`m-0 ${people.length ? 'text-muted-foreground' : 'text-warning'}`}
                   data-testid={`${testId}-first-grant`}>{first}</p>}
      {plain && <p className={`m-0 ${anyone ? 'text-muted-foreground' : 'text-warning'}`}>{plain}</p>}
    </div>
  )
}
