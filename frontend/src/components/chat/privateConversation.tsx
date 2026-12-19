import { Lock } from 'lucide-react'
import { clsx } from 'clsx'
import { readableSessionTitle, UNTITLED_SESSION } from './sessionDisplayTitle'

/**
 * How every list names a private (sensitive) conversation. It keeps no title on
 * purpose (a first sentence can name a person), so a list says what it is and
 * who started it, never an empty title or "(untitled)". The starter's name is not
 * content: the server sends it to anyone the session ACL lets list the row.
 */
export const PRIVATE_LABEL = 'Private conversation'

export interface PrivateFields {
  sensitive?: boolean
  started_by_name?: string
}

/** "Private conversation · Ann Smith", or just "Private conversation". */
export function privateTitle(s: PrivateFields): string {
  const who = (s.started_by_name ?? '').trim()
  return who ? `${PRIVATE_LABEL} · ${who}` : PRIVATE_LABEL
}

/** A list row's title: the private label for a sensitive conversation, else `fallback`. */
export function listTitle(s: PrivateFields, fallback: string): string {
  return s.sensitive ? privateTitle(s) : fallback
}

/** The lock a list draws before a private conversation's label. */
export function PrivateMark({ className }: { className?: string }) {
  return (
    <Lock
      className={clsx('inline h-3 w-3 shrink-0 align-[-1px] text-muted-foreground', className)}
      aria-label="Private"
      data-testid="private-mark"
    />
  )
}

/** A list row's title as rendered: the lock and the private label, or the title. */
export function ListTitle({ s, fallback, className }: { s: PrivateFields; fallback: string; className?: string }) {
  if (!s.sensitive) return <span className={className}>{fallback}</span>
  return (
    <span className={clsx('inline-flex min-w-0 items-center gap-1', className)} data-testid="private-title">
      <PrivateMark />
      <span className="truncate">{privateTitle(s)}</span>
    </span>
  )
}

/**
 * THE name of a session in every list and menu — /ide, the supervisor Feed, the
 * Sessions list, the row menus: the private label for a sensitive conversation,
 * else its name read as words (`readableSessionTitle`), else "Untitled session".
 * One function so the same session never reads differently on two screens; the
 * raw name stays available as a row's hover `title` and in Session info.
 */
export function sessionTitle(s: PrivateFields & { title?: string | null }): string {
  return listTitle(s, readableSessionTitle(s.title) || UNTITLED_SESSION)
}

/** `sessionTitle` as a list renders it: with the lock for a private conversation. */
export function SessionTitle({ s, className }: { s: PrivateFields & { title?: string | null }; className?: string }) {
  return <ListTitle s={s} fallback={readableSessionTitle(s.title) || UNTITLED_SESSION} className={className} />
}
