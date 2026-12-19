import type { JSX } from 'react'
import { Link, Navigate, useLocation, useParams, useSearchParams } from 'react-router-dom'
import { Button } from 'canopy-ui/ui'
import type { ShareStateOut } from '@/api/connections'
import { ObjectPage } from '@/components/objectPage/ObjectPage'
import { scopedPath } from '@/lib/scopedLinks'
import { ConnectionAccount, ConnectionSettings, reconnectHref } from './ConnectionSettings'
import { ConnectionShares } from './ConnectionShares'
import { accountWords, safeReturnTo } from './connectionWords'
import { NOT_YOURS, useConnectionShare } from './useConnectionShare'

const KEY_MOVED = 'To share it, disconnect it in Settings, then connect it again.'
const UNSAFE = "This connection can't be opened safely. Reconnect it."

/** Its status beside its name, in words: whether anyone can use it yet. */
export function statusWords(s: ShareStateOut): { text: string; warn: boolean } {
  if (s.state === 'revoking') return { text: 'Disconnecting', warn: true }
  if (s.state === 'unshared' && s.owner_agent && !s.statement) return { text: 'Not finished', warn: true }
  if (s.state === 'unshared' && s.statement) return { text: 'Needs sharing again', warn: true }
  if (s.state === 'unshared') return { text: s.server?.reachable ? 'Project screens and apps' : 'Not shared yet', warn: !s.server?.reachable }
  return { text: 'Shared', warn: false }
}

const capitalised = (s: string) => s.charAt(0).toUpperCase() + s.slice(1)

/**
 * A connection's page (`/w/:workspace/connections/:id`), laid out like a project's: its account in words, its
 * owner and status, then who it is SHARED WITH (`ConnectionShares`, the same section a project and an app have),
 * wrapped in what only a connection has: the account above (`ConnectionAccount`), where else it is used and
 * how to manage it below (`ConnectionSettings`). Settings and an agent's Accounts rows link here, and so
 * does a sign-in that named limits or an agent.
 *
 * Nothing on arrival asks for a passkey: the list comes from the server. Taking an agent or a team off, and what
 * each may do, apply at once with no passkey. Adding one, or changing the computers or canopy-web, unlocks once
 * (the passkey), then signs and seals at once (`useConnectionShare`).
 *
 * An agent's first connect that the Connected page could not finish lands here with the finish prompt: one
 * Finish, one passkey. `?agent=<slug>` (from a sign-in that named one) offers that agent, never shares with it
 * until the owner presses the button. `?turn_on=canopy-web` says how to turn on project screens and apps.
 */
export function ConnectionPage(): JSX.Element | null {
  const { workspace = '', id = '' } = useParams()
  const [params] = useSearchParams()
  const returnTo = safeReturnTo(params.get('return_to'))
  const turnOnCanopyWeb = params.get('turn_on') === 'canopy-web'
  const forAgent = params.get('agent') ?? ''
  const share = useConnectionShare(id)
  const { state, busy, error, notice } = share

  if (share.notYours) {
    return (
      <div className="max-w-2xl space-y-2">
        <p role="alert" className="text-sm text-destructive">{NOT_YOURS}</p>
        <Link to={returnTo} className="text-sm text-primary underline">Back</Link>
      </div>
    )
  }
  if (share.notOwnerKey) {
    return (
      <div className="max-w-2xl space-y-2">
        <p role="alert" className="text-sm text-destructive">{share.notOwnerKey}</p>
        <p className="text-sm text-foreground">{KEY_MOVED}</p>
        <Link to={returnTo} className="text-sm text-primary underline">Back</Link>
      </div>
    )
  }
  if (share.loadError) return <p className="max-w-2xl text-sm text-destructive">{share.loadError}</p>
  if (!state) return <div className="h-32 max-w-2xl animate-pulse rounded-lg bg-muted" />

  const owner = state.owner_agent
  const ownerName = owner ? owner.name || owner.slug : ''
  const words = accountWords(state.provider, state.account_label, { title: state.title, owner: ownerName })
  // An agent's first connect: nothing lists it as connected until this is shared.
  const finishing = !!owner && state.state === 'unshared' && !state.statement
  // The agent a sign-in named, offered until it has it; only one the owner may lend to.
  const lent = new Set((state.granted ?? []).map((g) => g.id))
  const asked = state.agents.find((a) => a.slug === forAgent && a.id !== owner?.id && !lent.has(a.id))
  const status = statusWords(state)
  const reconnect = reconnectHref(state, workspace, returnTo)

  return (
    <ObjectPage
      title={capitalised(words)}
      context="Connector"
      status={<span data-testid="connection-status" className={`rounded px-1.5 py-0.5 text-[11px] ${status.warn ? 'bg-warning/15 text-warning' : 'bg-success/15 text-success'}`}>{status.text}</span>}
      subtitle={owner ? `${ownerName}'s own connection, in ${workspace}. You can lend it to other agents you administer.`
        : `Your own connection, in ${workspace}. Choose which agents, computers and screens may use it.`}
      actions={<Link to={returnTo} className="text-primary hover:underline">Done</Link>}
    >
      <div className="max-w-2xl space-y-4" data-testid="connection-page" aria-busy={busy}>
        {share.unsafe && (
          <div role="alert" className="space-y-2 rounded border border-destructive/30 bg-destructive/10 p-3 text-[13px] text-destructive">
            <p>{UNSAFE}</p>
            <a href={reconnect} className="inline-flex rounded bg-primary px-3 py-1.5 text-[13px] font-medium text-primary-foreground hover:bg-primary/90">
              Reconnect
            </a>
          </div>
        )}
        {finishing && (
          <div data-testid="finishing" className="space-y-2 rounded border border-warning/40 bg-warning/10 p-3 text-[13px] text-foreground">
            <p>{ownerName} isn't connected until you finish, with your passkey. A connection nobody finishes is removed after an hour.</p>
            <Button disabled={busy || share.unsafe} onClick={() => void share.apply({ addAgents: asked ? [asked.id] : [] })}>
              Finish connecting {ownerName}
            </Button>
          </div>
        )}
        {asked && !finishing && (
          <div data-testid="asked" className="space-y-2 rounded border border-border bg-muted/40 p-3 text-[13px] text-foreground">
            <p>You connected this for {asked.name}. It can use it once you share it, with your passkey.</p>
            <Button disabled={busy || share.unsafe} onClick={() => void share.apply({ addAgents: [asked.id] })}>
              Share with {asked.name}
            </Button>
          </div>
        )}
        {notice && <p role="status" className="text-[13px] text-foreground">{notice}</p>}
        {error && <p role="alert" className="text-[13px] text-destructive">{error}</p>}
        <ConnectionAccount share={share} />
        <ConnectionShares share={share} workspace={workspace} />
        <ConnectionSettings share={share} workspace={workspace} returnTo={returnTo} turnOnCanopyWeb={turnOnCanopyWeb} />
        {share.element}
      </div>
    </ObjectPage>
  )
}

/** The old address, `/w/:workspace/connections/:id/share`, which emailed links and old bookmarks still carry:
 *  the connection's page, with its query (`return_to`, `agent`, `turn_on`) kept. */
export function ShareConnectionRedirect(): JSX.Element {
  const { workspace = '', id = '' } = useParams()
  const { search, hash } = useLocation()
  return <Navigate to={`${scopedPath(workspace, `/connections/${encodeURIComponent(id)}`)}${search}${hash}`} replace />
}
