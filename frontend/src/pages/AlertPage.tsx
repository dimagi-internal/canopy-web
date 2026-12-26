import { useEffect, useState, type JSX } from 'react'
import { Link, useParams } from 'react-router-dom'
import { Button, buttonVariants, Loading } from 'canopy-ui/ui'

import { actOnAlert, loadAlert, type Alert, type AlertAction } from '@/api/alerts'
import { openInBrowser, PASSKEY_IN_BROWSER, passkeysWorkHere, useWhileAway } from '@/auth/passkeyHere'

/** What an answer did, for the ones a person gives here; any other action is simply done. */
const DONE: Record<string, string> = {
  was_me: 'Thanks, that’s all. The login still works, and the same request from that computer won’t ask you again for a day.',
  not_me: 'That login is cancelled, so whoever has it is locked out. If Canopy stops working on your own computer, sign in again there.',
}

/**
 * One alert (`/alerts/:id`): where a question sent to a person opens. What happened and what to do,
 * one button per thing they can do, and a line to paste to their AI for whoever would rather ask it.
 * An action that needs a passkey is confirmed by `apiV2`'s step-up prompt; the Canopy Runner app
 * can't use one, so there it opens this page in the browser and follows it.
 */
export function AlertPage(): JSX.Element {
  const id = Number(useParams().alertId)
  const [alert, setAlert] = useState<Alert | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [did, setDid] = useState('')
  const [away, setAway] = useState(false)
  const [copied, setCopied] = useState(false)
  useWhileAway(() => loadAlert(id).then(setAlert).catch(() => undefined), away && alert?.status === 'open')

  useEffect(() => {
    let live = true
    loadAlert(id)
      .then((a) => { if (live) setAlert(a) })
      .catch(() => { if (live) setError('This alert isn’t yours to answer, or it no longer exists. Check that you’re signed in as the person it was sent to.') })
    return () => { live = false }
  }, [id])

  if (!alert) return error ? <p className="max-w-2xl text-sm text-destructive">{error}</p> : <Loading rows={4} className="max-w-2xl" />

  async function press(action: AlertAction) {
    if (action.passkey && !passkeysWorkHere()) {
      openInBrowser(`/alerts/${id}`)
      setAway(true)
      return
    }
    setBusy(true)
    setError('')
    try {
      setAlert(await actOnAlert(id, action.id))
      setDid(action.id)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'That did not work')
      // It may have been answered elsewhere: show how it stands.
      loadAlert(id).then(setAlert).catch(() => undefined)
    } finally {
      setBusy(false)
    }
  }

  const ask = `Help me with Canopy alert ${id}: ${new URL(alert.page, window.location.origin).href}`
  const open = alert.status === 'open'
  return (
    <div className="max-w-2xl space-y-4" data-testid="alert-page">
      <section className="rounded-lg border border-border bg-card p-5">
        <h1 className="text-lg font-semibold text-foreground">{alert.title}</h1>
        <p className="mt-2 whitespace-pre-wrap text-[14px] text-foreground [overflow-wrap:anywhere]">{alert.body}</p>
        {error && <p className="mt-3 text-sm text-destructive" role="alert">{error}</p>}
        {open ? (
          <div className="mt-4 flex flex-wrap gap-2">
            {alert.actions.map((a, i) =>
              a.href ? (
                /^https?:\/\//.test(a.href)
                  ? <a key={a.id} href={a.href} target="_blank" rel="noreferrer" className={buttonVariants({ variant: 'outline' })}>{a.label}</a>
                  : <Link key={a.id} to={a.href} className={buttonVariants({ variant: 'outline' })}>{a.label}</Link>
              ) : (
                <Button key={a.id} variant={i === 0 ? 'default' : 'outline'} disabled={busy} onClick={() => void press(a)}>
                  {a.label}
                </Button>
              ),
            )}
          </div>
        ) : (
          <p className="mt-4 rounded-md border border-border bg-muted/40 p-3 text-[14px] text-foreground" role="status">
            {DONE[did] ?? 'This is closed. There is nothing left to do.'}
          </p>
        )}
        {open && alert.actions.some((a) => a.passkey) && !passkeysWorkHere() && (
          <p className="mt-2 text-[12px] text-muted-foreground">{PASSKEY_IN_BROWSER}</p>
        )}
      </section>
      {open && (
        <section className="rounded-lg border border-border bg-card p-5" aria-label="Ask your AI">
          <h2 className="text-[14px] font-semibold text-foreground">Prefer to ask your AI assistant?</h2>
          <p className="mt-1 text-[13px] text-muted-foreground">Send it this. It can read the alert and help you decide.</p>
          <p className="mt-2 rounded-md border border-border bg-muted/40 p-3 text-[13px] text-foreground [overflow-wrap:anywhere]">{ask}</p>
          <Button className="mt-2" variant="outline" size="sm"
            onClick={() => void navigator.clipboard.writeText(ask).then(() => setCopied(true)).catch(() => undefined)}>
            {copied ? 'Copied' : 'Copy'}
          </Button>
        </section>
      )}
    </div>
  )
}
