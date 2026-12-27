import { useEffect, useState } from 'react'
import { Loading, Switch } from 'canopy-ui/ui'
import { listStartAtOnce, setStartAtOnce, type StartAtOncePair } from '@/api/startAtOnce'

const key = (p: StartAtOncePair): string => `${p.from_agent}:${p.to_agent}`

/**
 * One switch per pair of your agents: may the first start work for the second while you are talking to it,
 * without your passkey. Off by default. A pair is listed once one has asked you to hand work to the other.
 */
export function StartAtOncePanel() {
  const [pairs, setPairs] = useState<StartAtOncePair[] | null>(null)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')

  useEffect(() => {
    listStartAtOnce()
      .then(setPairs)
      .catch(() => setError('Could not load this setting.'))
  }, [])

  async function change(pair: StartAtOncePair, on: boolean) {
    setBusy(key(pair))
    setError('')
    try {
      const now = await setStartAtOnce(pair, on)
      setPairs((all) => (all ?? []).map((p) => (key(p) === key(now) ? now : p)))
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not change it.')
    } finally {
      setBusy('')
    }
  }

  return (
    <div className="rounded-xl border border-border bg-card p-5 space-y-3" data-testid="settings-start-at-once">
      <div>
        <h2 className="text-sm font-semibold text-foreground">Start work for another agent at once</h2>
        <p className="mt-1 text-sm text-muted-foreground">
          When an agent hands work to your agent in another organization, it waits for your passkey. Turn a pair on and
          it starts at once instead, only while you are typing to the first agent in canopy and nobody else has written
          there. Canopy shows you in the conversation what was sent, with a link to stop it. Work that mentions
          deleting, secrets, access or money still waits for your passkey.
        </p>
      </div>
      {error && <p className="text-sm text-destructive">{error}</p>}
      {pairs === null ? (
        !error && <Loading />
      ) : pairs.length === 0 ? (
        <p className="text-sm text-muted-foreground">
          None yet. A pair shows here after one of your agents has asked you to hand work to another.
        </p>
      ) : (
        <ul className="space-y-2">
          {pairs.map((p) => (
            <li key={key(p)} className="flex items-center justify-between gap-3 text-sm text-foreground">
              <span>
                {p.from_name} may start work for {p.to_name}
              </span>
              <Switch
                checked={p.on}
                label={`${p.from_name} may start work for ${p.to_name}`}
                disabled={busy === key(p)}
                onCheckedChange={(on: boolean) => void change(p, on)}
              />
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
