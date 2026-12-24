import { useEffect, useState } from 'react'
import { Button } from 'canopy-ui/ui'
import { getKeyset, myAppKeys, type AppKeyCopy, type VaultKeysetOut } from '@/api/vault'
import { myKeyCopies, type MyKeyCopy } from '@/api/chat'
import { onlyMine, openAppKeys } from '@/vault/appKeyCopies'
import { atStake, atStakeLost, replaceKeepingConversations } from '@/vault/conversationCopies'
import { readNewKeyImpact, type NewKeyImpact } from '@/vault/newKeyImpact'
import {
  createVaultKeyWithPasskey,
  createVaultKeyWithPassphrase,
  stepUpAndUnlock,
  unlockVaultKey,
  type UnlockPrompt,
} from '@/vault/operations'
import { keyFlowError, PrfUnsupportedError } from '@/vault/prf'
import { passphraseProblem } from '@/vault/zk'

/**
 * "Create a new vault key": one screen, for someone replacing their key, or who may have
 * lost everything that opens the current one. It asks whether they can still unlock the
 * current key: if so, the old key signs for the new one (a succession), keepers give the
 * new key every vault the old one had, and nobody has to confirm it; their private
 * conversations and their copies of apps' keys are carried over too. If not, it is a fresh start: it says what that costs
 * (which vaults, who can let them back in), and works with a passkey that gives no PRF
 * output (the new key is then sealed by a new passphrase, and the old key is never asked for).
 */

type Carry = 'carry' | 'without'

function noticeFor(out: { carried: number; lost: MyKeyCopy[] }, carry: boolean): string {
  if (out.lost.length) {
    return `${out.lost.length} private conversation${out.lost.length === 1 ? '' : 's'} ${
      carry ? 'could not be carried over (your copy was already out of date)' : 'not carried over'}. `
      + 'Ask someone in each to give you a fresh copy (People → Give key).' + atStakeLost(out.lost)
  }
  if (out.carried) return `Your ${out.carried} private conversation${out.carried === 1 ? ' was' : 's were'} carried over to the new key.`
  return ''
}

export function NewVaultKey({ userId, passkeyOk, prompt, onCreated, onCancel }: {
  userId: string
  /** False: this browser or these passkeys cannot hold a key, so ask for a passphrase from the start. */
  passkeyOk: boolean
  prompt: UnlockPrompt
  onCreated: (keyset: VaultKeysetOut, secretKey: string | null, notice: string) => void
  onCancel: () => void
}) {
  const [copies, setCopies] = useState<MyKeyCopy[] | null>(null)
  const [apps, setApps] = useState<AppKeyCopy[] | null>(null)
  const [leaveApps, setLeaveApps] = useState(false)
  const [impact, setImpact] = useState<NewKeyImpact | null>(null)
  const [carry, setCarry] = useState<Carry | null>(null)
  const [noPrf, setNoPrf] = useState(false)
  const [pass1, setPass1] = useState('')
  const [pass2, setPass2] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    let cancelled = false
    myKeyCopies()
      .then((c) => !cancelled && setCopies(c))
      .catch((e: unknown) => !cancelled && setError(`Could not list your private conversations, so nothing was changed: ${
        e instanceof Error ? e.message : 'the request failed'}.`))
    myAppKeys()
      .then((a) => !cancelled && setApps(a))
      .catch((e: unknown) => !cancelled && setError(`Could not list the apps whose encrypted data you can open, so nothing was changed: ${
        e instanceof Error ? e.message : 'the request failed'}.`))
    readNewKeyImpact(userId)
      .then((i) => !cancelled && setImpact(i))
      .catch(() => !cancelled && setImpact({ vaults: [], unread: ['your vaults'] }))
    return () => {
      cancelled = true
    }
  }, [userId])

  const withPassphrase = !passkeyOk || noPrf
  const problem = pass1 ? passphraseProblem(pass1) : null
  const mismatch = pass2 !== '' && pass1 !== pass2
  const passphraseReady = !withPassphrase || (pass1 !== '' && !problem && pass1 === pass2)
  const lostApps = carry === 'without' ? onlyMine(apps ?? []) : []
  const ready = copies !== null && apps !== null && impact !== null && passphraseReady && carry !== null
    && (!lostApps.length || leaveApps)

  const create = async () => {
    if (!ready || copies === null || apps === null) return
    const canUnlock = carry === 'carry'
    const carrying = copies.length > 0 && canUnlock
    setBusy(true)
    setError('')
    let made = false
    let secretKey: string | null = null
    const unlockOld = async () => {
      try {
        return (await stepUpAndUnlock(await getKeyset())) ?? await unlockVaultKey(prompt)
      } catch (e) {
        if (!(e instanceof PrfUnsupportedError)) throw e
        // Not the same fix as below: a new passphrase cannot open the OLD key.
        throw new Error('This passkey cannot unlock your current key, so nothing was changed. Choose '
          + '“I can’t unlock it” to create the key without carrying them over.', { cause: e })
      }
    }
    // Opened once: it carries the conversations over AND signs for the new key.
    let old: Awaited<ReturnType<typeof unlockOld>> | null = null
    const openOld = async () => (old ??= await unlockOld())
    const makeNew = async () => {
      const vouch = canUnlock ? await openOld() : null
      const keep = { open: vouch ? await openAppKeys(apps, vouch) : [], leave: !canUnlock && leaveApps }
      if (withPassphrase) {
        const out = await createVaultKeyWithPassphrase(pass1, true, vouch, keep)
        made = true
        secretKey = out.secretKey
        return out
      }
      const out = await createVaultKeyWithPasskey(true, undefined, vouch, keep)
      made = true
      return out
    }
    try {
      const out = await replaceKeepingConversations(openOld, makeNew, copies, { carry: carrying })
      onCreated(out.keyset, secretKey, noticeFor(out, carrying))
    } catch (e) {
      if (made) {
        // The key IS replaced (only carrying failed): this may be the one chance to show its Secret Key.
        const message = e instanceof Error ? e.message : 'Your new vault key is set.'
        onCreated(await getKeyset(), secretKey, message)
      } else if (e instanceof PrfUnsupportedError) {
        setNoPrf(true)
        setError('Your passkey can’t hold a vault key, so nothing was changed. Choose a new passphrase instead; '
          + 'you will also get a new Secret Key.')
      } else {
        setError(keyFlowError(e, 'Something went wrong. Nothing was changed.'))
      }
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="space-y-3 rounded-lg border border-border bg-card p-3 text-[12px]" data-testid="new-key">
      <p className="font-medium text-foreground">Create a new vault key</p>
      <p className="text-foreground" data-testid="new-key-lead">
        This does not need your current passphrase, Secret Key or passkey, and nothing stored in any vault is deleted.
        We may ask you to touch a passkey on this account, only to confirm it is you.
      </p>
      <p className="text-muted-foreground">
        Your copy of each vault below stops opening until someone lets you back in. Your recovery code, if you made one,
        stops working.
      </p>

      {impact === null ? (
        <p className="text-muted-foreground" data-testid="new-key-loading">Checking which vaults you hold a copy of…</p>
      ) : (
        <div className="space-y-1">
          {impact.vaults.length === 0 ? (
            <p className="text-muted-foreground" data-testid="new-key-no-vaults">You hold no copy of any vault we could read.</p>
          ) : (
            <ul className="space-y-1" data-testid="new-key-vaults">
              {impact.vaults.map((v) => (
                <li key={v.id} data-testid={`new-key-vault-${v.id}`}>
                  <span className="text-foreground">{v.name}</span>
                  <span className="text-muted-foreground"> ({v.kind === 'agent' ? 'agent vault' : 'workspace vault'}): </span>
                  {v.alone ? (
                    <span className="font-medium text-warning" data-testid="new-key-alone">
                      only you can open it. Check with an owner or admin first.
                    </span>
                  ) : (
                    <span className="text-muted-foreground">{v.letsYouBackIn.join(', ')} can let you back in.</span>
                  )}
                </li>
              ))}
            </ul>
          )}
          {impact.unread.length > 0 && (
            <p className="text-warning" data-testid="new-key-unread">
              Could not read {impact.unread.join(', ')}. You may hold a copy of those too.
            </p>
          )}
        </div>
      )}

      {apps !== null && apps.length > 0 && (
        <div className="space-y-1" data-testid="new-key-apps">
          <p className="text-foreground">You hold a key to the encrypted data of:</p>
          <ul className="space-y-1">
            {apps.map((a) => (
              <li key={a.vault_id}>
                <span className="text-foreground">{a.name}</span>
                <span className="text-muted-foreground"> ({a.workspace}): </span>
                {a.others.length
                  ? <span className="text-muted-foreground">{a.others.join(', ')} can let you back in.</span>
                  : <span className="font-medium text-warning">only you can open it.</span>}
              </li>
            ))}
          </ul>
        </div>
      )}

      {copies !== null && (
        <fieldset className="space-y-1" data-testid="new-key-conversations">
          <legend className="whitespace-pre-line text-muted-foreground">
            {copies.length > 0 ? atStake(copies).trim() : 'Can you still unlock your current key?'}
          </legend>
          <label className="flex items-center gap-2 text-foreground">
            <input type="radio" name="new-key-carry" checked={carry === 'carry'} disabled={busy}
                   onChange={() => setCarry('carry')} data-testid="new-key-carry" />
            {copies.length > 0
              ? 'I can unlock my current key, carry them over'
              : 'I can unlock my current key'}
          </label>
          <label className="flex items-center gap-2 text-foreground">
            <input type="radio" name="new-key-carry" checked={carry === 'without'} disabled={busy}
                   onChange={() => setCarry('without')} data-testid="new-key-without" />
            {copies.length > 0
              ? <>I can&rsquo;t unlock it, create the key without carrying them over</>
              : <>I can&rsquo;t unlock it</>}
          </label>
          {carry === 'carry' && (
            <p className="text-muted-foreground" data-testid="new-key-succession-note">
              Your current key signs for the new one, so you keep every vault: keepers pass each one on to the new key
              and nobody has to confirm it.
              {!!apps?.length && ' Your keys to apps’ encrypted data come with you.'}
            </p>
          )}
          {carry === 'without' && (
            <p className="text-muted-foreground" data-testid="new-key-without-note">
              An owner or admin of each vault above confirms your new key before you get it back.
              {copies.length > 0 && ' Your private conversations stay as they are for everyone else. Anyone in each conversation can give you a fresh copy (People → Give key).'}
            </p>
          )}
          {lostApps.length > 0 && (
            <label className="flex items-start gap-2 text-destructive">
              <input type="checkbox" checked={leaveApps} disabled={busy} onChange={(e) => setLeaveApps(e.target.checked)}
                     data-testid="new-key-lose-apps" />
              <span>
                I understand that everything in {lostApps.map((a) => a.name).join(', ')} is lost for good. Nobody, canopy
                included, can open it again. A recovery code you saved opens your current key: use that instead if you have it.
              </span>
            </label>
          )}
        </fieldset>
      )}

      {withPassphrase && (
        <div className="space-y-1" data-testid="new-key-passphrase">
          <div className="flex flex-wrap gap-2">
            <input type="password" value={pass1} onChange={(e) => setPass1(e.target.value)} autoComplete="new-password"
                   aria-label="New vault passphrase" placeholder="New passphrase (12+ characters)"
                   className="w-full sm:w-64" />
            <input type="password" value={pass2} onChange={(e) => setPass2(e.target.value)} autoComplete="new-password"
                   aria-label="Repeat the passphrase" placeholder="Repeat it"
                   className="w-full sm:w-64" />
          </div>
          {(problem || mismatch) && (
            <p className="text-warning" data-testid="new-key-passphrase-problem">{problem ?? 'The two do not match.'}</p>
          )}
          <p className="text-muted-foreground">You will get a new Secret Key and Emergency Kit to save.</p>
        </div>
      )}

      {error && <p className="text-destructive" data-testid="new-key-error">{error}</p>}

      <div className="flex flex-wrap gap-2">
        <Button size="sm" disabled={busy || !ready} onClick={() => void create()} data-testid="new-key-create">
          {busy ? 'Working…' : 'Create a new vault key'}
        </Button>
        <Button size="sm" variant="ghost" disabled={busy} onClick={onCancel} data-testid="new-key-cancel">Cancel</Button>
      </div>
    </div>
  )
}
