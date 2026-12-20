import { useContext, type ReactNode } from 'react'
import { AuthContext } from '@/auth/AuthProvider'
import { PasskeysPanel } from './PasskeysPanel'
import { RecoveryRow } from './RecoveryRow'
import { ZkAgentsPanel } from './ZkAgentsPanel'
import { VaultGrantsNotice } from './VaultGrantsPanel'

/**
 * Security — one card for everything that keeps agents' secrets safe:
 * You (how you confirm it's you, your recovery code),
 * Your runners (approve or revoke), Your agents (where each stands).
 * Signing in (password and second factor, on allauth's own pages under /accounts/). An
 * address at an allowlisted domain signs in with Google only (`/api/me/` `google_only`):
 * its password is shown as not used, with no link to set one.
 * Deep links land: #passkeys, #vault-key, #sign-in,
 * #device-keys, #your-agents, and #your-machines (this row's alternate name,
 * kept for links already sent).
 */
export function SecurityCard({ machines, runnersWaiting = 0 }: {
  machines: ReactNode
  /** Runners waiting on you (an approval, or access to give): named at the top of the card. */
  runnersWaiting?: number
}) {
  const me = useContext(AuthContext).user
  const googleOnly = me?.google_only === true
  const domain = (me?.email ?? '').split('@').pop() ?? ''
  return (
    <div id="security" className="rounded-xl border border-border bg-card p-5 space-y-5" data-testid="settings-security">
      <div>
        <h2 className="text-sm font-semibold text-foreground">Security</h2>
        <p className="mt-1 text-sm text-foreground-secondary" data-testid="security-summary">
          Your agents&rsquo; secrets can be opened by: <strong className="font-medium text-foreground">you</strong> (your
          passkey) · <strong className="font-medium text-foreground">runners you approve</strong> · not canopy-web.
        </p>
        <p className="mt-1 text-xs text-muted-foreground">
          canopy-web stores each agent&rsquo;s secrets locked. A copy of the key goes to you and to each runner you
          approve; a runner&rsquo;s copy is kept inside its own hardware and can&rsquo;t be copied off it.
        </p>
        {runnersWaiting > 0 && (
          <button type="button" data-testid="security-runners-waiting"
                  onClick={() => document.getElementById('your-runners')?.scrollIntoView?.({ behavior: 'smooth', block: 'start' })}
                  className="mt-2 min-h-11 rounded-md border border-warning/30 bg-warning/10 px-3 py-1 text-left text-[13px] font-medium text-warning hover:underline sm:min-h-0">
            {runnersWaiting === 1 ? '1 runner waits' : `${runnersWaiting} runners wait`} on you — see Your runners
          </button>
        )}
        <div className="mt-2 empty:hidden"><VaultGrantsNotice /></div>
      </div>

      <Row id="you" title="You">
        <PasskeysPanel />
        <RecoveryRow />
      </Row>

      {googleOnly ? (
        <Row id="sign-in" title="Signing in">
          <p className="text-sm" data-testid="security-password-not-used">
            <span className="font-medium text-foreground">Password:</span> not used
          </p>
          <p className="text-xs text-muted-foreground">
            @{domain} accounts sign in with their organisation&rsquo;s Google account, not a password. When
            someone leaves, turning off their Google account closes Canopy too; a password would stay open.
          </p>
        </Row>
      ) : (
        <Row id="sign-in" title="Signing in"
             hint="Google, or an email and password. A password always needs a second factor: one of your passkeys (above) or an authenticator app, with sign-in recovery codes as a backup for either.">
          <p className="text-sm">
            <a href="/accounts/2fa/" className="font-medium text-primary hover:underline">Two-factor authentication</a>
            {' · '}
            <a href="/accounts/password/set/" className="font-medium text-primary hover:underline">Password</a>
          </p>
        </Row>
      )}

      <Row id="your-runners" title="Your runners"
           hint="Each can open the agents it runs. Approving a runner — one passkey tap — hands it its copy of the key.">
        <span id="your-machines" aria-hidden="true" />
        {machines}
      </Row>

      <Row id="your-agents" title="Your agents">
        <ZkAgentsPanel />
      </Row>
    </div>
  )
}

function Row({ id, title, hint, children }: { id: string; title: string; hint?: string; children: ReactNode }) {
  return (
    <section id={id} className="space-y-2 border-t border-border pt-4 first-of-type:border-t-0 first-of-type:pt-0"
             data-testid={`security-${id}`}>
      <h3 className="text-[11px] font-medium uppercase tracking-wide text-muted-foreground">{title}</h3>
      {hint && <p className="text-xs text-muted-foreground">{hint}</p>}
      {children}
    </section>
  )
}
