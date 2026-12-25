import { useCallback, useEffect, useState, type JSX } from 'react'
import { useLocation, useParams } from 'react-router-dom'
import { buttonVariants, CopyButton, Loading } from 'canopy-ui/ui'
import { useWorkspace } from '@/workspace/WorkspaceProvider'
import { listAgents, type AgentOut } from '@/api/agents'
import { listHostSites, type HostSite } from '@/api/hostSites'
import { roleAllows } from '@/lib/workspaceRoles'
import { ApiError } from '@/api/problem'
import { askAgentMessage, ConnectSiteForm } from '@/pages/hostSites/ConnectSiteForm'
import { SiteCard } from '@/pages/hostSites/SiteCard'
import { SiteHealthTable } from '@/pages/hostSites/SiteHealthTable'
import { PageHeader } from '@/components/PageHeader'

/**
 * Connect a site to canopy.
 *
 * Every one of these settings fails CLOSED and silently: a wrong URL, a
 * missing agent, a name that does not match, and the only symptom is a
 * launcher that never appears. So the page's job is less "expose fields" than
 * "say which ones this site needs, and what each is for". What a field is
 * called lives in `hostSites/fields.ts`.
 */
export function HostSitesPage(): JSX.Element | null {
  const { workspace: slug } = useParams()
  const { hash } = useLocation()
  const { workspaces } = useWorkspace()
  // Two tiers (lib/workspaceRoles): an admin reads the sites and runs Test
  // connection; only an owner registers, changes or disconnects one — a
  // registered key vouches for visitors as members of this workspace.
  const myRole = workspaces.find((w) => w.slug === slug)?.role
  const isOwner = roleAllows(myRole, 'own')
  const canTest = roleAllows(myRole, 'integrations')

  const [apps, setApps] = useState<HostSite[] | null>(null)
  const [agents, setAgents] = useState<AgentOut[]>([])
  const [loadError, setLoadError] = useState<string | null>(null)
  const [connectedId, setConnectedId] = useState<number | null>(null)

  const reload = useCallback(async () => {
    if (!slug) return
    try {
      setApps(await listHostSites(slug))
      setLoadError(null)
    } catch (e) {
      setLoadError(
        e instanceof ApiError && e.status === 403
          ? 'Only a workspace admin or owner can see host sites.'
          : e instanceof Error
            ? e.message
            : 'Could not load host sites.',
      )
    }
  }, [slug])

  useEffect(() => {
    void reload()
    void listAgents({ limit: 100 })
      // The list covers the workspaces below this one too, whose agents a site here cannot offer.
      .then((p) => setAgents(p.items.filter((a) => !a.workspace || a.workspace === slug)))
      .catch(() => setAgents([]))
  }, [reload, slug])

  // `#site-<id>` is a site's own address (the site agents API's `settings_url`):
  // its card renders after the list loads, so scroll to it then.
  useEffect(() => {
    if (!apps || !hash.startsWith('#site-')) return
    document.getElementById(hash.slice(1))?.scrollIntoView?.({ block: 'start' })
  }, [apps, hash])

  if (!slug) return null

  return (
    <div className="max-w-4xl space-y-6">
      <PageHeader
        title="Host sites"
        count={apps?.length}
        subtitle="Websites connected to this workspace. A connected site can show this workspace's agents to its visitors, report how a product is used, or both."
        actions={
          isOwner && !!apps?.length && (
            <a href="#connect-site" className={buttonVariants({ variant: 'outline', size: 'sm' })}>Connect a site</a>
          )
        }
      />

      {!isOwner && (
        <p className="text-[13px] text-muted-foreground">
          Only a workspace owner can connect or change a site{canTest ? '. You can test them.' : '.'}
          {canTest && (
            <>
              {' '}An agent can prepare a connection for an owner to check and sign with their passkey.{' '}
              <CopyButton text={askAgentMessage(slug)} className="min-h-6">Copy a message to send your agent</CopyButton>
            </>
          )}
        </p>
      )}
      {loadError && <p role="alert" className="text-sm text-destructive">{loadError}</p>}

      {apps && <SiteHealthTable apps={apps} />}

      <section aria-label="Connected sites" className="space-y-3">
        {apps === null && !loadError && <Loading />}
        {apps?.length === 0 && <p className="text-[13px] text-muted-foreground">No sites connected yet.</p>}
        {apps?.map((app) => (
          <SiteCard
            key={app.id}
            slug={slug}
            app={app}
            agents={agents}
            isOwner={isOwner}
            canTest={canTest}
            highlighted={hash === `#site-${app.id}` || connectedId === app.id}
            reload={reload}
          />
        ))}
      </section>

      {isOwner && (
        <ConnectSiteForm
          slug={slug}
          agents={agents}
          onConnected={async (site) => {
            setConnectedId(site.id)
            await reload()
          }}
        />
      )}
    </div>
  )
}
