/**
 * What canopy itself says about an app's email, outside the app's frame: the question before a bulk or
 * own-worded send (`useEmailAsk`), and what became of each email an action wrote (`EmailNotice`), with
 * Undo while it has not gone. The page cannot draw, answer or hide either. docs/architecture/app-email.md.
 */
import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { X } from 'lucide-react'
import {
  Button, Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, IconButton,
} from 'canopy-ui/ui'
import { actOnAppEmails, emailAsk, type EmailAsk, type EmailOutcome } from '@/api/appEmail'

const people = (n: number) => `${n} ${n === 1 ? 'person' : 'people'}`
const emails = (n: number) => `${n} email${n === 1 ? '' : 's'}`

/** Run `call`; when the server asks for a yes first, show who and what, and run it again with their yes. */
export function useEmailAsk(appName: string): { ask: ReactNode; confirmed: <T>(call: (token?: string) => Promise<T>) => Promise<T> } {
  const [pending, setPending] = useState<{ what: EmailAsk; answer: (yes: boolean) => void } | null>(null)
  const confirmed = useCallback(async <T,>(call: (token?: string) => Promise<T>): Promise<T> => {
    try {
      return await call()
    } catch (e) {
      const what = emailAsk(e)
      if (!what) throw e
      const yes = await new Promise<boolean>((answer) => setPending({ what, answer }))
      setPending(null)
      if (!yes) throw new Error('Nothing was done: the email was not confirmed.')
      return call(what.token)
    }
  }, [])
  const what = pending?.what
  const ask = (
    <Dialog open={!!pending} onOpenChange={(open) => { if (!open) pending?.answer(false) }}>
      <DialogContent className="max-h-[85dvh] overflow-y-auto">
        {what && (
          <>
            <DialogHeader>
              <DialogTitle>{what.count === 1 ? `Email ${what.to[0]}?` : `Email ${people(new Set(what.to).size)}?`}</DialogTitle>
              <DialogDescription>
                {appName} sends “{what.name}”{what.count > 1 ? `, ${emails(what.count)}. The first reads:` : '. It reads:'}
              </DialogDescription>
            </DialogHeader>
            <EmailText subject={what.sample.subject} body={what.sample.body} />
            {what.count > 1 && (
              <details className="text-sm">
                <summary className="cursor-pointer">Everyone it goes to</summary>
                <ul className="mt-1 max-h-40 overflow-y-auto break-all text-muted-foreground">
                  {what.to.map((t, i) => <li key={i}>{t}</li>)}
                </ul>
              </details>
            )}
            {what.held > 0 && <p className="text-sm text-muted-foreground">{emails(what.held)} will be held for a person to look at first.</p>}
            <DialogFooter>
              <Button variant="outline" onClick={() => pending?.answer(false)}>Don't do this</Button>
              <Button onClick={() => pending?.answer(true)}>{what.count === 1 ? 'Send it' : `Send ${emails(what.count)}`}</Button>
            </DialogFooter>
          </>
        )}
      </DialogContent>
    </Dialog>
  )
  return { ask, confirmed }
}

/** An email as plain text, the way it is sent. */
export function EmailText({ subject, body }: { subject: string; body: string }) {
  return (
    <div className="max-h-72 overflow-y-auto rounded-md border border-border bg-background p-3 text-sm">
      <p className="mb-2 font-medium break-words">{subject || <span className="text-muted-foreground">(no subject)</span>}</p>
      <p className="whitespace-pre-wrap break-words">{body || <span className="text-muted-foreground">(no text)</span>}</p>
    </div>
  )
}

/** The emails in an action's answer that a person should hear about. */
export function outcomesOf(result: unknown): EmailOutcome[] {
  const effects = (result as { _effects?: unknown } | null)?._effects
  return Array.isArray(effects) ? effects.filter((e): e is EmailOutcome => !!e && e.type === 'email') : []
}

/** One line for many: "3 emails go out in 2 minutes. 1 is held: …". */
export function summary(rows: readonly EmailOutcome[]): string {
  const of = (s: string) => rows.filter((r) => r.state === s)
  const why = (r?: EmailOutcome) => (r?.status ?? '').replace(/^(held|not sent) — /, '')
  const out: string[] = []
  const queued = of('queued')
  if (queued.length === 1) out.push(`An email to ${queued[0].to} is ${queued[0].status}.`)
  else if (queued.length) out.push(`${emails(queued.length)} are waiting to go.`)
  const held = of('held')
  if (held.length) out.push(`${held.length === 1 ? `The email to ${held[0].to} is` : `${emails(held.length)} are`} held: ${why(held[0])}.`)
  const refused = of('refused')
  if (refused.length) out.push(`${refused.length === 1 ? 'An email was' : `${emails(refused.length)} were`} not sent: ${why(refused[0])}.`)
  return out.join(' ')
}

/** Undo is offered for as long as the server's window lasts; after it the server says "too late" anyway. */
const SHOWN_MS = 110_000

export function EmailNotice({ workspace, app, rows, onClose }: {
  workspace: string; app: string; rows: readonly EmailOutcome[]; onClose: () => void
}) {
  const [said, setSaid] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const close = useRef(onClose)
  close.current = onClose
  useEffect(() => {
    setSaid(null)
    const t = setTimeout(() => close.current(), SHOWN_MS)
    return () => clearTimeout(t)
  }, [rows])
  const waiting = rows.filter((r) => r.state === 'queued' && r.id != null).map((r) => r.id as number)
  async function undo() {
    setBusy(true)
    try {
      const done = await actOnAppEmails(workspace, app, waiting, 'discard')
      const late = done.filter((d) => !d.ok)
      setSaid(late.length ? `${emails(late.length)} could not be stopped: ${late[0].status}.`
        : `Stopped: ${emails(done.length)} will not be sent. What you did in the app stays.`)
    } catch (e) {
      setSaid(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }
  return (
    <div role="status" className="mb-2 flex items-start gap-2 rounded-md border border-border bg-muted px-3 py-2 text-sm">
      <p className="min-w-0 flex-1 break-words">{said ?? summary(rows)}</p>
      {!said && waiting.length > 0 && (
        <Button size="sm" variant="outline" disabled={busy} onClick={undo}>Don't send</Button>
      )}
      <IconButton label="Close" onClick={onClose}><X className="h-4 w-4" aria-hidden="true" /></IconButton>
    </div>
  )
}
