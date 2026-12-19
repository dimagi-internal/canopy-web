// What only a connection has, around who it is shared with (`ConnectionShares`): above it, the ACCOUNT it signs in
// as and the limits it was made with (`ConnectionAccount`); below it, where ELSE it can be used (the owner's own
// computers, canopy-web's project screens and apps), then MANAGE: security notices, how the share is encrypted,
// and Reconnect / Disconnect. A change to the computers or project screens is part of the signed statement, so
// it asks for the passkey and shares at once.
import { useMemo, useState, type JSX } from 'react'
import { useNavigate } from 'react-router-dom'
import { Button, buttonVariants } from 'canopy-ui/ui'
import { connectionStartPath, disconnectAgentConnection, disconnectMine, type ShareStateOut } from '@/api/connections'
import { Section } from '@/components/objectPage/settingsLayout'
import { leftOut as leftOutOf, shareFormat, signedComputers, vouchersToDecide, changedEndorser } from '@/vault/connectionShare'
import { canopyWebKeyChanged, nextShare, unvouchedMachines, wasReconnected } from '@/vault/ownerShare'
import { fingerprint } from '@/vault/zk'
import { changedWords, type ConnectionShare } from './useConnectionShare'

const CANOPY_WEB_WHY = 'canopy-web can use this account for you, with nobody present. '
  + 'If canopy-web were ever hacked, this account could be taken until you disconnect it.'
const CANOPY_WEB_TURNS_OFF = 'Sharing with agents or your computers turns off project screens and apps for now.'
const CANOPY_WEB_NOT_YET = "This isn't available yet."
const CANOPY_WEB_CHANGED = "canopy-web's lock has changed. Turn this off, or check with your administrator before keeping it on."
const CANOPY_WEB_UNREACHABLE = "Sharing now turns off project screens and apps, because canopy-web can't be reached right now."
const RECONNECTED = 'This connection was reconnected. If you did not just do that, stop and tell an admin.'
const RSA_SHARE = 'This share is sealed with RSA-4096 keys (connections v3).'
const CLASSICAL_SHARE = 'This share is sealed with classical P-256 keys'
export const TURN_ON_STEPS = 'To turn on Used by canopy-web, tick Project screens and apps below and confirm with your passkey.'

/** Connect this account again, keeping the limits it was made with: reconnecting must not quietly lift them. */
export function reconnectHref(state: ShareStateOut, workspace: string, returnTo: string): string {
  const expires = state.expires_at ? new Date(state.expires_at) : null
  return connectionStartPath(state.provider, workspace, returnTo) + (
    (expires ? `&lend_minutes=${Math.min(10080, Math.max(5, Math.ceil((expires.getTime() - Date.now()) / 60000)))}` : '')
    + (state.owner_turns_only ? '&owner_turns_only=1' : ''))
}

/** Which account this is, first on the page: whoever has it acts as this account. Then the limits it was made
 *  with, since they say how long and for whom anyone can use it. */
export function ConnectionAccount({ share }: { share: ConnectionShare }): JSX.Element | null {
  const { state, opened } = share
  if (!state) return null
  const expires = state.expires_at ? new Date(state.expires_at) : null
  return (
    <Section id="connection-account-section" title="Account" description="Whoever this is shared with acts as this account when they use it.">
      <div className="space-y-3">
        <div data-testid="connection-account">
          <p className="text-sm font-medium text-foreground">Connected as {state.account_label || opened?.account.account_id || state.account_id}</p>
          {state.account_label && opened && (
            <p className="text-[12px] text-muted-foreground">Account ID: {opened.account.account_id}</p>
          )}
          {opened?.account.instance_url && <p className="text-[12px] text-muted-foreground">{opened.account.instance_url}</p>}
        </div>
        {(expires || state.owner_turns_only) && (
          <ul data-testid="lend-limits" className="list-disc space-y-1 rounded border border-border bg-muted/40 p-3 pl-7 text-[13px] text-foreground">
            {expires && (
              <li>
                It ends by itself at {expires.toLocaleString([], { weekday: 'short', hour: 'numeric', minute: '2-digit' })}: canopy
                stops handing it out and the sign-in is revoked soon after. You can end it sooner.
              </li>
            )}
            {state.owner_turns_only && <li>Agents use it only for work you start, never for anyone else who asks them.</li>}
          </ul>
        )}
      </div>
    </Section>
  )
}

export function ConnectionSettings({ share, workspace, returnTo, turnOnCanopyWeb }: {
  share: ConnectionShare
  workspace: string
  returnTo: string
  turnOnCanopyWeb: boolean
}): JSX.Element | null {
  const navigate = useNavigate()
  const { state, opened, busy } = share
  const [confirmDisconnect, setConfirmDisconnect] = useState(false)
  const [disconnectError, setDisconnectError] = useState('')
  // What is shared now: once opened, from the verified statement; before that, from what the server stores
  // (display only: nothing is signed from it).
  const now = useMemo(() => (state && opened ? nextShare(state, opened.statement) : null), [state, opened])
  const checks = useMemo(() => {
    if (!state || !opened || !now) return null
    const { choice } = now
    return {
      leftOut: leftOutOf(state, choice, opened.trust),
      changed: changedEndorser(opened.trust, choice),
      vouchers: vouchersToDecide(opened.trust, choice),
      format: shareFormat(state, choice, opened.trust),
      unvouched: unvouchedMachines(state, choice, opened.trust),
    }
  }, [state, opened, now])
  if (!state) return null

  const ownerAgent = state.owner_agent
  const server = state.server
  const canopyWebShown = (!!server?.available || !!server?.rsa) && !!server?.provider_calls
  const canopyWebEnabled = canopyWebShown && !!server?.statements_enabled
  const stored = state.statement as { v?: number; agents: string[]; my_computers: string[]; canopy_web?: string } | null | undefined
  const canopyWebOn = now ? !!now.choice.canopyWeb
    : canopyWebEnabled && (state.state === 'unshared' ? !!server?.on : !!stored?.canopy_web)
  const machines = state.candidates.filter((c) => c.kind === 'device' && !c.agent_id && c.mine)
  const computers = new Set(now ? now.choice.myComputers : signedComputers(state, stored ?? null))
  const toggleComputer = (target: string) => {
    const next = new Set(computers)
    if (!next.delete(target)) next.add(target)
    void share.apply({ computers: [...next] })
  }
  const statement = opened?.statement
  const reconnected = !!opened && wasReconnected(state, statement)
  // A v3 statement names canopy-web by its RSA recipient key, so that is the key to compare.
  const keyChanged = !!opened && !!now && (statement?.v === 3
    ? !!statement.canopy_web && !!now.choice.canopyWeb && !!server?.rsa?.kid && server.rsa.kid !== statement.canopy_web
    : canopyWebKeyChanged(state, statement, now.choice))
  const unreachableOn = !!server && !server.available && !server.rsa && !!server.on
  const reconnect = reconnectHref(state, workspace, returnTo)
  const shared = !!state.statement

  async function disconnect() {
    setDisconnectError('')
    try {
      if (ownerAgent) await disconnectAgentConnection(ownerAgent.slug, state!.id)
      else await disconnectMine(state!.id)
      navigate(returnTo)
    } catch (e) {
      setDisconnectError(e instanceof Error ? e.message : 'Could not disconnect.')
    }
  }

  const elsewhere = !ownerAgent || canopyWebShown
  return (
    <>
      {elsewhere && (
        <Section
          id="connection-elsewhere"
          title="Also usable from"
          description="Besides the agents above: your own computers, and canopy-web's project screens and apps. Changing either asks for your passkey."
        >
          <div className="space-y-4">
        {!ownerAgent && (
          <fieldset className="space-y-2">
            <legend className="text-sm font-semibold text-foreground">Use on my computers</legend>
            {machines.length === 0 && (
              <p className="text-[13px] text-muted-foreground">No enrolled computers. Run: canopy vault device --enroll</p>
            )}
            {machines.map((m) => (
              <div key={m.target} className="flex items-start gap-2 text-sm">
                <input
                  id={`m-${m.target}`}
                  type="checkbox"
                  aria-label={m.runner_name || 'Unnamed computer'}
                  checked={computers.has(m.target)}
                  disabled={busy}
                  onChange={() => toggleComputer(m.target)}
                />
                <label htmlFor={`m-${m.target}`} className="space-y-0.5">
                  <span className="block">{m.runner_name || 'Unnamed computer'}</span>
                  <span className="block font-mono text-[12px] text-muted-foreground">{fingerprint(m.target)}</span>
                </label>
              </div>
            ))}
            {machines.length > 0 && (
              <p className="text-[12px] text-muted-foreground">
                Check the fingerprint against the one on that computer: it is the only way to tell it from one canopy
                invented. Ticking or unticking one asks for your passkey.
              </p>
            )}
          </fieldset>
        )}

        {canopyWebShown && (
          <fieldset className="space-y-1">
            <legend className="text-sm font-semibold text-foreground">Project screens and apps</legend>
            {turnOnCanopyWeb && <p data-testid="turn-on-steps" className="text-sm font-medium text-foreground">{TURN_ON_STEPS}</p>}
            <div className="flex items-start gap-2 text-sm">
              <input
                id="canopy-web"
                type="checkbox"
                aria-label="Project screens and apps"
                aria-describedby="canopy-web-why"
                checked={canopyWebEnabled && canopyWebOn}
                disabled={busy || !canopyWebEnabled}
                onChange={() => void share.apply({ canopyWeb: !canopyWebOn })}
              />
              <label htmlFor="canopy-web" id="canopy-web-why" className="space-y-0.5 text-[13px] text-muted-foreground">
                {CANOPY_WEB_WHY}
              </label>
            </div>
            {!canopyWebEnabled && (
              <p data-testid="canopy-web-unavailable" className="text-[13px] text-muted-foreground">
                {server?.on ? CANOPY_WEB_TURNS_OFF : CANOPY_WEB_NOT_YET}
              </p>
            )}
          </fieldset>
        )}
        {keyChanged && (
          <p data-testid="canopy-web-key-changed" role="alert" className="text-[13px] text-destructive">{CANOPY_WEB_CHANGED}</p>
        )}
        {unreachableOn && (
          <p data-testid="canopy-web-unreachable" className="text-[13px] text-foreground">{CANOPY_WEB_UNREACHABLE}</p>
        )}
          </div>
        </Section>
      )}

      <Section
        id="connection-settings"
        title="Manage"
        description="Security notices, how it is encrypted, and signing in again or removing it."
      >
        <div className="space-y-4">
        {reconnected && (
          <p role="alert" className="rounded border border-warning/40 bg-warning/10 p-3 text-[13px] text-foreground">{RECONNECTED}</p>
        )}

        {checks && checks.leftOut.length > 0 && (
          <ul data-testid="left-out" className="space-y-1 rounded border border-warning/40 bg-warning/10 p-3 text-[13px] text-foreground">
            {checks.leftOut.map((d) => (
              <li key={`${d.agent_id}:${d.target}`}>
                {d.runner_name || 'A computer'} <span className="font-mono text-[12px] text-muted-foreground">{fingerprint(d.target)}</span> is left out: {d.why}.
              </li>
            ))}
            {checks.unvouched.length > 0 && (
              <li className="space-y-1 pt-1">
                <p className="text-muted-foreground">
                  Vouch only if you know they run {[...new Set(checks.unvouched.map((m) => m.agentName))].join(' and ')}. Once you
                  do, they also receive what is shared with {new Set(checks.unvouched.map((m) => m.agentName)).size === 1 ? 'that agent' : 'those agents'} from now on.
                </p>
                <Button size="sm" variant="outline" disabled={busy} onClick={() => void share.vouch(checks.unvouched)}>
                  Vouch for {checks.unvouched.length === 1 ? 'this machine' : `these ${checks.unvouched.length} machines`}
                </Button>
              </li>
            )}
          </ul>
        )}
        {checks && checks.vouchers.length > 0 && !checks.changed && (
          <div data-testid="vouchers" className="space-y-2 rounded border border-warning/40 bg-warning/10 p-3 text-[13px] text-foreground">
            {checks.vouchers.map((v) => (
              <div key={v.by} className="space-y-1">
                <p>
                  {v.email || 'Someone'} vouches for machines it is shared with, and this browser has not trusted
                  them yet. Check this fingerprint with them first:
                </p>
                <p className="font-mono text-[12px] text-muted-foreground">{fingerprint(v.jkt)}</p>
                <Button size="sm" variant="outline" disabled={busy} onClick={() => void share.trustVoucher(v)}>
                  Trust {v.email || 'this person'}’s vouching
                </Button>
              </div>
            ))}
          </div>
        )}
        {checks?.changed && share.error !== changedWords(checks.changed) && (
          <p role="alert" className="rounded border border-destructive/30 bg-destructive/10 p-3 text-[13px] text-destructive">
            {changedWords(checks.changed)}
          </p>
        )}
        {share.dropped.length > 0 && (
          <p data-testid="dropped" className="text-[13px] text-foreground">
            Not carried over from before: {share.dropped.join('; ')}.
          </p>
        )}

        <details className="text-[13px] text-muted-foreground">
          <summary className="cursor-pointer">Encryption details</summary>
          <div className="mt-1 space-y-2">
            {checks?.format && (
              <p data-testid="share-format">
                {checks.format.v === 3
                  ? `${RSA_SHARE}${checks.format.why ? ` ${checks.format.why}` : ''}`
                  : `${CLASSICAL_SHARE}, not RSA-4096${checks.format.why ? `, because ${checks.format.why}` : ''}. Share again once that changes to move it to RSA-4096.`}
              </p>
            )}
            {shared && (
              <p>
                Sharing again seals it afresh for everyone above: after a machine is fixed, or to move it to
                RSA-4096.{' '}
                <Button size="sm" variant="outline" disabled={busy} onClick={() => void share.apply()}>Share again with your passkey</Button>
              </p>
            )}
          </div>
        </details>

        <p className="text-[12px] text-muted-foreground">
          Reconnect signs in to the account again, keeping its limits: after a password change, or to grant more
          access. Disconnect removes it for everyone it is shared with.
        </p>
        <div className="flex flex-wrap items-center gap-3">
          <a href={reconnect} className={buttonVariants({ size: 'sm', variant: 'outline' })}>Reconnect</a>
          {confirmDisconnect ? (
            <>
              <span className="text-[13px] text-foreground">Disconnect it? Nobody can use it after this.</span>
              <Button size="sm" variant="destructive" onClick={() => void disconnect()}>Disconnect</Button>
              <Button size="sm" variant="outline" onClick={() => setConfirmDisconnect(false)}>Keep it</Button>
            </>
          ) : (
            <Button size="sm" variant="outline" onClick={() => setConfirmDisconnect(true)}>Disconnect…</Button>
          )}
        </div>
        {disconnectError && <p role="alert" className="text-[13px] text-destructive">{disconnectError}</p>}
        </div>
      </Section>
    </>
  )
}
