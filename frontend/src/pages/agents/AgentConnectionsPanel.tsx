import { Fragment, useCallback, useEffect, useState, type FormEvent } from 'react'
import { Link, useLocation, useSearchParams } from 'react-router-dom'
import {
  connectionStartAction,
  disconnectAgentConnection,
  listAgentConnections,
  type ConnectionOut,
  type ConnectionsView,
} from '@/api/connections'
import { getCsrfToken } from '@/api/base'
import { ApiError } from '@/api/problem'
import { ConnectionDetails, ConnectOutcome, Reach, SharingStatus, disconnected, lastUsed, listed, missingScopes, sharePath } from '@/components/settings/ConnectionsPanel'
import { Button } from 'canopy-ui/ui'
import { AccountRow } from '@/pages/agents/AccountRow'
import { roleAllows } from '@/lib/workspaceRoles'
import { scopedPath } from '@/lib/scopedLinks'
import { useAuth } from '@/auth/AuthProvider'
import { AgentScreenShares } from './AgentScreenShares'
import { useWorkspaceRole } from '@/workspace/WorkspaceProvider'
import { useVaultUnlock } from '@/vault/useVaultUnlock'
import { passkeyOpenedHere } from '@/vault/userKey'
import { failureMessage, outcomeOf, reportConnect } from '@/vault/connectReport'

/**
 * What an agent can act as through connections: its own, and ones lent to it by
 * another agent or a person. Admin-only (the server enforces it too).
 *
 * Disconnecting asks for a fresh passkey; the API client's step-up middleware
 * prompts and retries, so this just calls DELETE.
 *
 * One row per connection (and one per provider with nothing connected) in the
 * accounts list, using AccountRow; nothing provider-specific here except that
 * Google folds into the mailbox row (see ConnectionRows).
 *
 * Connecting is a form POST (CSRF-checked), never a link: the server refuses a
 * GET that names an agent, and asks the provider for a fresh login where it
 * supports one, so the account attached is the one the admin types in — the
 * agent's — not whichever session their browser happens to hold.
 *
 * The Connected page opens the admin's vault key once, on the way back, to finish the
 * connect. A key that won't open there would leave the sign-in made and the agent
 * unconnected, so in a browser where no passkey has opened it lately
 * (`passkeyOpenedHere`) the Connect tap opens it first (with the tap's own gesture, so
 * the prompt shows) and stops before the provider, saying why, if it won't. Where one
 * has, the tap goes straight to the provider: one passkey touch for the whole connect.
 *
 * An agent connects with its OWN workspace's app (its admin sets it up under
 * the workspace's Settings → Connections), so the start URL names that workspace.
 * A connection works only while its owning agent is in the workspace whose app
 * made it (`usable`): one made before the agent moved is shown as such, with
 * Disconnect only, and the Connect button returns for the agent's workspace. A
 * Reconnect goes to the connection's own workspace (`c.workspace`), never the
 * provider row's: after a move those differ, and the server refuses the other.
 */
type Agent = { slug: string; name?: string; workspace?: string | null }

/** Everything the connection rows and their banner share: one fetch, one place for the
 *  busy/notice/error state. Pass `enabled: false` for someone who may not see them. */
export function useAgentConnections(agent: Agent, enabled = true) {
  const [data, setData] = useState<ConnectionsView | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState<string | null>(null)
  const [notice, setNotice] = useState('')
  const { pathname } = useLocation()
  const [params, setParams] = useSearchParams()
  const outcome = params.get('connection') ? params : null
  // The agent's workspace: the API names it on every provider row.
  const workspace = data?.providers.find((p) => p.workspace)?.workspace || agent.workspace || ''

  const load = useCallback(() => {
    if (!enabled) return
    listAgentConnections(agent.slug).then((d) => { setData(d); setError('') }).catch((e) => {
      // Its admins' alone, whatever the workspace role: for anyone else there is nothing to show.
      if (e instanceof ApiError && (e.status === 403 || e.status === 404)) setError('')
      else setError('Could not read the agent’s connections.')
    })
  }, [agent.slug, enabled])
  useEffect(load, [load, outcome?.get('status')])
  function dismiss() {
    const next = new URLSearchParams(params)
    for (const k of ['connection', 'status', 'reason']) next.delete(k)
    setParams(next, { replace: true })
  }

  async function run(id: string, what: () => Promise<string>) {
    setBusy(id)
    setError('')
    setNotice('')
    try {
      setNotice(await what())
      load()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'That did not work.')
    } finally {
      setBusy(null)
    }
  }
  return { data, error, busy, notice, pathname, outcome, workspace, load, dismiss, run }
}
export type AgentConnections = ReturnType<typeof useAgentConnections>

/** The result banner after a sign-in, and any error or notice: sits at the top of the tab. */
export function ConnectionsBanner({ conns }: { conns: AgentConnections }) {
  const { data, error, notice, outcome, dismiss } = conns
  return (
    <>
      {data && <ConnectOutcome params={outcome} onDismiss={dismiss} knownProviders={data.providers} />}
      {error && <p className="mb-3 text-[13px] text-destructive">{error}</p>}
      {notice && <p role="status" className="mb-3 text-[13px] text-success">{notice}</p>}
    </>
  )
}

/** Google is two paths while agents move over: the agent's older mailbox sign-in, which gog reads
 *  (its own row, "Google (gog)"), and its Google connection, made with the workspace's agents client:
 *  the one Google's MCP servers take and the one it can lend. Both rows show, so an agent with a
 *  mailbox can still be connected the new way. */
const MAILBOX_GOOGLE = 'google'
const BESIDE_GOG = 'Its Google account for Google’s MCP servers and lending, through the workspace’s agents client. '
  + 'Separate from the gog sign-in above, which keeps working.'

/** What the agent's one Salesforce connection covers (apps/connections/agent_logins.py). */
const oneConnection = (name: string) => `Used by ${name}’s runs, by pages opened as ${name}, and by any agent you lend it to`

function rank(name: string): number {
  return name === 'google' ? 0 : name === 'salesforce' ? 1 : 2
}

export function ConnectionRows({ agent, conns, mailboxShown }: { agent: Agent; conns: AgentConnections; mailboxShown: boolean }) {
  const { data, busy, pathname, workspace, load, run } = conns
  const email = useAuth().user?.email ?? ''
  const canSetUp = roleAllows(useWorkspaceRole(workspace), 'integrations')
  if (data === null) return null
  const providers = [...data.providers].sort(
    (a, b) => rank(a.name) - rank(b.name) || a.title.localeCompare(b.title),
  )
  return (
    <>
      {providers.map((p) => {
        const rows = listed(data.connections).filter((c) => c.provider === p.name)
        const besideGog = p.name === MAILBOX_GOOGLE && mailboxShown
        const title = p.title
        // A connection left behind by a move does not count: connect again here.
        const own = rows.filter((c) => !c.granted_from && c.usable)
        const start = { action: connectionStartAction(p.name, p.workspace || workspace), returnTo: pathname, agent: agent.slug, provider: p.name }
        return (
          <Fragment key={p.name}>
            {rows.map((c) => (
              <ConnectionRow
                key={c.id}
                title={title}
                c={c}
                start={{ ...start, provider: c.provider, action: connectionStartAction(c.provider, c.workspace ?? '') }}
                busy={busy === c.id}
                returnTo={pathname}
                agent={agent}
                canChange={!!email && !!c.connected_by_email && c.connected_by_email.toLowerCase() === email.toLowerCase()}
                onChanged={load}
                onDisconnect={() => run(c.id, async () => disconnected(await disconnectAgentConnection(agent.slug, c.id), c.owner_key_replaced))}
              />
            ))}
            {!p.configured ? (
              <AccountRow
                testId={`agent-connection-provider-${p.name}`}
                name={title}
                pill={{ label: 'Not set up', tone: 'neutral' }}
                detail={p.name === MAILBOX_GOOGLE ? 'This workspace has no Google (AI) app yet'
                  : 'Not set up for this workspace'}
                action={
                  canSetUp && workspace ? (
                    <Link to={scopedPath(workspace, '/settings/connections')} className="text-[12px] text-primary hover:underline">
                      Set it up
                    </Link>
                  ) : null
                }
              />
            ) : own.length === 0 ? (
              <AccountRow
                testId={`agent-connection-provider-${p.name}`}
                name={title}
                pill={{ label: 'Not connected', tone: 'neutral' }}
                detail={besideGog ? BESIDE_GOG : p.name === 'salesforce' ? oneConnection(agent.name || agent.slug) : undefined}
                action={<ConnectForm label={`Connect ${p.title}`} primary {...start} />}
              />
            ) : null}
          </Fragment>
        )
      })}
    </>
  )
}

interface StartForm {
  action: string
  returnTo: string
  agent: string
  provider: string
}

/** Starts an agent's connect: a full-page form POST carrying the CSRF token, after checking the
 *  vault key opens when this browser hasn't seen a passkey open it lately (see the module comment). */
export function ConnectForm({ label, action, returnTo, agent, provider, primary = false }: { label: string; primary?: boolean } & StartForm) {
  const vault = useVaultUnlock()
  const userId = useAuth().user?.user_id
  const [checking, setChecking] = useState(false)
  const [error, setError] = useState('')
  async function onSubmit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault()
    const form = e.currentTarget
    if (passkeyOpenedHere(userId)) {
      form.submit()
      return
    }
    setChecking(true)
    setError('')
    try {
      await vault.unlock()
    } catch (err) {
      reportConnect({ key: provider, agent, step: 'preflight', trigger: 'tap', outcome: outcomeOf(err), error: err })
      setError(`Not connected yet: ${failureMessage(err, 'tap')}`)
      setChecking(false)
      return
    }
    reportConnect({ key: provider, agent, step: 'preflight', trigger: 'tap', outcome: 'ok' })
    form.submit()
  }
  // The passphrase dialog sits beside the form, never in it: its own submit would bubble here.
  return (
    <>
    <form method="post" action={action} className="inline-block" onSubmit={(e) => void onSubmit(e)}>
      <input type="hidden" name="csrfmiddlewaretoken" value={getCsrfToken()} />
      <input type="hidden" name="return_to" value={returnTo} />
      <input type="hidden" name="agent" value={agent} />
      <Button type="submit" size="sm" variant={primary ? 'default' : 'outline'} disabled={checking}>
        {checking ? 'Opening your vault key…' : label}
      </Button>
      {error && <p role="alert" className="mt-1 max-w-xs text-[12px] text-destructive">{error}</p>}
    </form>
    {vault.element}
    </>
  )
}

function ConnectionRow({
  title, c, start, busy, returnTo, canChange, agent, onDisconnect, onChanged,
}: {
  title: string
  agent: { slug: string; name?: string }
  c: ConnectionOut
  start: StartForm
  busy: boolean
  returnTo: string
  canChange: boolean
  onDisconnect: () => void
  onChanged: () => void
}) {
  // One lent to this agent: its owner changes or withdraws it by sharing again, not here.
  const lent = !!c.granted_from
  const where = c.workspace_name || c.workspace
  const missing = c.usable ? missingScopes(c) : ''
  // A first connect whose owner never finished it (stored it for the agent): Finish, on the
  // connection's own page, before the sweep removes it.
  const unfinished = !lent && !!c.unfinished
  const name = agent.name || agent.slug
  // Connecting an agent means it has the account: its own that isn't usable by it is a reconnect
  // that didn't finish.
  const needsReconnect = c.usable && !unfinished && (c.needs_reconnect || missing !== '' || (!lent && c.state === 'unshared'))
  const pill: { label: string; tone: 'success' | 'warning' } = unfinished
    ? { label: 'Not finished', tone: 'warning' }
    : !c.usable
    ? { label: 'Not working', tone: 'warning' }
    : needsReconnect
      ? { label: 'Reconnect needed', tone: 'warning' }
      : lent && c.state === 'unshared'
        ? { label: 'Not shared yet', tone: 'warning' }
        : { label: 'Connected', tone: 'success' }
  return (
    <AccountRow
      testId={`agent-connection-${c.id}`}
      name={title}
      pill={pill}
      detail={[c.account_label, lastUsed(c), lent && `Lent by ${c.granted_from}`].filter(Boolean).join(' · ')}
      action={
        !lent ? (
          <>
            {unfinished && canChange && (
              <Link to={sharePath(c, returnTo)} className="inline-flex items-center rounded bg-primary px-3 py-1 text-[12px] font-medium text-primary-foreground hover:bg-primary/90">
                Finish
              </Link>
            )}
            {needsReconnect && <ConnectForm label="Reconnect" {...start} />}
            <Button size="sm" variant="outline" disabled={busy} onClick={onDisconnect}>
              {busy ? 'Working…' : 'Disconnect'}
            </Button>
          </>
        ) : null
      }
    >
      <Reach c={c} />
      {unfinished ? (
        <p className="text-warning" data-testid="unfinished">
          {`Signed in as ${c.account_label}, but ${name} can't use it until `}
          {canChange ? 'you finish connecting it' : `${c.connected_by_email || 'the person who connected it'} finishes connecting it`}
          . If nobody does, it is removed an hour after the sign-in.
        </p>
      ) : !c.usable ? (
        <p className="text-warning">
          {lent
            ? `${c.granted_from} is no longer in ${where}, where this was made, so it no longer works.`
            : `Made in ${where} before the move — disconnect it and connect here.`}
        </p>
      ) : lent ? (
        c.needs_reconnect ? <p className="text-warning">Reconnect required: its owner must reconnect it.</p>
          : c.state === 'unshared' ? <p className="text-warning">Not shared yet: its owner must share it again before this agent can use it.</p>
          : missing ? <p className="text-warning">Its owner must reconnect to allow: {missing}</p> : null
      ) : (
        <>
          <SharingStatus
            c={c}
            returnTo={returnTo}
            canChange={canChange}
            onChanged={onChanged}
            owner={agent}
            screens={c.provider_calls ? (
              <AgentScreenShares connectionId={c.id} agentName={name} workspace={c.workspace ?? ''} serverUse={!!c.server_use} />
            ) : null}
          />
          {!c.needs_reconnect && missing && <p className="text-warning">Reconnect to allow: {missing}</p>}
        </>
      )}
      <ConnectionDetails c={c} returnTo={returnTo} canChange={canChange} onChanged={onChanged} />
    </AccountRow>
  )
}
