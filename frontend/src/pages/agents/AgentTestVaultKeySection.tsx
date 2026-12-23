import { useEffect, useState } from 'react'

import { confirmAction, Switch } from 'canopy-ui/ui'
import { getTestVaultKey, setTestVaultKey, type TestVaultKeyOut } from '@/api/vault'
import { LoadFailed } from '@/components/vault/LoadFailed'
import { relativeAge } from '@/lib/relativeAge'

// An agent login's TEST vault key (apps/agents/credentials/login_test_key.py): off by
// default; while on, the agent's own canopy login may make a passphrase-sealed vault
// key, so a test harness signed in as the agent can read its own private conversations
// and use screens with its own connections. The login can also turn it on or off itself.
// Here an admin turns it on with a passkey; turning it off deletes the key and
// everything it was given.

export function AgentTestVaultKeySection({ slug, canEdit }: { slug: string; canEdit: boolean }) {
  const [state, setState] = useState<TestVaultKeyOut | null>(null)
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let cancelled = false
    if (!canEdit) return
    getTestVaultKey(slug).then((s) => !cancelled && setState(s), () => !cancelled && setFailed(true))
    return () => {
      cancelled = true
    }
  }, [slug, canEdit])

  if (!canEdit) return null
  if (state === null) return failed ? <LoadFailed what="the test vault key" /> : null

  const toggle = async () => {
    const next = !state.enabled
    if (!next && state.has_key && !(await confirmAction({ title: 'Turn the test vault key off?', body: 'Its key, its copies of the private conversations it is in, and its own connections are deleted.', action: 'Turn off', destructive: true }))) return
    setBusy(true)
    setError(null)
    try {
      setState(await setTestVaultKey(slug, next))
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed')
    } finally {
      setBusy(false)
    }
  }

  const who = state.login_email || 'its canopy login'
  return (
    <section id="cred-test-vault-key" className="mb-6" data-testid="agent-test-vault-key">
      <label className="flex items-center gap-2 text-[12px] text-foreground">
        <Switch
          label="Let this agent's own login hold a test vault key"
          checked={state.enabled}
          disabled={busy || !state.login_email}
          data-testid="test-vault-key-enabled"
          onCheckedChange={() => void toggle()}
        />
        Let {who} hold a test vault key
      </label>
      <p className="mt-1 text-[11px] text-muted-foreground">
        For testing: a test harness signed in as this agent can then read the private conversations it is in and
        connect its own accounts, and nothing else. The agent&rsquo;s own login can turn this on or off itself; turning
        it off here stops it and deletes the key.
      </p>
      <p className="mt-1 text-[11px] text-muted-foreground" data-testid="test-vault-key-summary">
        {!state.login_email
          ? 'This agent has no canopy login of its own.'
          : state.has_key
            ? `Key ${state.key_jkt.slice(0, 12)}… made ${state.key_made_at ? relativeAge(state.key_made_at) : ''}` +
              ` · holds ${state.conversations} private conversation${state.conversations === 1 ? '' : 's'}`
            : state.enabled ? 'On · no key made yet' : 'Off'}
      </p>
      {error && <p className="mt-1 text-[12px] text-destructive">{error}</p>}
    </section>
  )
}
