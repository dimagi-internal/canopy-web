import { useRef, useState, type FormEvent, type JSX, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { Button, CopyButton, Field, Input, Textarea } from 'canopy-ui/ui'
import { type AgentOut } from '@/api/agents'
import { registerHostSite, type HostSite } from '@/api/hostSites'
import { scopedPath } from '@/lib/scopedLinks'
import { SITE_FIELDS, siteRefusal, type SiteField } from '@/pages/hostSites/fields'
import { AgentPicker, HostGrantFields } from '@/pages/hostSites/HostGrantEditor'
import { currentOrigin, parseKeys, parseOrigins } from '@/pages/hostSites/parse'
import { SiteAddressFill } from '@/pages/hostSites/SiteFactsTable'

const EMPTY = {
  name: '',
  jwksUrl: '',
  publicKey: '',
  showsAgents: false,
  origins: '',
  agents: [] as string[],
  showHere: false,
  actsAsVisitor: false,
  issuer: '',
  resource: '',
}
type Draft = typeof EMPTY
type Errors = Partial<Record<SiteField, string>>

/** What the form can say is missing before it asks canopy, which checks the rest. */
function missing(d: Draft): Errors {
  const errors: Errors = {}
  if (!d.name.trim()) errors.name = 'Give the site a name.'
  if (!d.jwksUrl.trim() && !d.publicKey.trim()) {
    errors.jwks_url = `Give this, or paste a ${SITE_FIELDS.public_keys} below. canopy checks everything the site sends with it.`
  }
  if (d.showsAgents && !d.showHere && parseOrigins(d.origins).length === 0) {
    errors.origins = 'Add at least one address. The agent panel shows only on addresses listed here.'
  }
  if (d.actsAsVisitor && !d.issuer.trim()) errors.host_issuer = `Needed together with the ${SITE_FIELDS.host_mcp_resource}.`
  if (d.actsAsVisitor && !d.resource.trim()) errors.host_mcp_resource = `Needed together with the ${SITE_FIELDS.host_issuer}.`
  return errors
}

/** A purpose the site may have: ticking it asks for the fields it needs, and only then are they sent. */
function Purpose({ label, help, checked, onChange, children }: {
  label: string
  help: ReactNode
  checked: boolean
  onChange: (on: boolean) => void
  children: ReactNode
}): JSX.Element {
  return (
    <div className="border-t border-border pt-4">
      <label className="flex min-h-6 items-start gap-2.5">
        <input type="checkbox" checked={checked} onChange={(e) => onChange(e.target.checked)} className="mt-0.5 size-4 shrink-0" />
        <span className="text-[13px] font-medium text-foreground">
          {label}
          <span className="block text-[12px] font-normal text-muted-foreground">{help}</span>
        </span>
      </label>
      {checked && <div className="mt-4 space-y-4 sm:pl-6.5">{children}</div>}
    </div>
  )
}

/**
 * What to send an agent so it fills this in: it reads the site's own values, files the approval, and an owner signs it.
 * It carries the address, never the values read from it: those are the site's words, and the agent reads them itself.
 */
export function askAgentMessage(workspace: string, address = ''): string {
  return (
    `Prepare a host site connection for an owner to sign in the canopy workspace "${workspace}". First read what the ` +
    `site publishes about itself: discover_site with ${address ? `the address ${address}` : "the site's address"}. ` +
    `Then file the approval workspace.host_site.connect with those values: the site's ${SITE_FIELDS.name} and ` +
    `${SITE_FIELDS.jwks_url}. Ask me for anything the site does not publish. If it will show ` +
    `agents, add its ${SITE_FIELDS.origins} and the ${SITE_FIELDS.agents}. If it reports for a product, name the product.`
  )
}

/** The question for whoever builds the site: an owner is rarely the person who knows these. */
export const ASK_DEVELOPERS =
  `To connect our site to canopy I need two things: the ${SITE_FIELDS.name} the site's code uses for itself (letters, ` +
  `digits, hyphens and underscores), and its ${SITE_FIELDS.jwks_url}, the public https address of its JWKS. If agents ` +
  `will appear on it, also its ${SITE_FIELDS.origins}: every address it runs on. How to set the site up: `

export const SITE_GUIDE = 'https://github.com/dimagi-internal/canopy-web/blob/main/docs/architecture/embedding-a-canopy-agent.md'
const PRODUCT_GUIDE = 'https://github.com/dimagi-internal/canopy-web/blob/main/docs/architecture/connecting-a-product.md'

/**
 * Connect a site. A name and its signing keys are enough for a site that only reports for a product; each other thing a
 * site can do is a tick that asks for what it needs. Nothing is saved until Connect, which asks for a passkey.
 */
export function ConnectSiteForm({ slug, agents, onConnected }: {
  slug: string
  agents: AgentOut[]
  onConnected: (site: HostSite) => Promise<void>
}): JSX.Element {
  const form = useRef<HTMLFormElement>(null)
  const [draft, setDraft] = useState<Draft>(EMPTY)
  const [errors, setErrors] = useState<Errors>({})
  const [refusal, setRefusal] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  // The site just connected. Its card is in the list above, out of sight of the button, so the form links to it.
  const [connected, setConnected] = useState<HostSite | null>(null)

  const set = (change: Partial<Draft>, ...fixed: SiteField[]) => {
    setDraft((d) => ({ ...d, ...change }))
    if (fixed.length) setErrors((e) => ({ ...e, ...Object.fromEntries(fixed.map((f) => [f, undefined])) }))
  }

  function show(found: Errors) {
    setErrors(found)
    // Once the messages are drawn, go to the first field that has one.
    requestAnimationFrame(() => form.current?.querySelector<HTMLElement>('[aria-invalid="true"]')?.focus())
  }

  async function onSubmit(e: FormEvent) {
    e.preventDefault()
    setConnected(null)
    setRefusal(null)
    const found = missing(draft)
    if (Object.keys(found).length > 0) return show(found)
    setErrors({})
    setBusy(true)
    try {
      const site = await registerHostSite(slug, {
        name: draft.name.trim(),
        jwks_url: draft.jwksUrl.trim(),
        public_keys: parseKeys(draft.publicKey),
        origins: draft.showsAgents ? parseOrigins(draft.origins) : [],
        agents: draft.showsAgents ? draft.agents : [],
        show_on_canopy_pages: draft.showsAgents && draft.showHere,
        host_issuer: draft.actsAsVisitor ? draft.issuer.trim() : '',
        host_mcp_resource: draft.actsAsVisitor ? draft.resource.trim() : '',
      })
      // Every field: a key left behind would be registered as the next site's.
      setDraft(EMPTY)
      setConnected(site)
      await onConnected(site)
    } catch (err) {
      const said = siteRefusal(err instanceof Error ? err.message : 'Could not connect the site.')
      // These have no box of their own to mark, so they are said beside the button.
      const beside = said.field && said.field !== 'agents' && said.field !== 'show_on_canopy_pages'
      if (beside && said.field) show({ [said.field]: said.text })
      else setRefusal(said.text)
    } finally {
      setBusy(false)
    }
  }

  return (
    <form
      id="connect-site"
      ref={form}
      noValidate
      onSubmit={(e) => void onSubmit(e)}
      aria-labelledby="connect-site-title"
      className="scroll-mt-20 space-y-4 rounded-lg border border-border bg-card p-4"
    >
      <div className="space-y-1">
        <h3 id="connect-site-title" className="text-sm font-semibold text-foreground">Connect a site</h3>
        <p className="text-[13px] text-muted-foreground">
          An agent can fill this in for you. It sends you an approval to check and sign with your passkey.{' '}
          <CopyButton text={askAgentMessage(slug)} className="min-h-6">Copy a message to send your agent</CopyButton>
        </p>
      </div>

      <SiteAddressFill
        key={connected?.id ?? 'new'}
        slug={slug}
        onFill={({ name, site }) => {
          setErrors({})
          setDraft((d) => ({
            ...d,
            name: d.name.trim() ? d.name : name,
            jwksUrl: site.jwks_url,
            showsAgents: d.showsAgents || site.origins.length > 0,
            origins: site.origins.join('\n'),
            actsAsVisitor: !!(site.issuer || site.mcp_resource),
            issuer: site.issuer,
            resource: site.mcp_resource,
          }))
        }}
      />

      <div className="space-y-4 border-t border-border pt-4">
        <div>
          <h4 className="text-[13px] font-medium text-foreground">Every site needs these</h4>
          <p className="text-[12px] text-muted-foreground">
            They are enough for a site that only reports for a product. Link it to the product afterwards, in{' '}
            <Link to={scopedPath(slug, '/pulse?view=products')} className="text-primary hover:underline">Pulse › Products</Link>.{' '}
            <CopyButton text={`${ASK_DEVELOPERS}${SITE_GUIDE} (to show agents) or ${PRODUCT_GUIDE} (to report for a product).`} className="min-h-6">
              Copy a question for the site&apos;s developers
            </CopyButton>
          </p>
        </div>
        <Field
          label={SITE_FIELDS.name}
          hint="Letters, digits, hyphens and underscores. Use the name the site's own code uses for itself."
          error={errors.name}
        >
          <Input value={draft.name} required autoComplete="off" onChange={(e) => set({ name: e.target.value }, 'name')} />
        </Field>
        <Field
          label={SITE_FIELDS.jwks_url}
          hint="Where the site publishes its public keys (its JWKS). Starts with https and often ends in jwks.json."
          error={errors.jwks_url}
        >
          <Input
            type="url"
            value={draft.jwksUrl}
            className="font-mono"
            onChange={(e) => set({ jwksUrl: e.target.value }, 'jwks_url')}
          />
        </Field>
        <details open={errors.public_keys ? true : undefined}>
          <summary className="min-h-6 w-fit cursor-pointer text-[13px] text-primary">
            No {SITE_FIELDS.jwks_url}? Paste a public key
          </summary>
          <Field
            className="mt-3"
            label={SITE_FIELDS.public_keys}
            hint="Starts with -----BEGIN PUBLIC KEY-----. Never paste the private key. You will need to come back when the key changes."
            error={errors.public_keys}
          >
            <Textarea
              rows={4}
              value={draft.publicKey}
              className="font-mono"
              onChange={(e) => set({ publicKey: e.target.value }, 'public_keys', 'jwks_url')}
            />
          </Field>
        </details>
      </div>

      <Purpose
        label="Show agents on the site"
        help="Its pages get a panel where visitors can ask an agent, once its developers have added it."
        checked={draft.showsAgents}
        onChange={(on) => set({ showsAgents: on }, 'origins')}
      >
        <p className="text-[12px]">
          <a href={SITE_GUIDE} target="_blank" rel="noreferrer" className="text-primary hover:underline">
            What the site&apos;s developers do
          </a>
        </p>
        <Field
          label={SITE_FIELDS.origins}
          hint="One per line, such as https://www.example.org. Include staging and local addresses. No paths."
          error={errors.origins}
        >
          <Textarea
            rows={3}
            value={draft.origins}
            className="font-mono"
            onChange={(e) => set({ origins: e.target.value }, 'origins')}
          />
        </Field>
        <AgentPicker agents={agents} selected={draft.agents} onChange={(picked) => set({ agents: picked })} />
        <label className="flex min-h-6 items-start gap-2.5">
          <input
            type="checkbox"
            checked={draft.showHere}
            onChange={(e) => set({ showHere: e.target.checked }, 'origins')}
            className="mt-0.5 size-4 shrink-0"
          />
          <span className="text-[13px] text-foreground">
            {SITE_FIELDS.show_on_canopy_pages}
            <span className="block text-[12px] text-muted-foreground">
              Adds {currentOrigin()} to the {SITE_FIELDS.origins}. Only one site can do this.
            </span>
          </span>
        </label>
      </Purpose>

      <Purpose
        label="Let agents use the site's tools as the visitor"
        help="Only for a site with its own sign-in server and MCP server. Its developers will know."
        checked={draft.actsAsVisitor}
        onChange={(on) => set({ actsAsVisitor: on }, 'host_issuer')}
      >
        <HostGrantFields
          issuer={draft.issuer}
          resource={draft.resource}
          onIssuer={(v) => set({ issuer: v }, 'host_issuer')}
          onResource={(v) => set({ resource: v }, 'host_mcp_resource')}
          errors={errors}
        />
      </Purpose>

      <div className="space-y-2 border-t border-border pt-4">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
          <Button type="submit" disabled={busy}>{busy ? 'Connecting…' : 'Connect'}</Button>
          <span className="text-[12px] text-muted-foreground">Asks for your passkey. Nothing is saved until you connect.</span>
        </div>
        {refusal && <p role="alert" className="text-[13px] text-destructive">{refusal}</p>}
        <p role="status" className="text-[13px] text-success empty:hidden">
          {connected && !busy && (
            <>
              Connected {connected.name}.{' '}
              <a href={`#site-${connected.id}`} className="underline">Go to its card</a> to test the connection.
            </>
          )}
        </p>
      </div>
    </form>
  )
}
