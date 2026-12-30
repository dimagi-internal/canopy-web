/**
 * An app's email, for its maintainers and the workspace's admins: whether it may write to people at all,
 * each message as it reads on made-up data (allowed one by one, by an admin), and every email it wrote,
 * held ones first. Off until an admin turns it on. docs/architecture/app-email.md.
 */
import { useCallback, useEffect, useMemo, useState } from 'react'
import { useParams } from 'react-router-dom'
import { Badge, Button, confirmAction, Field, Input, Loading, Segmented } from 'canopy-ui/ui'
import {
  actOnAppEmails, getAppEmail, listAppEmails, setWorkspaceAppEmail, testAppMessage, updateAppEmail, updateAppMessage,
  type AppEmailRow, type AppEmailScreen, type AppMessage,
} from '@/api/appEmail'
import { getInstalledApp, type InstalledApp } from '@/api/workspaceApps'
import { BackLink } from '@/components/BackLink'
import { PageHeader } from '@/components/PageHeader'
import { useScopedPath } from '@/lib/scopedLinks'
import { useAuth } from '@/auth/AuthProvider'
import { EmailText } from '@/workspaceApps/appEmail'
import { NotAMaintainer } from './WorkspaceAppCustomizePage'

const TABS = [
  { value: 'held', label: 'Held' }, { value: 'queued,sending', label: 'Waiting to go' },
  { value: 'sent,unknown', label: 'Sent' }, { value: 'refused,cancelled,discarded,failed', label: 'Not sent' },
] as const
type Tab = (typeof TABS)[number]['value']

const STATE: Record<AppMessage['state'], string> = {
  new: 'Not allowed yet', changed: 'Changed: read it again', approved: 'Allowed', stopped: 'Switched off', paused: 'Paused by Canopy',
}
const message = (e: unknown) => (e instanceof Error ? e.message : String(e))
const when = (iso: string) => new Date(iso).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' })
const idOf = (m: Pick<AppMessage, 'action' | 'effect'>) => `${m.action}:${m.effect}`

export default function WorkspaceAppEmailPage() {
  const { workspace = '', appKey = '' } = useParams()
  const scoped = useScopedPath()
  const [app, setApp] = useState<InstalledApp | null>(null)
  const [email, setEmail] = useState<AppEmailScreen | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [turn, setTurn] = useState(0) // the outbox reads again after each change

  useEffect(() => {
    let gone = false
    getInstalledApp(workspace, appKey).then(async (a) => {
      const e = a.may_maintain ? await getAppEmail(workspace, appKey) : null
      if (!gone) { setApp(a); setEmail(e) }
    }).catch((e: unknown) => { if (!gone) setError(message(e)) })
    return () => { gone = true }
  }, [workspace, appKey])

  const run = useCallback(async (fn: () => Promise<AppEmailScreen | string | void>) => {
    setBusy(true)
    setError(null)
    setNotice(null)
    try {
      const out = await fn()
      if (typeof out === 'string') setNotice(out)
      setEmail(out && typeof out === 'object' ? out : await getAppEmail(workspace, appKey))
      setTurn((n) => n + 1)
    } catch (e) {
      setError(message(e))
    } finally {
      setBusy(false)
    }
  }, [workspace, appKey])

  if (error && !app) return <div className="p-6 text-sm text-destructive">{error}</div>
  if (!app) return <Loading rows={5} className="p-6" />
  if (!app.may_maintain || !email) return <NotAMaintainer workspace={workspace} app={app} />

  return (
    <div className="mx-auto max-w-4xl space-y-4 p-4 sm:p-6">
      <BackLink to={scoped(`/apps/${app.key}/customize`)}>Customize {app.name}</BackLink>
      <PageHeader title={`Email from ${app.name}`} subtitle="Who this app writes to, what it says, and what is waiting for a person." />
      {error && <div role="alert" className="rounded-md border border-destructive/40 bg-destructive/10 p-3 text-sm text-destructive">{error}</div>}
      {notice && <div role="status" className="rounded-md border border-border bg-muted p-3 text-sm">{notice}</div>}
      <Switches app={app} email={email} busy={busy} run={run} workspace={workspace} />
      {email.on && <Outbox key={turn} workspace={workspace} appKey={appKey} email={email} busy={busy} run={run} />}
      <Messages workspace={workspace} appKey={appKey} email={email} busy={busy} run={run} />
      {!email.on && email.counts && Object.values(email.counts).some((n) => n > 0) && (
        <Outbox key={`off-${turn}`} workspace={workspace} appKey={appKey} email={email} busy={busy} run={run} />
      )}
    </div>
  )
}

type Run = (fn: () => Promise<AppEmailScreen | string | void>) => Promise<void>
interface Part { workspace: string; appKey: string; email: AppEmailScreen; busy: boolean; run: Run }

function Switches({ app, email, busy, run, workspace }: Omit<Part, 'appKey'> & { app: InstalledApp }) {
  const me = useAuth().user?.email ?? ''
  const [replyTo, setReplyTo] = useState(email.reply_to || me)
  const unread = email.messages.filter((m) => m.state === 'new' || m.state === 'changed')
  const blocked = email.server_off || (email.workspace_on ? '' : 'an admin stopped email from every app in this workspace')
  async function on() {
    const n = email.messages.length - unread.length
    const ok = await confirmAction({
      title: `Let ${app.name} send email?`,
      body: `It may send the ${n} message${n === 1 ? '' : 's'} you allowed below. ${unread.length ? `The other ${unread.length} are held until an admin allows them. ` : ''}Nothing written before now is sent.`,
      action: 'Turn email on',
    })
    if (ok) await run(async () => { await updateAppEmail(workspace, app.key, { on: true, reply_to: replyTo }); return 'Email is on.' })
  }
  async function off() {
    const waiting = (email.counts.queued ?? 0) + (email.counts.held ?? 0)
    const ok = await confirmAction({
      title: `Stop all email from ${app.name}?`, destructive: true, action: 'Stop email',
      body: waiting ? `${waiting} waiting to go or held will never be sent.` : 'It writes to nobody until an admin turns it on again.',
    })
    if (ok) await run(async () => { await updateAppEmail(workspace, app.key, { on: false }); return 'Email is off.' })
  }
  return (
    <section aria-label="Whether it may send" className="space-y-3 rounded-lg border border-border bg-card p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 className="font-semibold">{email.on ? (email.paused_reason ? 'Email is paused' : 'Email is on') : 'Email is off'}</h2>
        {email.on
          ? <Button variant="outline" disabled={busy} onClick={off}>Stop email</Button>
          : email.may_turn_on && <Button disabled={busy || !replyTo.trim()} onClick={on}>Turn email on</Button>}
      </div>
      {blocked && <p className="text-sm">Nothing is sent for now: {blocked}.</p>}
      {email.paused_reason && (
        <div className="flex flex-wrap items-center gap-2 text-sm">
          <p className="min-w-0 flex-1">Canopy paused it: {email.paused_reason}. What it writes is held.</p>
          {email.may_turn_on && <Button size="sm" variant="outline" disabled={busy} onClick={() => run(() => updateAppEmail(workspace, app.key, { on: true }))}>Start again</Button>}
        </div>
      )}
      {!email.on && (email.may_turn_on
        ? <p className="text-sm text-muted-foreground">Read each message below and allow the ones it may send. Then say who reads replies, and turn it on.</p>
        : <p className="text-sm text-muted-foreground">A workspace admin reads each message below and turns it on. You can send yourself a test of any of them.</p>)}
      {email.may_turn_on ? (
        <form className="flex flex-wrap items-end gap-2" onSubmit={(e) => { e.preventDefault(); if (email.on) void run(async () => { await updateAppEmail(workspace, app.key, { reply_to: replyTo }); return 'Saved.' }) }}>
          <Field label="Replies go to" className="min-w-0 flex-1 basis-64">
            <Input type="email" value={replyTo} onChange={(e) => setReplyTo(e.target.value)} placeholder="people@your-organisation.org" />
          </Field>
          {email.on && <Button type="submit" variant="outline" disabled={busy || replyTo.trim() === email.reply_to}>Save</Button>}
        </form>
      ) : email.reply_to && <p className="text-sm">Replies go to {email.reply_to}.</p>}
      <p className="text-xs text-muted-foreground">
        People see it from “{email.sender}”. {email.sent_today} sent in the last day, of at most {email.limits.app}.
        {email.changed_by && ` Last changed by ${email.changed_by}.`}
      </p>
      {email.may_stop_workspace && (
        <Button size="sm" variant="ghost" disabled={busy} onClick={async () => {
          if (email.workspace_on && !(await confirmAction({ title: 'Stop email from every app in this workspace?', destructive: true, action: 'Stop them all', body: 'Everything waiting is cancelled. Each app keeps its own setting for when you allow it again.' }))) return
          await run(async () => { await setWorkspaceAppEmail(workspace, !email.workspace_on) })
        }}>{email.workspace_on ? 'Stop email from every app here' : 'Allow apps here to email again'}</Button>
      )}
    </section>
  )
}

function Messages({ workspace, appKey, email, busy, run }: Part) {
  const waiting = email.messages.filter((m) => m.state === 'new' || m.state === 'changed')
  return (
    <section aria-label="Messages" className="rounded-lg border border-border bg-card">
      <header className="border-b border-border px-4 py-2.5">
        <h2 className="font-semibold">What it can send</h2>
        <p className="text-sm text-muted-foreground">
          {email.messages.length === 0 ? 'This app writes no email.'
            : waiting.length ? `${waiting.length} of ${email.messages.length} wait for an admin to read and allow.` : `All ${email.messages.length} have been read.`}
        </p>
      </header>
      <ul className="divide-y divide-border">
        {email.messages.map((m) => <MessageRow key={idOf(m)} m={m} workspace={workspace} appKey={appKey} mayAllow={email.may_turn_on} busy={busy} run={run} />)}
      </ul>
    </section>
  )
}

function MessageRow({ m, workspace, appKey, mayAllow, busy, run }: Omit<Part, 'email'> & { m: AppMessage; mayAllow: boolean }) {
  const [open, setOpen] = useState(false)
  const allowed = m.state === 'approved'
  return (
    <li className="px-4 py-3">
      <button type="button" aria-expanded={open} className="flex w-full flex-wrap items-center gap-2 text-left" onClick={() => setOpen(!open)}>
        <span className="font-medium">{m.name}</span>
        <Badge variant={allowed ? 'secondary' : 'outline'}>{STATE[m.state]}</Badge>
        {!m.setting_on && <Badge variant="outline">Off in the app's settings</Badge>}
        <span className="basis-full text-sm text-muted-foreground">
          To {m.to}, when {m.set_off_by} chooses “{m.action_label}”{m.bulk ? ', one or many at once' : ''}{m.delayable ? ', now or later' : ''}.
        </span>
      </button>
      {open && (
        <div className="mt-3 space-y-2">
          {m.paused_reason && <p className="text-sm">Paused: {m.paused_reason}.</p>}
          <p className="text-xs text-muted-foreground">
            {m.sample ? 'As it reads on made-up data:' : 'Its wording (the app has no sample record to fill it with):'}
          </p>
          <EmailText subject={m.sample?.subject ?? m.subject} body={m.sample?.body ?? m.body} />
          <p className="text-xs text-muted-foreground">
            {m.sample?.invite && 'It carries a calendar invite. '}
            {m.own_words && 'The person sending may write their own words; Canopy then shows them the email and asks first. '}
            It ends by saying the person got it because {m.why}.
          </p>
          {m.sample && m.sample.problems.length > 0 && (
            <ul className="list-disc pl-5 text-sm">
              {m.sample.problems.map((p, i) => <li key={i}>As written it would be held: {p.text}.</li>)}
            </ul>
          )}
          <div className="flex flex-wrap gap-2">
            {mayAllow && !allowed && (
              <Button size="sm" disabled={busy} onClick={() => run(() => updateAppMessage(workspace, appKey, m, { stopped: false, digest: m.digest }))}>Allow this message</Button>
            )}
            {m.state !== 'stopped' && (
              <Button size="sm" variant="outline" disabled={busy} onClick={() => run(() => updateAppMessage(workspace, appKey, m, { stopped: true, digest: '' }))}>
                {allowed ? 'Switch it off' : 'Never send this'}
              </Button>
            )}
            <Button size="sm" variant="ghost" disabled={busy} onClick={() => run(async () => `The test is ${(await testAppMessage(workspace, appKey, m)).status}.`)}>Send me a test</Button>
          </div>
          {allowed && m.approved_by && <p className="text-xs text-muted-foreground">Allowed by {m.approved_by}{m.approved_at ? `, ${when(m.approved_at)}` : ''}.</p>}
        </div>
      )}
    </li>
  )
}

function Outbox({ workspace, appKey, email, busy, run }: Part) {
  const [tab, setTab] = useState<Tab>((email.counts.held ?? 0) > 0 || !(email.counts.sent ?? 0) ? 'held' : 'sent,unknown')
  const [rows, setRows] = useState<AppEmailRow[] | null>(null)
  const [more, setMore] = useState(false)
  const [picked, setPicked] = useState<ReadonlySet<number>>(new Set())
  const [error, setError] = useState<string | null>(null)
  const count = useCallback((t: Tab) => t.split(',').reduce((n, s) => n + (email.counts[s] ?? 0), 0), [email.counts])
  const options = useMemo(() => TABS.map((t) => ({ value: t.value, label: `${t.label} ${count(t.value)}` })), [count])

  useEffect(() => {
    let gone = false
    setRows(null)
    setPicked(new Set())
    listAppEmails(workspace, appKey, tab).then((r) => { if (!gone) { setRows(r); setMore(r.length === 100 && !tab.startsWith('queued')) } },
      (e: unknown) => { if (!gone) setError(message(e)) })
    return () => { gone = true }
  }, [workspace, appKey, tab])

  const open = tab === 'held' || tab === 'queued,sending'
  const chosen = (rows ?? []).filter((r) => picked.has(r.id))
  const releasable = chosen.filter((r) => r.releasable)
  async function act(what: 'release' | 'discard', on: readonly AppEmailRow[]) {
    const n = on.length
    if (what === 'release' && n > 1 && !(await confirmAction({ title: `Send these ${n} emails?`, body: 'You have read why each was held. Your name is kept with them.', action: `Send ${n} emails` }))) return
    await run(async () => {
      const done = await actOnAppEmails(workspace, appKey, on.map((r) => r.id), what)
      const no = done.filter((d) => !d.ok)
      if (no.length) return `${done.length - no.length} done. ${no.length} not: ${no[0].status}.`
      return what === 'release' ? `Released ${n}.` : `Discarded ${n}: never sent.`
    })
  }
  return (
    <section aria-label="Emails it wrote" className="rounded-lg border border-border bg-card">
      <header className="space-y-2 border-b border-border px-4 py-2.5">
        <h2 className="font-semibold">What it wrote</h2>
        <div className="overflow-x-auto"><Segmented label="Which emails" value={tab} onChange={setTab} options={options} /></div>
        {open && (rows?.length ?? 0) > 1 && (
          <div className="flex flex-wrap items-center gap-2 text-sm">
            <label className="flex items-center gap-2">
              <input type="checkbox" checked={picked.size > 0 && picked.size === rows?.length}
                onChange={(e) => setPicked(new Set(e.target.checked ? rows?.map((r) => r.id) : []))} />
              {picked.size ? `${picked.size} chosen` : 'Choose all'}
            </label>
            {picked.size > 0 && (
              <>
                {tab === 'held' && <Button size="sm" disabled={busy || releasable.length === 0} onClick={() => act('release', releasable)}>Send {releasable.length}</Button>}
                <Button size="sm" variant="outline" disabled={busy} onClick={() => act('discard', chosen)}>Discard {chosen.length}</Button>
              </>
            )}
          </div>
        )}
      </header>
      {error ? <p className="p-4 text-sm text-destructive">{error}</p>
        : rows === null ? <Loading rows={3} className="p-4" />
          : rows.length === 0 ? <p className="p-4 text-sm text-muted-foreground">{tab === 'held' ? 'Nothing is waiting for a person.' : 'None.'}</p>
            : (
              <ul className="divide-y divide-border">
                {rows.map((r) => (
                  <EmailRow key={r.id} r={r} open={open} busy={busy} picked={picked.has(r.id)}
                    onPick={(yes) => setPicked((was) => { const now = new Set(was); if (yes) now.add(r.id); else now.delete(r.id); return now })}
                    onAct={(what) => act(what, [r])} />
                ))}
              </ul>
            )}
      {more && rows && (
        <div className="p-3 text-center">
          <Button size="sm" variant="outline" onClick={async () => {
            try {
              const next = await listAppEmails(workspace, appKey, tab, rows[rows.length - 1].id)
              setRows([...rows, ...next])
              setMore(next.length === 100)
            } catch (e) { setError(message(e)) }
          }}>Show earlier ones</Button>
        </div>
      )}
    </section>
  )
}

function EmailRow({ r, open, busy, picked, onPick, onAct }: {
  r: AppEmailRow; open: boolean; busy: boolean; picked: boolean; onPick: (yes: boolean) => void; onAct: (what: 'release' | 'discard') => void
}) {
  const [read, setRead] = useState(false)
  const who = r.hidden ? 'Someone in a record you may not read' : r.erased ? 'Address removed' : r.to
  return (
    <li className="flex gap-3 px-4 py-3">
      {open && <input type="checkbox" className="mt-1" aria-label={`Choose the email to ${who}`} checked={picked} onChange={(e) => onPick(e.target.checked)} />}
      <div className="min-w-0 flex-1 space-y-1 text-sm">
        <p className="break-words"><span className="font-medium">{who}</span> <span className="text-muted-foreground">{r.kind === 'test' ? 'a test of ' : ''}{r.name}</span></p>
        <p className="break-words">{r.state === 'held' ? `Held: ${r.reasons.map((x) => x.text).join('; ')}.` : `${r.status}.`}</p>
        <p className="text-xs text-muted-foreground">
          {when(r.created_at)}{r.by && `, by ${r.by}`}{r.released_by && `; ${r.state === 'discarded' ? 'stopped' : 'released'} by ${r.released_by}`}
        </p>
        {!r.hidden && !r.erased && r.body && (
          <button type="button" className="text-xs underline" aria-expanded={read} onClick={() => setRead(!read)}>{read ? 'Hide the email' : 'Read the email'}</button>
        )}
        {read && <EmailText subject={r.subject} body={r.body} />}
        {open && r.state !== 'sending' && (
          <div className="flex flex-wrap gap-2 pt-1">
            {r.releasable && <Button size="sm" disabled={busy} onClick={() => onAct('release')}>Send it</Button>}
            <Button size="sm" variant="outline" disabled={busy} onClick={() => onAct('discard')}>{r.state === 'queued' ? "Don't send" : 'Discard'}</Button>
          </div>
        )}
      </div>
    </li>
  )
}
