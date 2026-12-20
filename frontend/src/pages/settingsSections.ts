// The sections of Settings (`/settings/<section>`, down its left rail), and which
// section each old `/settings#anchor` or `/settings?…` address belongs to.
//
// Settings was one long page, so every link into it — a setup step, a step-up
// prompt, an alert, a runner's approve link, the GitHub sign-in's return — is
// `/settings#<anchor>` or `/settings?<param>`. Those addresses are held in mail,
// in runner output and in bookmarks; they keep working by forwarding to the
// section that now holds the anchor, and the page scrolls to it there.

export type SettingsSection = 'profile' | 'account' | 'menu' | 'security' | 'vault-grants' | 'agents' | 'runners' | 'connections' | 'learning'

export const SETTINGS_SECTIONS: { section: SettingsSection; label: string }[] = [
  { section: 'profile', label: 'Profile' },
  { section: 'account', label: 'Account' },
  { section: 'menu', label: 'Personal menu' },
  { section: 'security', label: 'Security' },
  { section: 'vault-grants', label: 'Vault access waiting' },
  { section: 'agents', label: 'Agents acting for you' },
  { section: 'runners', label: 'Runners' },
  { section: 'connections', label: 'Connectors' },
  { section: 'learning', label: 'Learning' },
]

const ANCHORS: Record<string, SettingsSection> = {
  'contact-details': 'account',
  'menu-apps': 'menu',
  security: 'security',
  you: 'security',
  passkeys: 'security',
  'sign-in': 'security',
  'vault-key': 'security',
  'device-keys': 'security',
  'your-runners': 'security',
  'your-machines': 'security',
  'your-agents': 'security',
  'canopy-projects': 'runners',
  'vault-grants': 'vault-grants',
}

// A query parameter a link carries to the panel that reads it.
const PARAMS: [string, SettingsSection][] = [
  ['device_key', 'security'],
  ['github', 'connections'],
  // A connect flow's outcome (`?connection=<provider>&status=…`, the Allow page's return): Connections says it.
  ['connection', 'connections'],
]

export function isSettingsSection(s: string | undefined): s is SettingsSection {
  return SETTINGS_SECTIONS.some((t) => t.section === s)
}

/** The section an old address means, or null for one that names none. The anchor
 *  decides first; a query parameter only when there is no known anchor. */
export function sectionForAddress(hash: string, search = ''): SettingsSection | null {
  const id = decodeURIComponent(hash.replace(/^#/, ''))
  if (ANCHORS[id]) return ANCHORS[id]
  const params = new URLSearchParams(search)
  return PARAMS.find(([p]) => params.has(p))?.[1] ?? null
}
