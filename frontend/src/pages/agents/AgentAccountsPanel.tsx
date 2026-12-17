import { useEffect, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { Button } from 'canopy-ui/ui'

import {
  getAgentCredentialStatus,
  getGoogleMint,
  startGoogleMint,
  type AgentCredentialStatusOut,
  type GoogleMintOut,
} from '@/api/agents'
import { getAgentMailbox, type AgentMailboxOut } from '@/api/mail'
import { AccountRow } from '@/pages/agents/AccountRow'
import { ConnectionRows, ConnectionsBanner, useAgentConnections } from '@/pages/agents/AgentConnectionsPanel'
import { AgentGitHubSection } from '@/pages/agents/AgentGitHubSection'
import { declaresMailbox, followMint, GOG_TOKEN_REF, mintOutcome } from '@/pages/agents/googleMint'
import { leavePage } from '@/lib/leavePage'

// The agent's External accounts tab: the outside accounts it acts as, as ONE list,
// one row per account, every row alike: service name | status and one short detail |
// one action. GitHub first, then Google, Salesforce, and any other Connections
// provider. Rows from Connections are admin-only (the server enforces it too).

export function AgentAccountsPanel({
  agent,
  isAdmin = false,
}: {
  agent: {
    slug: string; email?: string | null; google_account?: string | null; name?: string; workspace?: string | null
    definition?: { source?: string } | null
  }
  isAdmin?: boolean
}) {
  const [rows, setRows] = useState<AgentCredentialStatusOut[] | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [params] = useSearchParams()
  // The sign-in finishes on one of the agent's runners after Google sends the person
  // back (`?google=pending&mint=…`), so the return trip FOLLOWS it to its end.
  const returnedMint = params.get('mint')
  const [finished, setFinished] = useState<GoogleMintOut | null>(null)
  const returned = finished
    ? { status: finished.outcome || (finished.status === 'done' ? 'ok' : 'expired'), account: finished.account,
        expected: finished.expected_account }
    : { status: params.get('google'), account: params.get('account'), expected: params.get('expected') }
  // The Google account it signs in as: `google_account` when set (an agent whose email
  // canopy hosts can still own a Google account, for Calendar/Drive), else its email.
  const googleAccount = agent.google_account?.trim() || null
  const outcome = mintOutcome(returned.status, {
    account: returned.account, agentEmail: returned.expected || googleAccount || agent.email,
  })
  const [progress, setProgress] = useState<string | null>(null)
  const [mailBox, setMailBox] = useState<AgentMailboxOut | null>(null)
  // A sign-in to finish in ANOTHER browser (the one signed in to the agent's Google
  // account): the consent link to copy there. Google's own mid-sign-in address is tied
  // to the browser it is in, so only this starting link can move between browsers.
  const [elsewhere, setElsewhere] = useState<{ url: string; copied: boolean } | null>(null)
  const conns = useAgentConnections(agent, isAdmin)

  useEffect(() => {
    getAgentCredentialStatus(agent.slug).then(setRows, () => setRows([]))
  }, [agent.slug])
  useEffect(() => {
    if (!agent.email?.trim()) return
    getAgentMailbox(agent.slug).then(setMailBox).catch(() => undefined)
  }, [agent.slug, agent.email])

  useEffect(() => {
    if (!returnedMint || params.get('google') !== 'pending') return
    let live = true
    void (async () => {
      const end = await followMint(() => getGoogleMint(agent.slug, returnedMint), (m) => m.status === 'done' || m.status === 'failed')
      if (!live) return
      if (end) {
        setFinished(end)
        if (end.status === 'done') getAgentCredentialStatus(agent.slug).then(setRows, () => undefined)
      } else {
        setError('The runner has not finished the sign-in yet — reload this page in a minute to see how it ended.')
      }
    })()
    return () => {
      live = false
    }
  }, [agent.slug, returnedMint, params])

  const connectMailbox = async (inAnotherBrowser = false) => {
    setBusy(true)
    setError(null)
    setElsewhere(null)
    try {
      const mint = await startGoogleMint(agent.slug)
      setProgress(`Asking ${mint.runner || 'the agent’s runner'} to prepare the Google sign-in…`)
      const ready = await followMint(() => getGoogleMint(agent.slug, mint.id), (m) => Boolean(m.authorize_url) || m.status === 'failed')
      if (!ready || !ready.authorize_url) {
        setProgress(null)
        setError(ready?.detail || `${mint.runner || 'The runner'} did not prepare the sign-in in time — it may be busy or offline. Try again.`)
        setBusy(false)
        return
      }
      if (inAnotherBrowser) {
        setElsewhere({ url: ready.authorize_url, copied: false })
        setProgress(`Open this link in the browser signed in to ${googleLogin || 'the agent’s Google account'}. `
          + 'This page shows the result when the sign-in finishes.')
        const end = await followMint(() => getGoogleMint(agent.slug, mint.id),
          (m) => m.status === 'done' || m.status === 'failed', { intervalMs: 3000, timeoutMs: 15 * 60_000 })
        setElsewhere(null)
        setProgress(null)
        if (end) {
          setFinished(end)
          if (end.status === 'done') getAgentCredentialStatus(agent.slug).then(setRows, () => undefined)
        } else {
          setError('The sign-in did not finish within 15 minutes — start it again.')
        }
        setBusy(false)
        return
      }
      // A TOP-LEVEL navigation, deliberately. Following the redirect inside
      // fetch() lands on Google's HTML with nothing shown to the user; only
      // leaving the page can render a consent screen.
      leavePage(ready.authorize_url)
    } catch (e) {
      setProgress(null)
      setError(e instanceof Error ? e.message : 'Could not start the Google sign-in')
      setBusy(false)
    }
  }

  // A canopy-hosted address has no Google mailbox to connect (apps/mail): it must not
  // imply a gog-token, nor read "Not connected" for something that needs nothing —
  // unless the agent declares a separate `google_account`, which it signs in to here.
  const hosted = mailBox?.kind === 'hosted'
  const googleLogin = googleAccount || (hosted ? null : agent.email)
  const hasMailbox = rows !== null && declaresMailbox(rows, googleLogin)
  const gog = rows?.find((r) => r.name === GOG_TOKEN_REF)
  const connected = Boolean(gog?.set)

  return (
    <div data-testid="agent-accounts">
      {outcome && (
        <p
          className={`mb-3 text-[13px] ${outcome.tone === 'ok' ? 'text-success' : 'text-destructive'}`}
          data-testid="google-mint-outcome"
        >
          {outcome.text}
          {outcome.link && (
            <>
              {' '}
              <Link to={outcome.link.href} className="font-medium text-primary hover:underline">
                {outcome.link.label}
              </Link>
            </>
          )}
        </p>
      )}
      <ConnectionsBanner conns={conns} />

      <div role="list" className="divide-y divide-border" data-testid="credential-status">
        {/* A stored agent has no repository, so no GitHub identity to lend it. */}
        {agent.definition?.source !== 'stored' && <AgentGitHubSection slug={agent.slug} />}
        {hasMailbox && (
          // Signing in is the only way a mailbox token is minted, so the action sits on its row.
          <AccountRow
            id="cred-mailbox"
            testId="credential-status-mailbox"
            name="Google (gog)"
            pill={connected ? { label: 'Connected', tone: 'success' } : { label: 'Not connected', tone: 'neutral' }}
            detail={googleLogin}
            action={
              <Button size="sm" variant={connected ? 'outline' : 'default'} disabled={busy} onClick={() => void connectMailbox(false)}>
                {connected ? 'Reconnect' : 'Connect Google'}
              </Button>
            }
          >
            {progress && !error && <p data-testid="google-mint-progress">{progress}</p>}
            {elsewhere && (
              <div className="mt-1 flex flex-wrap items-center gap-2" data-testid="google-mint-elsewhere">
                <input readOnly value={elsewhere.url} aria-label="Sign-in link"
                       className="w-full min-w-0 flex-1 rounded border border-border bg-muted px-2 py-1 font-mono text-[11px]"
                       onFocus={(e) => e.currentTarget.select()} />
                <a href="#copy" className="text-[12px] font-medium text-primary hover:underline"
                   onClick={(e) => {
                     e.preventDefault()
                     void navigator.clipboard?.writeText(elsewhere.url).then(
                       () => setElsewhere((cur) => (cur ? { ...cur, copied: true } : cur)), () => undefined)
                   }}>
                  {elsewhere.copied ? 'Copied' : 'Copy link'}
                </a>
              </div>
            )}
            {!busy && (
              <p className="text-[12px] text-muted-foreground">
                Signed in to {googleLogin || 'that Google account'} in a different browser?{' '}
                <a href="#another-browser" className="text-primary hover:underline" data-testid="google-mint-another-browser"
                   onClick={(e) => { e.preventDefault(); void connectMailbox(true) }}>
                  Get a link to open there
                </a>
              </p>
            )}
            {error && <p className="text-destructive">{error}</p>}
          </AccountRow>
        )}
        {hosted && !googleLogin && rows !== null && (
          // A hosted email has no Google login of its own; the agent may still own a
          // Google account (Calendar, Drive). Say where to name it, or it never gets one.
          <AccountRow
            testId="credential-status-google-account"
            name="Google account"
            pill={{ label: 'None named', tone: 'neutral' }}
            detail="Its email is canopy-hosted. If it has a Google account (Calendar, Drive), name it in Channels, then connect it here."
            action={<a href="#reach" className="text-[12px] text-primary hover:underline">Name one</a>}
          />
        )}
        {isAdmin && rows !== null && <ConnectionRows agent={agent} conns={conns} mailboxShown={hasMailbox} />}
        {hosted && (
          <AccountRow
            testId="credential-status-email"
            name="Email"
            pill={mailBox?.live ? { label: 'Canopy-hosted', tone: 'success' } : { label: 'Canopy-hosted, not routed', tone: 'warning' }}
            action={<a href="#reach" className="text-[12px] text-primary hover:underline">Channels</a>}
          />
        )}
      </div>
      {!hasMailbox && error && <p className="mt-3 text-[13px] text-destructive">{error}</p>}
    </div>
  )
}
