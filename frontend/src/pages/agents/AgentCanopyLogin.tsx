import { useEffect, useState } from 'react'
import { Button } from 'canopy-ui/ui'

import { getAgentCredentialStatus } from '@/api/agents'
import {
  getPatRotation, giveCanopyLogin, rotatePatNow, setPatRotation, type LoginWaitingOut, type PatRotationOut,
} from '@/api/deviceKeys'
import { getKeyset } from '@/api/vault'
import { RecoveryCodeBox } from '@/components/vault/RecoveryCodeBox'
import { relativeAge } from '@/lib/relativeAge'
import { prepareRecoveryCode, vaultKeyForFlow, type PreparedRecovery } from '@/vault/operations'
import { browserSupportsPrf, keyFlowError } from '@/vault/prf'
import { useUnlockPrompt } from '@/vault/UnlockPrompt'

/**
 * The agent's own sign-in to canopy — how it reads its tasks, sends its email and
 * reports back. One click makes it (the browser never sees it) and files it for
 * approval: someone who manages the agent's vault approves it with a passkey, and
 * their browser writes it into the vault under its key (`pat_rotation.py`). Renewals,
 * scheduled or now, wait for the same approval; the current login keeps working until
 * then, and for 24 hours after. Whoever clicked and may approve goes straight to the
 * approval's page. Someone who has never set up their key does that first, inline: one
 * passkey touch and a recovery code to keep.
 *
 * One block: whether it exists, whether it renews, what waits for approval, and one way
 * to replace it now.
 */

// The variable name the agent's code reads it under (`apps/agents/credentials/pat_rotation.py::CANOPY_PAT_REF`).
export const CANOPY_LOGIN_REF = 'CANOPY_WEB_PAT'

const goTo = (path: string) => window.location.assign(path)

export function AgentCanopyLogin({
  slug,
  canEdit,
  reloadKey = 0,
  onChanged,
  go = goTo,
}: {
  slug: string
  canEdit: boolean
  /** Bumped when the vault's secrets changed, so this re-reads. */
  reloadKey?: number
  /** The login was made or replaced: the vault's table should show it. */
  onChanged?: () => void
  /** Open a page (the approval's): the browser's own navigation unless a test stands in. */
  go?: (path: string) => void
}) {
  const [hasLogin, setHasLogin] = useState<boolean | null>(null)
  const [rotation, setRotation] = useState<PatRotationOut | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [note, setNote] = useState('')
  const [code, setCode] = useState<PreparedRecovery | null>(null)
  const [waitingNow, setWaiting] = useState<LoginWaitingOut | null>(null)
  const { prompt, element } = useUnlockPrompt()

  useEffect(() => {
    let cancelled = false
    getAgentCredentialStatus(slug).then(
      (rows) => !cancelled && setHasLogin(rows.some((r) => r.name === CANOPY_LOGIN_REF && r.set)),
      () => !cancelled && setError('Could not read whether it has a canopy login — reload the page.'),
    )
    if (canEdit) getPatRotation(slug).then((r) => !cancelled && setRotation(r), () => undefined)
    return () => {
      cancelled = true
    }
  }, [slug, canEdit, reloadKey])

  const fail = (e: unknown, fallback: string) => setError(keyFlowError(e, fallback))

  const run = async (fn: () => Promise<void>, fallback: string) => {
    setBusy(true)
    setError('')
    setNote('')
    try {
      await fn()
    } catch (e) {
      fail(e, fallback)
    } finally {
      setBusy(false)
    }
  }

  /** A new login waits for approval: whoever may approve it goes there now; anyone else is told. */
  const awaitApproval = (waiting: LoginWaitingOut | null | undefined) => {
    if (waiting?.may_approve) go(waiting.approval_path)
  }

  const mint = async () => {
    const out = await giveCanopyLogin(slug)
    if (out.waiting) {
      setRotation((r) => (r ? { ...r, waiting: out.waiting } : r))
      setWaiting(out.waiting)
      awaitApproval(out.waiting)
      onChanged?.()
      return
    }
    setNote(out.rotation_enabled
      ? `Done — it signs in to canopy as ${out.user_email}, and the login renews itself.`
      : `Done — it signs in to canopy as ${out.user_email}.${out.rotation_note ? ` It won't renew on its own yet: ${out.rotation_note}` : ''}`)
    setHasLogin(true)
    onChanged?.()
  }

  const give = () => run(async () => {
    const ks = await getKeyset()
    if (!ks.exists) {
      // Nobody could open the stored login yet: set up the person's key first.
      const got = await vaultKeyForFlow(await browserSupportsPrf(), prompt)
      if (!got) {
        setError('This browser’s passkey can’t hold your key. Set it up with a passphrase under Settings → Security → You, then come back.')
        return
      }
      setCode(await prepareRecoveryCode(got.me))
      return // continues in keepCode, once the code is saved
    }
    await mint()
  }, 'Could not give it its canopy login.')

  const keepCode = () => run(async () => {
    if (!code) return
    await code.commit()
    setCode(null)
    await mint()
  }, 'Could not finish.')

  const renew = (enabled: boolean) => run(async () => {
    if (!rotation) return
    setRotation(await setPatRotation(slug, enabled, rotation.period_days))
  }, 'Could not change renewal.')

  const replaceNow = () => {
    if (!window.confirm('Make a new login now? The old one keeps working for 24 hours.')) return
    // Renewing is the graceful way; with it off, making one afresh is the same thing.
    if (rotation?.enabled) {
      void run(async () => {
        const out = await rotatePatNow(slug)
        setRotation(out)
        awaitApproval(out.waiting)
        onChanged?.()
      }, 'Could not make a new login.')
    } else void give()
  }

  const last = rotation?.history[0]
  const waiting = waitingNow ?? rotation?.waiting ?? null
  return (
    <section id="canopy-login" className="scroll-mt-6 space-y-2" data-testid="agent-canopy-login">
      <span id="cred-pat-rotation" />
      {hasLogin === null ? null : hasLogin ? (
        <p className="text-[12px]" data-testid="canopy-login-ok">
          <span className="text-success">Stored ✓</span>
          <span className="text-muted-foreground"> — it signs in to canopy with its own login, kept in the vault.</span>
        </p>
      ) : (
        <p className="text-[12px] text-muted-foreground">
          It has no canopy login yet. That is how it signs in to canopy to read its tasks, send its email and report
          back. One click makes it and keeps it in the vault; it renews itself.
        </p>
      )}

      {waiting && (
        <p className="text-[12px] text-foreground" data-testid="canopy-login-waiting">
          {waiting.purpose === 'canopy_login' ? 'Its login is made and' : 'A new login'} waits for someone who manages
          its vault to approve it ({waiting.approval_key}); approving stores it in the vault
          {waiting.purpose === 'canopy_login' ? '' : ', and the current one keeps working until then'}.{' '}
          <a href={waiting.approval_path} className="text-primary underline" data-testid="canopy-login-approval">
            {waiting.may_approve ? 'Approve it' : 'See the request'}
          </a>
        </p>
      )}

      {canEdit && !hasLogin && hasLogin !== null && !code && !waiting && (
        <Button size="sm" disabled={busy} onClick={() => void give()} data-testid="canopy-login-give">
          {busy ? 'Working…' : 'Give it its canopy login'}
        </Button>
      )}

      {canEdit && hasLogin && rotation && !code && (
        <div className="space-y-1">
          <div className="flex flex-wrap items-center gap-3 text-[12px] text-foreground">
            <label className="flex items-center gap-2">
              <input
                type="checkbox"
                checked={rotation.enabled}
                disabled={busy}
                onChange={() => void renew(!rotation.enabled)}
                aria-label="Renew this login automatically"
                data-testid="pat-rotation-enabled"
              />
              Renew it automatically, every {rotation.period_days} days
            </label>
            <button
              type="button"
              disabled={busy || !!waiting}
              onClick={replaceNow}
              data-testid="pat-rotate-now"
              className="min-h-11 rounded-md border border-input px-3 py-1 text-[12px] text-foreground hover:border-primary disabled:opacity-40 sm:min-h-0"
            >
              Make a new login now
            </button>
          </div>
          <p className="text-[11px] text-muted-foreground" data-testid="pat-rotation-summary">
            {rotation.last_rotated_at ? `Last renewed ${relativeAge(rotation.last_rotated_at)}` : 'Not renewed yet'}
            {rotation.enabled && rotation.next_due_at ? ` · next ${new Date(rotation.next_due_at).toLocaleDateString()}` : ''}
            {!rotation.enabled && ' · it will stop working when it expires'}
            {last?.status === 'failed' && <span className="text-destructive"> · last attempt failed: {last.detail}</span>}
            {last?.status === 'closed' && !waiting && <span> · the last new login was not approved: {last.detail}</span>}
          </p>
        </div>
      )}

      {code && (
        <RecoveryCodeBox
          testId="canopy-login-code" savedTestId="canopy-login-saved" continueTestId="canopy-login-continue"
          title="Your recovery code — shown once"
          code={code.code}
          filename="canopy-recovery-code.txt"
          fileText={`Canopy recovery code\n\n${code.code}\n\nIf you lose your passkey, this code gets you back into your agents' secrets. Keep it offline.\n`}
          busy={busy}
          onContinue={() => void keepCode()}
        >
          Your key is set up. If you lose your passkey, this code gets you back into your agents’ secrets. canopy-web
          doesn’t keep a copy — save it in your password manager.
        </RecoveryCodeBox>
      )}

      {note && <p className="text-[12px] text-success" data-testid="canopy-login-note">{note}</p>}
      {error && <p className="text-[12px] text-destructive" data-testid="canopy-login-error">{error}</p>}
      {element}
    </section>
  )
}
