// Words and addresses every connection screen shares: where to go afterwards, and which account this is.

const FALLBACK = '/settings'

/** Where to go afterwards: a path on this site, else Settings. The query string is
 *  attacker-controllable, so anything that is not a plain absolute path is dropped. */
export function safeReturnTo(given: string | null | undefined): string {
  if (!given || !given.startsWith('/') || given.startsWith('//') || given.includes('\\')) return FALLBACK
  try {
    return new URL(given, 'http://x.invalid').origin === 'http://x.invalid' ? given : FALLBACK
  } catch {
    return FALLBACK
  }
}

const PROVIDER_TITLES: Record<string, string> = { salesforce: 'Salesforce', google: 'Google', github: 'GitHub', descript: 'Descript' }

/** "your Salesforce account (jo@x.org)", "Eva's Google (AI) account (eva@x.org)": which
 *  connection this is, in words, naming whose it is. `title`: the app's own name when known. */
export function accountWords(provider: string, label?: string | null, opts: { title?: string; owner?: string } = {}): string {
  const title = opts.title || (PROVIDER_TITLES[provider] ?? provider)
  const whose = opts.owner ? `${opts.owner}'s` : 'your'
  return label ? `${whose} ${title} account (${label})` : `${whose} ${title} account`
}
