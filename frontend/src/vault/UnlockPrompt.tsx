import { useCallback, useEffect, useRef, useState, type ReactNode } from 'react'
import { Button } from 'canopy-ui/ui'
import type { UnlockAsk, UnlockChoice, UnlockPrompt } from './operations'
import { LOST_PASSPHRASE } from './prf'

/**
 * "Unlock your vault key" — passkey or passphrase. A hook, so
 * each surface renders the prompt inline where the person is working:
 * `const { prompt, element } = useUnlockPrompt()`, pass `prompt` to the
 * operation, render `element`. The passphrase never leaves this component's
 * state except into the operation that derives a key from it.
 */
export function useUnlockPrompt(): { prompt: UnlockPrompt; element: ReactNode } {
  const [ask, setAsk] = useState<UnlockAsk | null>(null)
  const pending = useRef<{ resolve: (c: UnlockChoice) => void; reject: (e: Error) => void } | null>(null)

  const prompt = useCallback<UnlockPrompt>((a) => new Promise<UnlockChoice>((resolve, reject) => {
    pending.current = { resolve, reject }
    setAsk(a)
  }), [])

  const finish = (choice: UnlockChoice | null) => {
    const p = pending.current
    pending.current = null
    setAsk(null)
    if (choice) p?.resolve(choice)
    else p?.reject(new Error('Unlock cancelled — nothing was changed.'))
  }

  return { prompt, element: ask && <UnlockForm ask={ask} onFinish={finish} /> }
}

/** The form itself. It scrolls into view and takes focus when it appears, because it renders
 *  inline (where the page put it), which may be far from the button that asked. The passphrase
 *  lives in this component's state and goes nowhere but the `onFinish` call. */
function UnlockForm({ ask, onFinish }: { ask: UnlockAsk; onFinish: (choice: UnlockChoice | null) => void }) {
  const [passphrase, setPassphrase] = useState('')
  const [secretKey, setSecretKey] = useState('')
  const form = useRef<HTMLFormElement>(null)
  useEffect(() => {
    form.current?.scrollIntoView?.({ block: 'nearest' })
    form.current?.querySelector<HTMLElement>('button, input')?.focus()
  }, [])
  return (
    <form
      ref={form}
      role="dialog"
      aria-label="Unlock your vault key"
      className="mt-3 space-y-2 rounded-lg border border-border bg-card p-3 text-[12px]"
      data-testid="vault-unlock"
      onSubmit={(e) => {
        e.preventDefault()
        onFinish({ method: 'passphrase', passphrase, secretKey: secretKey.trim() || undefined })
      }}
    >
      <p className="font-medium text-foreground">Unlock your vault key</p>
      {ask.passkey && (
        <Button onClick={() => onFinish({ method: 'passkey' })} data-testid="vault-unlock-passkey"
                size="sm">
          Use my passkey
        </Button>
      )}
      {ask.passphrase && (
        <div className="flex flex-wrap items-center gap-2">
          <input type="password" value={passphrase} onChange={(e) => setPassphrase(e.target.value)}
                 autoComplete="current-password" aria-label="Vault passphrase" placeholder="Passphrase"
                 className="w-full sm:w-64" />
          {ask.needsSecretKey && (
            <input value={secretKey} onChange={(e) => setSecretKey(e.target.value)} autoComplete="off"
                   spellCheck={false} aria-label="Secret Key" placeholder="CV1-…  (from your Emergency Kit)"
                   className="w-full font-mono sm:w-72" />
          )}
          <Button type="submit" disabled={!passphrase || (ask.needsSecretKey && !secretKey.trim())}
                  data-testid="vault-unlock-passphrase"
                  variant="outline" size="sm">
            Unlock
          </Button>
        </div>
      )}
      <Button onClick={() => onFinish(null)}
              variant="link-muted" size="inline">Cancel</Button>
      {/* A new tab: this form renders in the embedded panel too, whose frame has no session. */}
      <p className="text-muted-foreground">
        <a href="/settings#vault-key" target="_blank" rel="noreferrer" data-testid="vault-unlock-lost"
           className="underline hover:text-foreground">{LOST_PASSPHRASE}</a>
      </p>
    </form>
  )
}
