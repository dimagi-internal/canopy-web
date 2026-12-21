import { useCallback, useEffect, useState } from 'react'
import { Button } from 'canopy-ui/ui'
import { getMyLockedValues, type MyLockedValuesOut } from '@/api/vault'
import { scopedPath } from '@/lib/scopedLinks'
import { convertLocked, unlockVaultKey, type ConvertResult, type Unlock, type Unlocked } from '@/vault/operations'
import { useUnlockPrompt } from '@/vault/UnlockPrompt'
import { freshStepUp } from '@/vault/grantEveryPending'
import { keyFlowError } from '@/vault/prf'

const agentPage = (v: MyLockedValuesOut) => scopedPath(v.workspace, `/agents/${v.agent}/settings/security#cred-zk`)

type Outcome = ConvertResult & { failed?: string }

/**
 * Values still locked to their first readers (`/settings/vault-grants`): every agent vault you
 * manage holding values sealed to the people and machines approved when each was made, rather
 * than under its key, so no machine approved since can read them. One unlock of your vault key
 * (and one passkey step-up) re-encrypts every one sealed to you under its vault's key
 * (`convertLocked`), vault by vault; a failure on one is recorded and the rest go on. Values
 * sealed only to other people say who can convert them; those sealed to no person are set again.
 */
export function LockedValuesPanel() {
  const unlocker = useUnlockPrompt()
  const [vaults, setVaults] = useState<MyLockedValuesOut[] | null>(null)
  const [failed, setFailed] = useState('')
  const [busy, setBusy] = useState(false)
  const [results, setResults] = useState<Record<string, Outcome>>({})
  const load = useCallback(() => {
    setFailed('')
    getMyLockedValues()
      .then(setVaults)
      .catch((e) => { setVaults([]); setFailed(e instanceof Error ? e.message : 'Could not load the values still locked') })
  }, [])
  useEffect(load, [load])

  if (vaults === null || (!failed && vaults.length === 0)) return null
  const convertible = vaults.filter((v) => v.can_convert)
  const run = async () => {
    setBusy(true)
    setResults({})
    try {
      // One unlock and one step-up for the whole run, asked before the first vault.
      const me = await unlockVaultKey(unlocker.prompt)
      const once: Unlock = async (): Promise<Unlocked> => me
      await freshStepUp()
      for (const v of convertible) {
        let r: Outcome
        try {
          r = await convertLocked(v.agent, once, v.workspace)
        } catch (e) {
          r = { converted: [], left: [], failed: keyFlowError(e, 'Could not convert them') }
        }
        setResults((m) => ({ ...m, [v.vault_id]: r }))
      }
    } catch (e) {
      setFailed(keyFlowError(e, 'Could not unlock your vault key'))
    } finally {
      setBusy(false)
    }
  }
  const done = Object.keys(results).length > 0

  return (
    <section className="mt-8 space-y-3" data-testid="locked-values" id="locked-values">
      <h3 className="text-sm font-medium text-foreground">Values still locked to their first readers</h3>
      <p className="text-sm text-foreground">
        These values were locked to the people and machines approved when each was made, not to the vault&rsquo;s
        key, so no machine approved since can read them. One unlock of your vault key re-locks the ones locked to
        you under each vault&rsquo;s key; your browser does it, canopy-web never sees them.
      </p>
      {failed && <p className="text-sm text-destructive" data-testid="locked-values-failed">{failed}</p>}
      <ul className="divide-y divide-border rounded-md border border-border text-sm" data-testid="locked-values-list">
        {vaults.map((v) => {
          const r = results[v.vault_id]
          return (
            <li key={v.vault_id} className="space-y-1 px-3 py-2" data-testid={`locked-values-${v.agent}`}>
              <p className="m-0">
                <a href={agentPage(v)} className="font-medium text-foreground hover:underline">{v.agent}</a>
                <span className="text-muted-foreground"> (agent vault, {v.workspace})</span>
              </p>
              {!r && v.yours.length > 0 && (
                <p className="m-0 text-foreground" data-testid={`locked-values-yours-${v.agent}`}>
                  {v.can_convert ? 'Will re-lock: ' : 'Locked to you: '}{v.yours.join(', ')}
                </p>
              )}
              {!r && v.yours.length > 0 && !v.can_convert && (
                <p className="m-0 text-warning" data-testid={`locked-values-reason-${v.agent}`}>
                  {v.reason === 'no_copy' ? 'You hold no copy of its current key: a holder gives you one first.'
                    : 'You manage its vault but are not an owner or admin of the agent.'}
                </p>
              )}
              {v.others.length > 0 && (
                <p className="m-0 text-warning" data-testid={`locked-values-others-${v.agent}`}>
                  {v.others.join(', ')}: locked to {v.others_can.length ? v.others_can.join(', ') : 'other people'},
                  not to you; one of them converts {v.others.length === 1 ? 'it' : 'them'} here.
                </p>
              )}
              {v.machines_only.length > 0 && (
                <p className="m-0 text-warning" data-testid={`locked-values-machines-${v.agent}`}>
                  {v.machines_only.join(', ')}: locked to machines only, which no browser can open. Set{' '}
                  {v.machines_only.length === 1 ? 'it' : 'them'} again on the agent&rsquo;s page (rotate its canopy
                  login for CANOPY_WEB_PAT): the new value goes under the vault key.
                </p>
              )}
              {r?.failed && (
                <p className="m-0 text-destructive" data-testid={`locked-values-error-${v.agent}`}>Not converted: {r.failed}</p>
              )}
              {r && !r.failed && (
                <p className="m-0 text-success" data-testid={`locked-values-done-${v.agent}`}>
                  {r.converted.length ? `Re-locked under the vault key: ${r.converted.join(', ')}` : 'Nothing to re-lock.'}
                  {r.left.length ? ` Left (not locked to you): ${r.left.join(', ')}.` : ''}
                </p>
              )}
            </li>
          )
        })}
      </ul>
      <div className="flex flex-wrap items-center gap-3">
        {convertible.length > 0 && !done && (
          <Button size="sm" disabled={busy} onClick={() => void run()} data-testid="locked-values-run">
            {busy ? 'Re-locking…'
              : `Re-lock ${convertible.length === 1 ? 'them' : `all ${convertible.length} vaults`} under the vault key (one passkey touch)`}
          </Button>
        )}
        {done && !busy && (
          <Button size="sm" variant="outline" onClick={() => { setResults({}); load() }} data-testid="locked-values-reload">
            Check again
          </Button>
        )}
      </div>
      {unlocker.element}
    </section>
  )
}
