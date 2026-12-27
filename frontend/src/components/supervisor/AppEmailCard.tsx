import { useCallback, useEffect, useState, type JSX } from 'react'
import { Button, confirmAction } from 'canopy-ui/ui'
import { checkServerEmail, getServerEmail, setServerEmail, type ServerEmail } from '@/api/appEmail'

/**
 * Whether workspace apps may send email from this server at all, for system superusers: the stop that needs no
 * deploy, and the one-time check that a bounce reaches canopy, without which the server counts as off
 * (docs/architecture/app-email.md). Turning it on here sends nothing: each app has its own switch, off by default.
 */
export function AppEmailCard({ show }: { show: boolean }): JSX.Element | null {
  const [state, setState] = useState<ServerEmail | null>(null)
  const [note, setNote] = useState('')
  const [busy, setBusy] = useState(false)
  const failed = (e: unknown) => setNote(e instanceof Error ? e.message : String(e))

  const read = useCallback(() => getServerEmail().then(setState).catch(failed), [])
  useEffect(() => { if (show) void read() }, [show, read])
  if (!show || !state) return note && show ? <p role="alert" className="text-sm text-destructive">{note}</p> : null

  async function run(fn: () => Promise<string>) {
    setBusy(true)
    setNote('')
    try { setNote(await fn()) } catch (e) { failed(e) } finally { setBusy(false) }
  }
  const check = () => run(async () => {
    await checkServerEmail()
    return 'Sent. The bounce takes about a minute to come back: press “Look again”.'
  })
  const turn = (on: boolean) => run(async () => { setState(await setServerEmail(on)); return '' })
  async function stop() {
    if (await confirmAction({
      title: 'Stop email from every app, in every workspace?', destructive: true, action: 'Stop app email',
      body: 'Everything waiting is cancelled and never sent. Each app keeps its own setting for when you allow it again.',
    })) await turn(false)
  }
  const unchecked = state.on && !state.events_heard_at
  return (
    <section aria-label="App email" className="flex flex-col gap-2 rounded-lg border border-border bg-card p-4">
      <h2 className="text-sm font-semibold">App email · system superusers</h2>
      <p className="text-sm">{state.off_reason ? `No app can send: ${state.off_reason}.` : 'Apps may send, each once an admin of its workspace turns it on.'}</p>
      <div className="flex flex-wrap gap-2">
        {unchecked && <Button size="sm" disabled={busy} onClick={check}>Check that bounces come back</Button>}
        {unchecked && <Button size="sm" variant="outline" disabled={busy} onClick={() => run(async () => { await read(); return '' })}>Look again</Button>}
        {state.on && !state.paused_reason
          ? <Button size="sm" variant="outline" disabled={busy} onClick={stop}>Stop email from every app</Button>
          : <Button size="sm" disabled={busy} onClick={() => turn(true)}>Allow app email again</Button>}
      </div>
      {note && <p role="status" className="text-sm text-muted-foreground">{note}</p>}
    </section>
  )
}
