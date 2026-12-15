import { useEffect, useState, type JSX } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { Button, StatusBadge } from 'canopy-ui/ui'

import { listFleetAgents, type RunnerFleetAgentOut } from '@/api/runnerFleets'
import { Td, Th, Tr } from '@/components/DataTable'
import { usePolled } from '@/hooks/usePolled'
import { scopedPath } from '@/lib/scopedLinks'
import { useGiveAccess } from '@/vault/useGiveAccess'

const POLL_MS = 30_000

/** The agents whose work runs on this fleet, and whether its machines can open each one's
 *  secrets. One approval (a passkey touch, in this browser) wraps the agent's vault key to
 *  ONE machine; canopy-web copies it to every other machine, and to each that joins later. */
export function FleetAgents({ fleetId }: { fleetId: string }): JSX.Element {
  const { data, error, refresh } = usePolled(() => listFleetAgents(fleetId), { ms: POLL_MS, deps: [fleetId] })
  const giver = useGiveAccess()
  const [busy, setBusy] = useState<string | null>(null)
  const [failed, setFailed] = useState<string | null>(null)
  const { hash } = useLocation()
  // A link to the fleet's Agents (an email, Your runners, an agent's setup) lands here.
  const loaded = data !== undefined
  useEffect(() => {
    if (hash === '#agents' && loaded) document.getElementById('agents')?.scrollIntoView?.({ block: 'start' })
  }, [hash, loaded])

  const give = async (a: RunnerFleetAgentOut) => {
    setBusy(a.slug)
    setFailed(null)
    try {
      await giver.run([a.slug], { only: (t) => t.kind === 'device' && t.target === a.key })
      await refresh()
    } catch (e) {
      setFailed(e instanceof Error ? e.message : `Could not give the fleet access to ${a.slug}`)
    } finally {
      setBusy(null)
    }
  }

  return (
    <section id="agents" aria-label="Agents" data-testid="fleet-agents">
      <h3 className="text-[15px] font-semibold text-foreground">Agents</h3>
      <p className="mb-2 mt-0.5 text-[12px] text-muted-foreground">
        The agents whose work runs here. Each one&rsquo;s secrets stay sealed until a person in its vault approves
        it once for the fleet: that one approval covers every machine, now and after replacements.
      </p>
      {!data && error && <p className="text-[13px] text-destructive">{error.message}</p>}
      {!data && !error && <p className="text-[13px] text-muted-foreground">Loading…</p>}
      {data && data.length === 0 && (
        <p className="py-3 text-[13px] text-muted-foreground">No agent&rsquo;s work is routed to this fleet yet.</p>
      )}
      {data && data.length > 0 && (
        <div className="relative overflow-x-auto">
          <table className="w-full min-w-[560px] text-[13px]">
            <thead className="text-left text-[12px] text-muted-foreground">
              <Tr rule="bottom">
                <Th density="roomy-gap">Agent</Th>
                <Th density="roomy-gap">Its secrets</Th>
                <Th density="roomy-gap" srOnly>Actions</Th>
              </Tr>
            </thead>
            <tbody>
              {data.map((a) => (
                <Tr rule="bottom" top key={`${a.tree}:${a.slug}`} data-testid={`fleet-agent-${a.slug}`}>
                  <Td density="roomy-gap" nowrap>
                    <Link to={scopedPath(a.workspace, `/agents/${a.slug}`)} className="font-medium text-primary hover:underline">
                      {a.name || a.slug}
                    </Link>
                  </Td>
                  <Td density="roomy-gap" className="max-w-md">
                    <AgentSays a={a} />
                    {a.detail && <div className="mt-1 text-[12px] text-muted-foreground">{a.detail}</div>}
                  </Td>
                  <Td density="roomy-gap" align="right" nowrap>
                    {(a.status === 'waiting' || a.status === 'no_key') && a.can_give && a.key && (
                      <Button size="sm" disabled={busy !== null} onClick={() => void give(a)}
                              data-testid={`fleet-agent-give-${a.slug}`}>
                        {busy === a.slug ? 'Giving access…' : 'Give access'}
                      </Button>
                    )}
                  </Td>
                </Tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {giver.element}
      {failed && <p className="mt-2 text-[12px] text-destructive" data-testid="fleet-agents-error">{failed}</p>}
    </section>
  )
}

function AgentSays({ a }: { a: RunnerFleetAgentOut }): JSX.Element {
  if (a.status === 'ready') return <StatusBadge tone="success">Can open its secrets</StatusBadge>
  if (a.status === 'waiting') {
    return a.can_give
      ? <StatusBadge tone="warning">Waiting for you</StatusBadge>
      : <StatusBadge tone="info">Being passed on</StatusBadge>
  }
  // Its vault has no key yet: no keeper can pass one on until someone its secrets were
  // saved for sets it up (Give access makes the key first, then wraps it).
  if (a.status === 'no_key') {
    return a.can_give
      ? <StatusBadge tone="warning">No vault key yet: you can set it up</StatusBadge>
      : <StatusBadge tone="warning">No vault key yet</StatusBadge>
  }
  return <StatusBadge tone="warning">Needs a person in its vault to confirm</StatusBadge>
}
