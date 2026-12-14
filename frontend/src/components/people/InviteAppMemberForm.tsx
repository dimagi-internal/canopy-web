import { useId, useState, type FormEvent, type JSX } from 'react'
import { copyText } from 'canopy-ui/lib'
import { Button, Input } from 'canopy-ui/ui'

import { createInvite, type InviteOut } from '@/api/workspaces'
import { errorText } from '@/api/problem'
import { emailOutcomeText, inviteLink, type EmailStatus } from '@/pages/workspaceInvites'
import { RoleSelect, ROLE_SELECT_CLASS, ROLE_TEXT_CLASS } from './RoleSelect'
import { roleOptions } from './roles'

/** An app someone can be invited to use, and the app roles an app member may hold in it. */
export interface InvitableApp {
  key: string
  name: string
  roles: readonly string[]
}

/**
 * Invite someone to use one app as an APP MEMBER (docs/architecture/access.md § App members):
 * email, app (fixed when there is one), app role, Send. Accepting puts them in that app at that
 * app role and in nothing else of the workspace. The link is shown after sending, since the email
 * can fail or be off.
 */
export function InviteAppMemberForm({
  workspace,
  apps,
  onInvited,
}: {
  workspace: string
  apps: readonly InvitableApp[]
  onInvited?: (invite: InviteOut) => void
}): JSX.Element | null {
  const uid = useId()
  const [email, setEmail] = useState('')
  const [appKey, setAppKey] = useState(apps[0]?.key ?? '')
  const [role, setRole] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [sent, setSent] = useState<{ email: string; link: string; status: EmailStatus | null } | null>(null)
  const [copied, setCopied] = useState(false)

  const app = apps.find((a) => a.key === appKey) ?? apps[0]
  if (!app) return null
  const appRole = app.roles.includes(role) ? role : (app.roles[0] ?? '')

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    const value = email.trim()
    if (!value || !appRole || busy) return
    setBusy(true)
    setError(null)
    setSent(null)
    setCopied(false)
    try {
      const inv = await createInvite(workspace, value, 'app_member', { [app.key]: appRole })
      setEmail('')
      setSent({ email: inv.email, link: inviteLink(inv.token), status: inv.email_status ?? null })
      onInvited?.(inv)
    } catch (e2) {
      setError(errorText(e2, 'That did not work.'))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="flex flex-col gap-1">
      <form onSubmit={(e) => void submit(e)} className="flex flex-wrap items-end gap-2">
        <div className="min-w-[12rem] flex-1">
          <label htmlFor={`${uid}-email`} className="mb-1 block text-[11px] text-muted-foreground">Email</label>
          <Input id={`${uid}-email`} type="email" required value={email}
                 onChange={(e) => setEmail(e.target.value)} placeholder="name@example.com" />
        </div>
        {apps.length > 1 && (
          <div>
            <label htmlFor={`${uid}-app`} className="mb-1 block text-[11px] text-muted-foreground">App</label>
            <select id={`${uid}-app`} className={`${ROLE_SELECT_CLASS} normal-case`} value={app.key} onChange={(e) => setAppKey(e.target.value)}>
              {apps.map((a) => <option key={a.key} value={a.key}>{a.name}</option>)}
            </select>
          </div>
        )}
        <div>
          {app.roles.length > 1 ? (
            <label htmlFor={`${uid}-role`} className="mb-1 block text-[11px] text-muted-foreground">App role</label>
          ) : (
            <span className="mb-1 block text-[11px] text-muted-foreground">App role</span>
          )}
          {app.roles.length > 1 ? (
            <RoleSelect id={`${uid}-role`} value={appRole} options={roleOptions(app.roles)} onChange={setRole} />
          ) : (
            <span className={ROLE_TEXT_CLASS}>{appRole}</span>
          )}
        </div>
        <Button type="submit" disabled={busy || !email.trim() || !appRole}>
          {busy ? 'Sending…' : `Invite to ${app.name}`}
        </Button>
      </form>
      {error && <p role="alert" className="m-0 text-[12px] text-destructive">{error}</p>}
      {sent && (
        <div className={sent.status === 'sent'
          ? 'mt-2 rounded-lg border border-success/30 bg-success/5 p-3'
          : 'mt-2 rounded-lg border border-warning/30 bg-warning/5 p-3'}>
          <p className="text-[12px] font-semibold text-foreground">{emailOutcomeText(sent.status, sent.email)}</p>
          <div className="mt-2 flex items-center gap-2">
            <code className="min-w-0 flex-1 truncate rounded bg-background px-2 py-1 text-[12px] text-foreground-secondary">
              {sent.link}
            </code>
            <Button type="button" size="sm" variant="outline"
                    onClick={() => void copyText(sent.link).then((ok) => ok && setCopied(true))}>
              {copied ? 'Copied!' : 'Copy link'}
            </Button>
          </div>
        </div>
      )}
    </div>
  )
}
