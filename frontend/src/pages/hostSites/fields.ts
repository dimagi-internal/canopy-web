/**
 * What each field of a host site is called, in the order the page asks for them. The one list the form, its hints and
 * errors, the site card and the facts table read. The server's copy is `apps/embedding/site_fields.py` (refusals, the
 * connection test, the approval's preview, the API); `tests/test_host_site_labels.py` fails when the two, or the docs,
 * differ. Keys are the API's field names.
 */
export const SITE_FIELDS = {
  name: 'Name',
  jwks_url: 'Signing keys URL',
  public_keys: 'Public key',
  origins: 'Site URLs',
  agents: 'Agents it may offer',
  show_on_canopy_pages: "Show the agent panel on canopy's own pages",
  host_issuer: 'Sign-in issuer',
  host_mcp_resource: 'MCP server',
  default_agent: 'Default agent',
  reply_webhook_url: 'Reply webhook URL',
  reply_mode: 'Reply mode',
} as const

export type SiteField = keyof typeof SITE_FIELDS

/** The field a refusal is about, from the code canopy's answer starts with (`host_sites_api.py::_STATUS`). */
const FIELD_OF_CODE: Record<string, SiteField> = {
  bad_name: 'name',
  duplicate_name: 'name',
  bad_jwks_url: 'jwks_url',
  bad_key: 'public_keys',
  bad_origin: 'origins',
  unknown_agent: 'agents',
  already_shown: 'show_on_canopy_pages',
}

/** A refusal ("bad_origin: Site URLs: …") as the field it belongs beside, if any, and its words without the code. */
export function siteRefusal(message: string): { field: SiteField | null; text: string } {
  const [, code, words] = /^([a-z]+(?:_[a-z]+)+): ([\s\S]+)$/.exec(message) ?? []
  if (!code) return { field: null, text: message }
  const field = FIELD_OF_CODE[code] ?? null
  if (code === 'bad_host_url') {
    return { field: words.includes(SITE_FIELDS.host_mcp_resource) ? 'host_mcp_resource' : 'host_issuer', text: words }
  }
  return { field, text: words }
}
