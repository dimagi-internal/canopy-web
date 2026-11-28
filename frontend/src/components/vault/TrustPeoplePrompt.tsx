import type { JSX } from 'react'
import { Button } from 'canopy-ui/ui'
import { savePins, type Endorser } from '@/vault/trust'
import { fingerprint } from '@/vault/zk'

/**
 * "Do you trust these people's word for <whose> machines?" — the people who vouched for the machines
 * a value would be sealed to, whom this browser has not trusted yet, each with their key's
 * fingerprint to check with them. Accepting pins them here (`trust.savePins`) and hands back their
 * ids, for `trust.assess`'s `accept`. One prompt for every page that seals to an agent's machines.
 */
export function TrustPeoplePrompt({ people, whose, busy, onAccept }: {
  people: Endorser[]
  whose: string
  busy?: boolean
  onAccept: (ids: string[]) => void
}): JSX.Element {
  return (
    <div className="rounded-md border border-warning bg-warning/10 p-3 text-[13px]" data-testid="trust-people">
      <p className="font-medium text-foreground">Do you trust these people&rsquo;s word for {whose} machines?</p>
      <p className="mt-0.5 text-[12px] text-muted-foreground">
        Only machines someone you trust vouched for are sealed to. Check each fingerprint with the person.
      </p>
      <ul className="mt-2 space-y-0.5">
        {people.map((p) => <li key={p.by} className="font-mono text-[12px]">{p.email} · {fingerprint(p.jkt)}</li>)}
      </ul>
      <Button className="mt-2" variant="outline" disabled={busy} data-testid="trust-people-accept"
              onClick={() => {
                savePins(people.map((p) => ({ by: p.by, jkt: p.jkt, email: p.email })))
                onAccept(people.map((p) => p.by))
              }}>
        I checked: trust them and continue
      </Button>
    </div>
  )
}
