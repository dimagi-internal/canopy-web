import { createContext, useContext, useEffect, useState, type ReactNode } from 'react'
import { bootstrapCsrf } from '@/api/csrf'
import { isLoginBounceInFlight, noteAuthSucceeded } from '@/api/client.v2'
import { getMe, type MeOut as MeResponse } from '@/api/me'
import { currentNext, loginHref } from './loginHref'
import { setSessionPasskeys } from './passkeyHere'
import { configureUiAnalytics } from '@/lib/uiAnalytics'
import { CanopyWordmark } from '@/brand/CanopyWordmark'
import { isScopedViewerPath } from '@/lib/scopedLinks'
import { VaultSetupGate } from '@/vault/VaultSetupGate'

type AuthState =
  | { status: 'loading'; user: null }
  | { status: 'authenticated'; user: MeResponse }
  | { status: 'anonymous'; user: null }

/** Exported so components that render on PUBLIC routes — where the user may or
 *  may not be signed in — can be tested against either state without standing
 *  up the provider's /api/me/ fetch. */
export const AuthContext = createContext<AuthState>({ status: 'loading', user: null })

// Routes reachable without a Dimagi session: public (visibility=link) walkthroughs
// and reviews. These are tokenless — the UUID in the URL is the only secret, and
// the API self-enforces (private resources 404 to anonymous callers).
// The artifact viewers live ONLY under their workspace
// (/w/<ws>/walkthrough|review|share|storyboard|narrative|ddd-release/…,
// lib/scopedLinks.ts); every other /w/<workspace> tenant path stays behind the
// gate. A flat /walkthrough/, /review/, /share/, /storyboard/, /narrative/ or
// /ddd-release/ link is a server 404 now, so it is not
// listed here.
// /invite/<token> is the odd one out: the invitee has no Dimagi session (may
// not even be a Dimagi address), so the accept page must render for an
// anonymous visitor — it self-enforces via the token-gated preview/accept
// endpoints, same shape as the others.
function isPublicLinkRoute(): boolean {
  const base = import.meta.env.BASE_URL.replace(/\/$/, '')
  const path = window.location.pathname.slice(base.length)
  return (
    path.startsWith('/invite/') ||
    path === '/about' ||
    path === '/about/brain' ||
    path === '/get-started' ||
    // The browser extension's side panel (src/ext/): framed, so it shows its own sign-in.
    path === '/ext/panel' || path === '/ext/panel/' ||
    // A host site's frame (`/embed/…`): framed, it never leaves for canopy's sign-in.
    path.startsWith('/embed/') ||
    isScopedViewerPath(path)
  )
}

export function useAuth(): AuthState {
  return useContext(AuthContext)
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<AuthState>({ status: 'loading', user: null })

  useEffect(() => {
    let cancelled = false
    async function boot() {
      try {
        await bootstrapCsrf()
        const me = await getMe()
        if (cancelled) return
        if (me) {
          // Reset the login-loop guard: this session took, so a genuine later
          // expiry gets its own clean single bounce (see client.v2 redirectToLogin).
          noteAuthSucceeded()
          // A token-minted session (the Runner app's) can never use a passkey:
          // every passkey moment on it is handed to the browser (passkeyHere.ts).
          setSessionPasskeys(me.passkeys_here !== false)
          // UI analytics (lib/uiAnalytics.ts): on when the server names a website, keyed by user id.
          configureUiAnalytics(me.ui_analytics, me.user_id)
          setState({ status: 'authenticated', user: me })
        } else {
          configureUiAnalytics(null, null) // signed out: nothing is sent
          setState({ status: 'anonymous', user: null })
        }
      } catch {
        configureUiAnalytics(null, null)
        if (!cancelled) setState({ status: 'anonymous', user: null })
      }
    }
    void boot()
    return () => {
      cancelled = true
    }
  }, [])

  if (state.status === 'loading') {
    return (
      <div className="min-h-screen bg-background text-muted-foreground flex items-center justify-center text-sm">
        Loading…
      </div>
    )
  }

  if (state.status === 'anonymous' && !isPublicLinkRoute()) {
    // A 401 on /api/me has already committed us to a full-page bounce to Google
    // (the onResponse middleware runs before the fetch promise resolves, so this
    // is settled by the time we render). Painting the login card here would show
    // a Sign-in button for the few hundred ms before the browser leaves — the
    // flicker from our button to Google's. Show continuity instead; the card is
    // still what renders when the loop guard declines to bounce, which is the
    // case where the user genuinely does need to drive it by hand.
    if (isLoginBounceInFlight()) {
      return (
        <div className="min-h-screen bg-background text-muted-foreground flex items-center justify-center text-sm">
          Signing in…
        </div>
      )
    }
    return <LoginPrompt />
  }

  // Authenticated, OR anonymous on a public link route (e.g. /walkthrough/<id> or /review/<id>).
  // Public resources are tokenless; the API self-enforces (private → 404), so these
  // pages must render without a Dimagi session.
  // A signed-in person sets up their passkey and vault key once, first — except
  // on a public link route, where an invitee accepts before anything else.
  if (state.status === 'authenticated' && !isPublicLinkRoute()) {
    return (
      <AuthContext.Provider value={state}>
        <VaultSetupGate>{children}</VaultSetupGate>
      </AuthContext.Provider>
    )
  }
  return <AuthContext.Provider value={state}>{children}</AuthContext.Provider>
}

function LoginPrompt() {
  const href = loginHref(currentNext())
  return (
    <div className="min-h-screen bg-background text-foreground-secondary flex items-center justify-center px-6">
      <div className="max-w-md w-full bg-card border border-border rounded-xl p-8 text-center">
        <h1 className="text-2xl font-semibold text-foreground mb-2">
          <CanopyWordmark />
        </h1>
        <p className="text-sm text-foreground-secondary mb-6">
          Sign in to continue: with Google, or with your email and password.
        </p>
        <a
          href={href}
          className="inline-block w-full rounded-lg bg-primary text-primary-foreground font-medium py-2.5 hover:bg-primary/90 transition-colors"
        >
          Sign in
        </a>
      </div>
    </div>
  )
}
