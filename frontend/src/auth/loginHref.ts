/**
 * canopy's sign-in page (Google, or email + password), returning to `next`
 * once the session is established.
 *
 * Prefix-aware: `BASE_URL` is `/` at the root deployment and `/canopy/` as a
 * labs tenant, so the bounce stays under THIS deployment rather than landing on
 * a sibling tenant's login.
 *
 * It lives here because four call sites need this same string — the
 * API client's 401 bounce, the full-page login card, the invite accept page,
 * and the walkthrough viewer's anonymous branch. A prefix rule
 * copied five times is a prefix rule that drifts; copied once, it can't.
 */
export function loginHref(next: string): string {
  const base = (import.meta.env.BASE_URL || '/').replace(/\/$/, '')
  return `${base}/accounts/login/?next=${encodeURIComponent(next)}`
}

/**
 * Where an invitee without a Google account makes a password account to accept
 * invite `token` (apps/common/password_auth.py::invite_signup). Same prefix rule.
 */
export function inviteSignupHref(token: string): string {
  const base = (import.meta.env.BASE_URL || '/').replace(/\/$/, '')
  return `${base}/accounts/invite/${encodeURIComponent(token)}/`
}

/**
 * The current location as the `next` to come back to after signing in.
 *
 * Path + search deliberately, never the hash: the fragment never reaches the
 * server, so round-tripping it through `?next=` would be theatre. (A walkthrough
 * deep link like `#scene-3` is lost across the bounce either way — that is the
 * browser's contract, not ours.)
 */
export function currentNext(): string {
  return window.location.pathname + window.location.search
}
