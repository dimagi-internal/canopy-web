/**
 * The token an app page framed on a host site (`/embed/app`) draws with.
 *
 * The host hands the frame its site's delegated token (the chat widget's). That token reaches the site's
 * chat only, so the frame exchanges it at `POST /api/embed/app-token` for one that reaches this one app's
 * own routes and nothing else (`apps/workspace_apps/api_embed.py`, `apps/embedding/delegation.py::
 * reaches_app`). The page's calls are canopy's ordinary app calls (`callApp`, through `apiV2` and raw
 * `fetch`), so the token rides on them by wrapping `fetch` for canopy's own `/api/` in this document:
 * never in a URL, never to another origin. A 401 (the token ran out) mints a fresh one through the host
 * and tries once more.
 */

/** Why the frame could not get a token for the page, said to the visitor. */
export class AppTokenRefused extends Error {
  status: number
  constructor(message: string, status: number) {
    super(message)
    this.status = status
  }
}

export interface AppToken {
  token: string
  expiresAt: string
  viewer: { email: string; name: string }
}

export const EXCHANGE_PATH = '/api/embed/app-token'

/** Exchange the site's token for this app's. A contact (a site's visitor with no canopy account) is
 *  anonymous to every user route, so canopy answers 401: say so plainly. */
export async function exchangeAppToken(
  base: string,
  siteToken: string,
  body: { workspace: string; key: string; page: string },
  fetchImpl: typeof fetch = fetch,
): Promise<AppToken> {
  const res = await fetchImpl(`${base}${EXCHANGE_PATH}`, {
    method: 'POST',
    credentials: 'omit',
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${siteToken}` },
    body: JSON.stringify(body),
  })
  const data = (await res.json().catch(() => null)) as Record<string, unknown> | null
  if (!res.ok) {
    if (res.status === 401) {
      throw new AppTokenRefused(
        `This page is for people in the ${body.workspace} workspace on canopy. This site let you in as a ` +
          'visitor without a canopy account, so canopy cannot show it to you.',
        401,
      )
    }
    const detail = data && (typeof data.detail === 'string' ? data.detail : typeof data.title === 'string' ? data.title : '')
    throw new AppTokenRefused(detail || `canopy refused the page (${res.status})`, res.status)
  }
  return {
    token: String(data?.token ?? ''),
    expiresAt: String(data?.expires_at ?? ''),
    viewer: { email: String(data?.viewer_email ?? ''), name: String(data?.viewer_name ?? '') },
  }
}

/** Whether `url` is one of canopy's own API calls from this document (the only ones that get the token). */
export function isCanopyApi(url: string, origin: string, base: string): boolean {
  let u: URL
  try {
    u = new URL(url, origin)
  } catch {
    return false
  }
  return u.origin === origin && u.pathname.startsWith(`${base}/api/`) && u.pathname !== `${base}${EXCHANGE_PATH}`
}

/**
 * Wrap `target.fetch` so canopy's own API calls carry `Authorization: Bearer <app token>`, and a 401 is
 * retried once with a fresh token. Returns the undo. A request that already names an Authorization
 * header is left alone. The body is read up front, so a retry can send it again.
 */
export function installAppTokenFetch(
  target: { fetch: typeof fetch },
  opts: { origin: string; base: string; current: () => Promise<string>; refresh: () => Promise<string> },
): () => void {
  const original = target.fetch.bind(target)
  target.fetch = async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = new Request(input, init)
    if (!isCanopyApi(request.url, opts.origin, opts.base) || request.headers.has('Authorization')) {
      return original(request)
    }
    const body = ['GET', 'HEAD'].includes(request.method) ? undefined : await request.arrayBuffer()
    const send = (token: string) => {
      const headers = new Headers(request.headers)
      headers.set('Authorization', `Bearer ${token}`)
      return original(new Request(request.url, {
        method: request.method, headers, body, credentials: 'omit', redirect: request.redirect,
        signal: request.signal,
      }))
    }
    const first = await send(await opts.current())
    if (first.status !== 401) return first
    return send(await opts.refresh())
  }
  return () => {
    target.fetch = original
  }
}
