import { useEffect, useState, type JSX } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { getCsrfToken } from '@/api/base'
import { connectionStartAction, listMyConnections, type OwnAgentOut } from '@/api/connections'
import { getInstalledApp } from '@/api/workspaceApps'
import { scopedPath } from '@/lib/scopedLinks'
import { safeReturnTo } from './connectionWords'

/**
 * The lengths offered, as three big choices. `minutes` is what the start receives (apps/connections/views.py).
 * A week is chosen unless the person picks another: an hour meant a rep was asked again every hour.
 */
export const GRANT_CHOICES: readonly { label: string; minutes: number }[] = [
  { label: '1 day', minutes: 24 * 60 },
  { label: '7 days', minutes: 7 * 24 * 60 },
  { label: '30 days', minutes: 30 * 24 * 60 },
]
export const DEFAULT_GRANT_MINUTES = 7 * 24 * 60
/** The server's limits (`apps/connections/temporary.py::SHORTEST_GRANT`, `LONGEST_GRANT`), which it checks again. */
export const SHORTEST_GRANT_MINUTES = 5
export const LONGEST_GRANT_MINUTES = 30 * 24 * 60

/** "Saturday, December 5": the day a grant of `minutes` from `now` ends, in the viewer's own time. */
export function endsAt(minutes: number, now: Date = new Date()): string {
  return new Date(now.getTime() + minutes * 60_000).toLocaleString(undefined, {
    weekday: 'long', month: 'long', day: 'numeric', ...(minutes < 24 * 60 ? { hour: 'numeric', minute: '2-digit' } : {}),
  })
}

/**
 * The workspace app asking (`for_app`, `"<workspace>/<key>"`, which the start passes on after checking the
 * person may open it), or null for screens in no app.
 */
export function appOf(forApp: string | null): { workspace: string; key: string } | null {
  const m = /^([^/]+)\/([^/]+)$/.exec(forApp ?? '')
  return m ? { workspace: m[1], key: m[2] } : null
}

const plural = (s: string) => (/y$/i.test(s) ? s.slice(0, -1) + 'ies' : s + 's')
function words(list: string[]): string {
  return list.length <= 1 ? list.join('') : `${list.slice(0, -1).join(', ')} and ${list[list.length - 1]}`
}

/**
 * What an app says it does with `provider`, in plain words, from its manifest's connection lines
 * (`{provider, reads: [{method, path}], writes: [...]}`): e.g. "See the Salesforce records you can see" and
 * "Create and update leads, contacts and tasks when you click to". Only what the app declared: canopy
 * refuses anything else (apps/connections/calls.py).
 */
export function appUses(connections: readonly Record<string, unknown>[], provider: string, title: string): string[] {
  const line = connections.find((c) => c.provider === provider)
  if (!line) return []
  type Call = { method?: string; path?: string }
  const reads = (line.reads as Call[] | undefined) ?? []
  const writes = (line.writes as Call[] | undefined) ?? []
  const out: string[] = []
  if (reads.length) out.push(`See the ${title} records you can see`)
  const objects = [...new Set(writes.map((w) => /^sobjects\/([A-Za-z]+)/.exec(w.path ?? '')?.[1]).filter((o): o is string => !!o && !/Relation$/.test(o)))]
  const names = objects.map((o) => plural(o.replace(/Message$/, ' message').replace(/([a-z])([A-Z])/g, '$1 $2').toLowerCase()))
  if (names.length) out.push(`Create and update ${words(names)} when you click to`)
  else if (writes.length) out.push(`Make changes in ${title} when you click to`)
  return out
}

function titleOf(provider: string): string {
  return provider ? provider[0].toUpperCase() + provider.slice(1) : 'the account'
}

/**
 * "<App> wants to use your Salesforce" (`/w/:workspace/connections/:provider/allow?for_app=<ws>/<key>`): where
 * a person allows their own account for the app that asked, and for that app alone, for a length they
 * choose (apps/connections/temporary.py, `TemporaryAccess.for_app`). Without `for_app` it is for their pages
 * in this workspace that are in no app ("Use your Salesforce here"). canopy's start of such a grant sends any
 * link here (apps/connections/views.py, which checked the person may open that app), and only this page's
 * form, a CSRF-checked POST carrying `for_app` back, starts one; the provider's sign-in comes next and lands
 * back on `return_to`.
 *
 * Built for a phone first: one sentence, three big choices, one full-width button. What canopy does with
 * the sign-in is stated in full under "How this works" (folded, never removed).
 */
export function AllowAccessPage(): JSX.Element {
  const { workspace = '', provider = '' } = useParams()
  const [params] = useSearchParams()
  const returnTo = safeReturnTo(params.get('return_to'))
  const [title, setTitle] = useState(titleOf(provider))
  const [minutes, setMinutes] = useState<number>(DEFAULT_GRANT_MINUTES)
  // The app that asked: the grant is for it alone, so it leads.
  const forApp = params.get('for_app') ?? ''
  const asker = appOf(forApp)
  const askerWorkspace = asker?.workspace ?? ''
  const askerKey = asker?.key ?? ''
  const [app, setApp] = useState<{ name: string; uses: string[] } | null>(null)
  // Set by canopy's start for an agent's own login, which gets no grant: its pages use the agent's
  // connection (apps/connections/agent_logins.py). Believed only when the server says that agent is me.
  const ownAgentSlug = params.get('own_agent') ?? ''
  const [ownAgent, setOwnAgent] = useState<OwnAgentOut | null | undefined>(undefined)

  useEffect(() => {
    let cancelled = false
    listMyConnections()
      .then((v) => {
        const known = v.providers.find((p) => p.name === provider)
        if (cancelled) return
        if (known) setTitle(known.title)
        setOwnAgent(v.own_agent ?? null)
      })
      .catch(() => { if (!cancelled) setOwnAgent(null) /* the name from the address will do */ })
    return () => { cancelled = true }
  }, [provider])

  useEffect(() => {
    if (!askerKey) return
    let cancelled = false
    getInstalledApp(askerWorkspace, askerKey)
      .then((a) => { if (!cancelled) setApp({ name: a.name, uses: appUses(a.connections ?? [], provider, title) }) })
      .catch(() => { /* not an app this person can see: the page speaks for canopy, as before */ })
    return () => { cancelled = true }
  }, [askerWorkspace, askerKey, provider, title])

  if (ownAgentSlug && ownAgent === undefined) return <p className="text-sm text-muted-foreground">Loading…</p>
  if (ownAgentSlug && ownAgent?.slug === ownAgentSlug) {
    return <UseTheAgentsConnection agent={ownAgent} title={title} returnTo={returnTo} />
  }

  return (
    // pb-28: room under the page for the site-wide floating "Canopy AI" button, so it never covers the form
    <div className="mx-auto max-w-md space-y-5 pb-28" data-testid="allow-access">
      {app ? (
        <div className="space-y-3">
          <h1 className="text-xl font-semibold text-foreground">{app.name} wants to use your {title}</h1>
          <p className="text-sm text-foreground-secondary">
            Sign in to {title} once, and {app.name} works as you. Only {app.name} uses it. It can:
          </p>
          {app.uses.length > 0 && (
            <ul className="space-y-1.5 text-sm text-foreground" data-testid="app-uses">
              {app.uses.map((u) => <li key={u} className="flex gap-2"><span aria-hidden className="text-primary">•</span>{u}</li>)}
            </ul>
          )}
        </div>
      ) : (
        <div className="space-y-1.5">
          <h1 className="text-xl font-semibold text-foreground">Use your {title} here</h1>
          <p className="text-sm text-foreground-secondary">
            Sign in to {title} once, and your pages in this workspace that are not part of an app read it as you.
          </p>
        </div>
      )}
      <form method="post" action={connectionStartAction(provider, workspace)} className="space-y-5">
        <input type="hidden" name="csrfmiddlewaretoken" value={getCsrfToken()} />
        <input type="hidden" name="temporary" value="1" />
        <input type="hidden" name="for_screens" value="1" />
        <input type="hidden" name="return_to" value={returnTo} />
        {asker && <input type="hidden" name="for_app" value={forApp} />}
        <input type="hidden" name="minutes" value={String(minutes)} />
        <fieldset className="space-y-2">
          <legend className="mb-2 text-sm font-medium text-foreground">For how long?</legend>
          <div className="grid grid-cols-3 gap-2">
            {GRANT_CHOICES.map((c) => (
              <label key={c.minutes}
                className={`flex cursor-pointer items-center justify-center rounded-lg border px-2 py-3 text-sm font-medium transition-colors ${
                  minutes === c.minutes ? 'border-primary bg-primary/10 text-foreground' : 'border-border bg-card text-foreground-secondary hover:bg-muted'
                }`}>
                <input type="radio" name="length" className="sr-only" checked={minutes === c.minutes}
                  onChange={() => setMinutes(c.minutes)} />
                {c.label}
              </label>
            ))}
          </div>
          <p className="text-[13px] text-muted-foreground">
            Until {endsAt(minutes)}. You can end it sooner in Settings → Connections.
          </p>
        </fieldset>
        <div className="space-y-3">
          <button type="submit"
            className="w-full rounded-lg bg-primary px-4 py-3 text-sm font-semibold text-primary-foreground hover:bg-primary/90">
            Continue to {title}
          </button>
          <Link to={returnTo} className="block text-center text-sm text-muted-foreground hover:text-foreground">Not now</Link>
        </div>
      </form>
      <details className="text-[13px] text-muted-foreground">
        <summary className="cursor-pointer select-none">How this works</summary>
        <p className="mt-2">
          Until then canopy holds your {title} sign-in and can use it; it uses it only for{' '}
          {app ? `${app.name}'s pages` : 'your pages here that are not part of an app'}, and only for what
          {app ? ` ${app.name}` : ' they'} declared. When the time is up, canopy ends it at {title} and deletes it.
          You can end it sooner in Settings → Connections.
        </p>
      </details>
    </div>
  )
}

/** For an agent's own login: there is nothing to allow here, because the agent has one connection for its
 *  runs and its pages, and an admin of the agent makes it on the agent's accounts page. */
function UseTheAgentsConnection({ agent, title, returnTo }: { agent: OwnAgentOut; title: string; returnTo: string }): JSX.Element {
  const accounts = scopedPath(agent.workspace, `/agents/${encodeURIComponent(agent.slug)}/settings/accounts`)
  return (
    <div className="mx-auto max-w-md space-y-5 pb-28" data-testid="use-the-agents-connection">
      <h1 className="text-xl font-semibold text-foreground">{agent.name}&apos;s {title} is connected in one place</h1>
      <p className="text-sm text-foreground-secondary">
        You are signed in to canopy as {agent.name}. Pages you open use the {title} account connected on {agent.name}&apos;s
        accounts page, the same one {agent.name}&apos;s runs use, so there is nothing to allow here.
      </p>
      <p className="text-sm text-foreground-secondary">
        If it isn&apos;t connected yet, an admin of {agent.name} signs in to canopy as themselves, opens{' '}
        <Link to={accounts} className="text-primary hover:underline">{agent.name}&apos;s accounts page</Link> and
        connects {title} there, leaving &quot;canopy-web can use this&quot; on.
      </p>
      <Link to={returnTo} className="block text-sm text-muted-foreground hover:text-foreground">Go back</Link>
    </div>
  )
}
