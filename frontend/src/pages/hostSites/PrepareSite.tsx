import { useState, type JSX } from 'react'
import { CopyButton } from 'canopy-ui/ui'
import { type SiteDiscovery } from '@/api/hostSites'
import { askAgentMessage } from '@/pages/hostSites/ConnectSiteForm'
import { SITE_FIELDS } from '@/pages/hostSites/fields'
import { SiteAddressFill, SiteFactsTable } from '@/pages/hostSites/SiteFactsTable'

/**
 * For an admin, who may read what a site publishes but not connect it: check a site is ready, then have an agent prepare
 * the connection for an owner to sign. Nothing here saves anything.
 */
export function PrepareSite({ slug }: { slug: string }): JSX.Element {
  const [read, setRead] = useState<{ found: SiteDiscovery; address: string } | null>(null)
  return (
    <section aria-labelledby="prepare-site-title" className="space-y-4 rounded-lg border border-border bg-card p-4">
      <div className="space-y-1">
        <h3 id="prepare-site-title" className="text-sm font-semibold text-foreground">Prepare a connection</h3>
        <p className="text-[13px] text-muted-foreground">
          An agent can prepare a connection for an owner to check and sign with their passkey.{' '}
          <CopyButton text={askAgentMessage(slug, read?.address)} className="min-h-6">Copy a message to send your agent</CopyButton>
        </p>
      </div>
      <SiteAddressFill
        slug={slug}
        hint="See what the site publishes about itself, which is what the connection would use. Nothing is saved."
        action="Read the site"
        next="The message above now names this address."
        onFill={(found, address) => setRead({ found, address })}
      />
      {read && (
        <div className="space-y-2">
          <p className="text-[13px] break-words text-foreground">
            <span className="text-muted-foreground">{SITE_FIELDS.name}:</span> {read.found.name}
          </p>
          <SiteFactsTable discovery={read.found} />
        </div>
      )}
    </section>
  )
}
