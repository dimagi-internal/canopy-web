import { useId, useState, type JSX } from 'react'
import { Button, Chip, Field, Input } from 'canopy-ui/ui'
import { runnerFlagLabel } from '@/components/chat/runnerEligibility'
import { type HostSite } from '@/api/hostSites'
import { SITE_FIELDS } from '@/pages/hostSites/fields'

/** The agents a site's panel may offer. Without `onChange` it only says which. */
export function AgentPicker({
  agents,
  selected,
  hint,
  onChange,
}: {
  agents: readonly { slug: string; name: string }[]
  selected: string[]
  hint?: string
  onChange?: (slugs: string[]) => void
}): JSX.Element {
  const id = useId()
  // Two agents may share a name; their slug tells them apart.
  const label = (a: { slug: string; name: string }) =>
    agents.some((b) => b.name === a.name && b.slug !== a.slug) ? `${a.name} (${a.slug})` : a.name
  return (
    <div role="group" aria-labelledby={id} className="space-y-1.5">
      <p id={id} className="text-[13px] font-medium text-foreground">{SITE_FIELDS.agents}</p>
      {!onChange ? (
        <p className="text-[13px] text-muted-foreground">
          {agents.filter((a) => selected.includes(a.slug)).map(label).join(', ') || 'None'}
        </p>
      ) : agents.length === 0 ? (
        <p className="text-[12px] text-muted-foreground">
          This workspace has no agents yet. Connect the site now and choose its agents later, on its card.
        </p>
      ) : (
        <div className="flex flex-wrap gap-2">
          {agents.map((a) => (
            <Chip
              key={a.slug}
              pressed={selected.includes(a.slug)}
              onPressedChange={(on) => onChange(on ? [...selected, a.slug] : selected.filter((s) => s !== a.slug))}
            >
              {label(a)}
            </Chip>
          ))}
        </div>
      )}
      {onChange && hint && <p className="text-[12px] text-muted-foreground">{hint}</p>}
    </div>
  )
}

/**
 * The agent this site's panel opens on when neither the page nor the visitor
 * chose one. A visitor's own default (set from the panel) and a page that
 * chose its agent both win over it.
 */
export function DefaultAgentPicker({
  app,
  busy,
  onChange,
}: {
  app: HostSite
  busy: boolean
  onChange: (agent: string) => void
}): JSX.Element {
  return (
    <Field
      label={SITE_FIELDS.default_agent}
      hint="The panel opens on this one, unless the page or the visitor chose another."
      className="items-start"
    >
      <select value={app.default_agent ?? ''} disabled={busy} onChange={(e) => onChange(e.target.value)}>
        <option value="">None (the visitor picks)</option>
        {app.agents.map((a) => (
          <option key={a.slug} value={a.slug}>
            {a.name}
          </option>
        ))}
      </select>
    </Field>
  )
}

/**
 * Where the site's own OAuth server and MCP server are, so the agent can call
 * the site's tools AS the visitor (host grant contract v1). Both blank is an
 * ordinary state: the site grants nothing, and the agent cannot act for a
 * visitor there. canopy never falls back to the agent's own login.
 */
export function HostGrantFields({
  issuer,
  resource,
  onIssuer,
  onResource,
  errors = {},
}: {
  issuer: string
  resource: string
  onIssuer: (v: string) => void
  onResource: (v: string) => void
  errors?: { host_issuer?: string; host_mcp_resource?: string }
}): JSX.Element {
  return (
    <div className="grid gap-4 sm:grid-cols-2">
      <Field
        label={SITE_FIELDS.host_issuer}
        hint="The address of the site's sign-in server, such as https://www.example.org."
        error={errors.host_issuer}
      >
        <Input type="url" value={issuer} className="font-mono" onChange={(e) => onIssuer(e.target.value)} />
      </Field>
      <Field
        label={SITE_FIELDS.host_mcp_resource}
        hint="The address of the site's tools, such as https://www.example.org/mcp/."
        error={errors.host_mcp_resource}
      >
        <Input type="url" value={resource} className="font-mono" onChange={(e) => onResource(e.target.value)} />
      </Field>
    </div>
  )
}

/** What the host last said its visitors' runners must guarantee. Display only:
 *  the signed claim on each arrival is the authority. */
export function RunnerRequirements({ app }: { app: Pick<HostSite, 'runner_requirements'> }): JSX.Element | null {
  const reqs = app.runner_requirements ?? []
  if (reqs.length === 0) return null
  return (
    <p className="text-xs text-info" data-testid="runner-requirements">
      Requires {reqs.map(runnerFlagLabel).join(', ')} runners (declared by the host)
    </p>
  )
}

export function HostGrantEditor({
  app,
  busy,
  onSave,
}: {
  app: HostSite
  busy: boolean
  onSave: (issuer: string, resource: string) => void
}): JSX.Element {
  const [issuer, setIssuer] = useState(app.host_issuer)
  const [resource, setResource] = useState(app.host_mcp_resource)
  const dirty = issuer.trim() !== app.host_issuer || resource.trim() !== app.host_mcp_resource
  return (
    <div className="space-y-2">
      <p className="text-xs text-muted-foreground">
        {app.issues_host_grants
          ? 'The agent can use this site\'s tools as the visitor, when the site grants it.'
          : 'The agent cannot act as a visitor on this site.'}
      </p>
      <RunnerRequirements app={app} />
      <HostGrantFields issuer={issuer} resource={resource} onIssuer={setIssuer} onResource={setResource} />
      {dirty && (
        <Button size="sm" disabled={busy} onClick={() => onSave(issuer.trim(), resource.trim())}>
          Save
        </Button>
      )}
    </div>
  )
}

/**
 * Reply push: where canopy POSTs the agent's replies in the conversations this site relays over
 * its own channel (a relay never polls). One webhook per site, whatever its surfaces: only relay
 * conversations are pushed, and the site routes each reply by its conversation. It receives
 * those conversations' words, so changing the URL asks for the person's passkey. A site may
 * declare its own webhook in its signed `site.json` instead (shown under what the site asks); one
 * set here wins over it.
 */
export function ReplyPushEditor({
  app,
  busy,
  onSave,
}: {
  app: Pick<HostSite, 'reply_webhook_url' | 'reply_mode'> & Partial<Pick<HostSite, 'reply_webhook_set_by'>>
  busy: boolean
  onSave: (url: string, mode: 'final' | 'stream') => void
}): JSX.Element {
  const savedUrl = app.reply_webhook_url ?? ''
  const savedMode = app.reply_mode === 'stream' ? 'stream' : 'final'
  const [url, setUrl] = useState(savedUrl)
  const [mode, setMode] = useState<'final' | 'stream'>(savedMode)
  const dirty = url.trim() !== savedUrl || mode !== savedMode
  return (
    <div className="space-y-2 border-t border-border pt-2">
      <p className="text-xs text-muted-foreground">
        {savedUrl
          ? `Set by ${app.reply_webhook_set_by || 'a person'}: canopy pushes the agent's replies in this site's relayed conversations to it, over any webhook the site declares.`
          : 'For a site that carries messages between people and an agent. Leave it empty to use the address the site publishes itself.'}
      </p>
      <div className="grid gap-4 sm:grid-cols-[1fr_auto]">
        <Field
          label={SITE_FIELDS.reply_webhook_url}
          optional
          hint="A public https address on the site. Changing it asks for your passkey."
        >
          <Input type="url" value={url} className="font-mono" onChange={(e) => setUrl(e.target.value)} />
        </Field>
        <Field label={SITE_FIELDS.reply_mode} className="items-start">
          <select value={mode} onChange={(e) => setMode(e.target.value === 'stream' ? 'stream' : 'final')}>
            <option value="final">final: one post when a run ends</option>
            <option value="stream">stream: each reply as it lands</option>
          </select>
        </Field>
      </div>
      {dirty && (
        <Button size="sm" disabled={busy} onClick={() => onSave(url.trim(), mode)}>
          Save
        </Button>
      )}
    </div>
  )
}
