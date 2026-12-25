import { useState, type JSX } from 'react'
import { Button, Field, Input } from 'canopy-ui/ui'
import { discoverSite, type HostSite, type SiteDiscovery, type SiteFacts } from '@/api/hostSites'
import { Td, Th, Tr } from '@/components/DataTable'
import { SITE_FIELDS, siteRefusal } from '@/pages/hostSites/fields'

const FACT_ROWS: { key: keyof SiteFacts; label: string }[] = [
  { key: 'jwks_url', label: SITE_FIELDS.jwks_url },
  { key: 'origins', label: SITE_FIELDS.origins },
  { key: 'issuer', label: SITE_FIELDS.host_issuer },
  { key: 'mcp_resource', label: SITE_FIELDS.host_mcp_resource },
]

function factText(facts: SiteFacts, key: keyof SiteFacts): string {
  const v = facts[key]
  return (typeof v === 'string' ? v : v.join(', ')) || '—'
}

/** How canopy believed the document, in words: an owner adopting keys should
 *  know when the keys come from the document itself. */
export function discoverySource(d: Pick<SiteDiscovery, 'url' | 'signed_by' | 'registered_keys_verify'>): string {
  const how =
    d.signed_by === 'registered_keys'
      ? 'signed with the keys canopy already has for this site'
      : d.registered_keys_verify === false
        ? 'NOT signed with the keys canopy has for this site — only with the keys it names; saving adopts those keys'
        : 'signed with the keys it names'
  return `Read from ${d.url}, ${how}.`
}

/** What the site says about itself, beside what canopy holds now (for a
 *  registered site). One row per fact; a changed row is marked. */
export function SiteFactsTable({ discovery }: { discovery: SiteDiscovery }): JSX.Element {
  const changed = new Set(discovery.changes ?? [])
  const current = discovery.current
  return (
    <div className="overflow-x-auto">
      <table className="w-full border-collapse text-xs">
        <thead>
          <Tr rule="bottom" head="plain">
            <Th density="compact-gutter" weight="normal">Setting</Th>
            {current && <Th density="compact-gutter" weight="normal">In canopy now</Th>}
            <Th density="compact-gutter" weight="normal">The site says</Th>
          </Tr>
        </thead>
        <tbody>
          {FACT_ROWS.map(({ key, label }) => (
            <Tr rule="bottom-last" top key={key}>
              <Td density="compact-gutter" tone="foreground">
                {label}
                {changed.has(key) && <span className="ml-1 text-warning">changes</span>}
              </Td>
              {current && (
                <Td density="compact-gutter" tone="muted" mono className="text-[11px] [overflow-wrap:anywhere]">
                  {factText(current, key)}
                </Td>
              )}
              <Td density="compact-gutter" tone="foreground" mono className="text-[11px] [overflow-wrap:anywhere]">
                {factText(discovery.site, key)}
              </Td>
            </Tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

/** The values to save when an owner adopts what a site declares. */
export type AdoptedFacts = {
  origins: string[]
  jwks_url: string
  host_issuer: string
  host_mcp_resource: string
}

export function adoptedFacts(site: SiteFacts): AdoptedFacts {
  return {
    origins: [...site.origins],
    jwks_url: site.jwks_url,
    host_issuer: site.issuer,
    host_mcp_resource: site.mcp_resource,
  }
}

/**
 * "Fill from the site's own documents" on a registered site: read its signed
 * `site.json`, show what it declares beside what canopy holds, and save only
 * when the owner says so — through the ordinary, audited update. A site never
 * changes its own trusted origins by publishing a document. An admin, who may
 * read but not save (no `onSave`), sees the same comparison to tell an owner.
 */
export function FillFromSite({
  slug,
  app,
  busy,
  onSave,
}: {
  slug: string
  app: Pick<HostSite, 'id'>
  busy: boolean
  onSave?: (facts: AdoptedFacts) => void
}): JSX.Element {
  const [found, setFound] = useState<SiteDiscovery | null>(null)
  const [reading, setReading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function onRead() {
    setReading(true)
    setError(null)
    try {
      setFound(await discoverSite(slug, { appId: app.id }))
    } catch (e) {
      setFound(null)
      setError(siteRefusal(e instanceof Error ? e.message : "Could not read the site's own documents.").text)
    } finally {
      setReading(false)
    }
  }

  const changes = found?.changes ?? []
  return (
    <div className="space-y-2 border-t border-border pt-2">
      <div className="flex flex-col items-start gap-x-3 gap-y-1.5 sm:flex-row sm:items-center">
        <Button size="sm" variant="outline" className="shrink-0" disabled={reading || busy} onClick={() => void onRead()}>
          {reading ? 'Reading…' : onSave ? "Fill from the site's own documents" : "Read the site's own documents"}
        </Button>
        <span className="text-xs text-muted-foreground">
          Reads the {FACT_ROWS.slice(0, -1).map((f) => f.label).join(', ')} and {FACT_ROWS[FACT_ROWS.length - 1].label} the
          site publishes about itself.{' '}
          {onSave ? 'You see what would change before you save it.' : 'You see what differs. Only an owner can change it.'}
        </span>
      </div>
      {error && <p className="text-xs text-destructive">{error}</p>}
      {found && (
        <div className="space-y-2">
          <p className={`text-xs ${found.signed_by === 'registered_keys' ? 'text-muted-foreground' : 'text-warning'}`}>
            {discoverySource(found)}
          </p>
          <SiteFactsTable discovery={found} />
          {changes.length === 0 ? (
            <p className="text-xs text-success">canopy already has what the site says.</p>
          ) : !onSave ? (
            <p className="text-xs text-muted-foreground">
              canopy does not have what the site says. Ask a workspace owner to open this page, read it again and save.
            </p>
          ) : (
            <div className="flex items-center gap-2">
              <Button
                size="sm"
                disabled={busy}
                onClick={() => {
                  onSave(adoptedFacts(found.site))
                  setFound(null)
                }}
              >
                Save these values
              </Button>
              <Button size="sm" variant="ghost" onClick={() => setFound(null)}>
                Cancel
              </Button>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

/**
 * The first step of connecting a site: type its address, and canopy reads the
 * rest from the site's signed site.json, into the form below for the owner to
 * check before connecting, or for an admin to see (`PrepareSite`, which gives
 * its own words).
 */
export function SiteAddressFill({
  slug,
  onFill,
  hint = 'The quick way: canopy reads the values below from the site, if the site publishes them. Or type them in.',
  action = 'Fill from the site',
  next = 'Check the values below, then Connect.',
}: {
  slug: string
  /** What the site publishes, and the address it was read from. */
  onFill: (found: SiteDiscovery, address: string) => void
  hint?: string
  action?: string
  next?: string
}): JSX.Element {
  const [address, setAddress] = useState('')
  const [reading, setReading] = useState(false)
  const [note, setNote] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  async function onRead() {
    if (!address.trim()) return setError("Type the site's address first.")
    setReading(true)
    setError(null)
    setNote(null)
    try {
      const found = await discoverSite(slug, { address: address.trim() })
      onFill(found, address.trim())
      setNote(`${discoverySource(found)} ${next}`)
    } catch (e) {
      setError(siteRefusal(e instanceof Error ? e.message : "Could not read the site's own documents.").text)
    } finally {
      setReading(false)
    }
  }

  return (
    <div className="space-y-1.5">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-start">
        <Field
          label="Site address"
          className="flex-1"
          hint={hint}
          error={error}
        >
          <Input
            type="url"
            value={address}
            onChange={(e) => setAddress(e.target.value)}
            // Enter here reads the site; it must not press the form's Connect.
            onKeyDown={(e) => {
              if (e.key !== 'Enter') return
              e.preventDefault()
              if (!reading) void onRead()
            }}
          />
        </Field>
        <Button
          type="button"
          variant="outline"
          className="shrink-0 self-start sm:mt-[1.625rem]"
          disabled={reading}
          onClick={() => void onRead()}
        >
          {reading ? 'Reading…' : action}
        </Button>
      </div>
      <p role="status" className="text-xs text-muted-foreground empty:hidden">{note}</p>
    </div>
  )
}
