import { useState, type JSX, type ReactNode } from 'react'
import { Button, confirmAction, Switch } from 'canopy-ui/ui'
import { type AgentOut } from '@/api/agents'
import { revokeHostSite, updateHostSite, type HostSite } from '@/api/hostSites'
import { SettingRow } from '@/components/objectPage/SettingRow'
import { ConnectionTester } from '@/pages/hostSites/ConnectionTester'
import { SITE_FIELDS, siteRefusal } from '@/pages/hostSites/fields'
import { AgentPicker, DefaultAgentPicker, HostGrantEditor, ReplyPushEditor } from '@/pages/hostSites/HostGrantEditor'
import { FillFromSite } from '@/pages/hostSites/SiteFactsTable'
import { SiteNeedsSection } from '@/pages/hostSites/SiteNeedsTable'

function Row({ label, children }: { label: string; children: ReactNode }): JSX.Element {
  return (
    <div className="sm:flex sm:gap-3">
      <dt className="shrink-0 text-muted-foreground sm:w-32">{label}</dt>
      <dd className="min-w-0 break-words text-foreground">{children}</dd>
    </div>
  )
}

/** What canopy holds for the site, by the names the form asked for it with. */
function SiteFacts({ app }: { app: HostSite }): JSX.Element {
  const keys = app.public_keys.length
  return (
    <dl className="space-y-1 text-[13px]">
      {(app.jwks_url || keys === 0) && (
        <Row label={SITE_FIELDS.jwks_url}>
          {app.jwks_url || <span className="text-warning">None, so canopy cannot check anything this site sends</span>}
        </Row>
      )}
      {keys > 0 && <Row label={SITE_FIELDS.public_keys}>{keys === 1 ? 'Pasted' : `${keys} pasted`}</Row>}
      <Row label={SITE_FIELDS.origins}>
        {app.origins.length ? app.origins.join(', ') : 'None, so it has no agent panel'}
      </Row>
    </dl>
  )
}

/** One connected site: what canopy holds, the agents it may offer, and the settings only some sites need, folded. */
export function SiteCard({ slug, app, agents, isOwner, canTest, highlighted, reload }: {
  slug: string
  app: HostSite
  agents: AgentOut[]
  isOwner: boolean
  canTest: boolean
  highlighted: boolean
  reload: () => Promise<void>
}): JSX.Element {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const mayChange = isOwner && !app.revoked

  async function run(what: () => Promise<unknown>) {
    setBusy(true)
    setError(null)
    try {
      await what()
      await reload()
    } catch (e) {
      setError(siteRefusal(e instanceof Error ? e.message : 'Something went wrong.').text)
    } finally {
      setBusy(false)
    }
  }
  const save = (change: Parameters<typeof updateHostSite>[2]) => void run(() => updateHostSite(slug, app.id, change))

  async function disconnect() {
    const yes = await confirmAction({
      title: `Disconnect ${app.name}?`,
      body: 'It stops at once: it can no longer show agents, say who its visitors are, or report for a product. To use it again, you would connect it again.',
      action: 'Disconnect',
      destructive: true,
    })
    if (yes) await run(() => revokeHostSite(slug, app.id))
  }

  return (
    <section
      id={`site-${app.id}`}
      aria-labelledby={`site-${app.id}-name`}
      className={`scroll-mt-20 space-y-3 rounded-lg border bg-card p-4 ${highlighted ? 'border-primary' : 'border-border'}`}
    >
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <h3 id={`site-${app.id}-name`} className="text-sm font-semibold break-words text-foreground">
            {app.name}
            {app.revoked && <span className="ml-2 text-xs font-normal text-destructive">disconnected</span>}
          </h3>
          {app.shows_on_canopy_pages && (
            <p className="text-xs text-primary">Shown on canopy's own pages</p>
          )}
          {app.asserts_verified_email && (
            // Set by a canopy superuser, never here: the person a trusted
            // address keys is canopy-wide. Changing the site's keys clears it.
            <p className="text-xs text-primary">
              Trusted for visitors' email — they can choose to let agents remember them
            </p>
          )}
          {app.may_call_claude && !app.can_set_may_call_claude && (
            <p className="text-xs text-primary">May call Claude on canopy's subscriptions</p>
          )}
        </div>
        {mayChange && (
          // This workspace's own registration. Another workspace using
          // the same system registered it separately.
          <Button
            size="sm"
            variant="ghost"
            disabled={busy}
            aria-label={`Disconnect ${app.name}`}
            onClick={() => void disconnect()}
          >
            Disconnect
          </Button>
        )}
      </div>
      {error && <p role="alert" className="text-[13px] text-destructive">{error}</p>}

      <SiteFacts app={app} />

      {app.can_set_may_call_claude && !app.revoked && (
        // Canopy superusers only: it spends the usage every agent runs on.
        <SettingRow
          label="Direct Claude calls"
          help={
            app.may_call_claude
              ? "On: this site may call Claude on canopy's subscriptions. canopy does not check what it sends, so its developers must keep personal data and real photos out."
              : 'Off: this site cannot call Claude through canopy.'
          }
          control={
            <Switch
              checked={app.may_call_claude}
              disabled={busy}
              label="Direct Claude calls"
              onCheckedChange={(on) => save({ may_call_claude: on })}
            />
          }
        />
      )}
      {!app.revoked && (
        <AgentPicker
          agents={isOwner ? agents : app.agents}
          selected={app.agents.map((a) => a.slug)}
          hint="Each change is saved at once."
          onChange={isOwner ? (slugs) => save({ agents: slugs }) : undefined}
        />
      )}
      {mayChange && app.agents.length > 1 && (
        <DefaultAgentPicker app={app} busy={busy} onChange={(agent) => save({ default_agent: agent })} />
      )}
      {mayChange && (
        <details className="border-t border-border pt-2" open={app.issues_host_grants || !!app.reply_webhook_url || undefined}>
          <summary className="min-h-6 w-fit cursor-pointer text-[13px] text-foreground">
            Using the site&apos;s tools as the visitor, and replies
          </summary>
          <div className="mt-2 space-y-3">
            <HostGrantEditor
              app={app}
              busy={busy}
              onSave={(issuer, resource) => save({ host_issuer: issuer, host_mcp_resource: resource })}
            />
            <ReplyPushEditor
              app={app}
              busy={busy}
              onSave={(url, mode) => save({ reply_webhook_url: url, reply_mode: mode })}
            />
          </div>
        </details>
      )}
      {canTest && !app.revoked && (
        <FillFromSite
          slug={slug}
          app={app}
          busy={busy}
          onSave={
            mayChange
              ? (facts) =>
                  save({
                    ...facts,
                    // Re-adds canopy's own origin, which the site does not list.
                    ...(app.shows_on_canopy_pages ? { show_on_canopy_pages: true } : {}),
                  })
              : undefined
          }
        />
      )}
      {canTest && !app.revoked && <SiteNeedsSection slug={slug} app={app} />}
      {canTest && !app.revoked && <ConnectionTester slug={slug} app={app} />}
    </section>
  )
}
