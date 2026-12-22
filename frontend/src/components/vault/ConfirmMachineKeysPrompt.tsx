import type { JSX } from 'react'
import { Link } from 'react-router-dom'
import { Button } from 'canopy-ui/ui'
import type { MachineKey } from '@/aws/sealedSession'
import { scopedPath } from '@/lib/scopedLinks'
import { fingerprint } from '@/vault/zk'

const day = (iso: string) => new Date(iso).toLocaleDateString([], { month: 'long', day: 'numeric', year: 'numeric' })

/** Whose key it is, in words the approver knows: the fleet they approved, else the machines. Which machine
 *  the agent is on right now does not matter (a fleet's machines share the key), so it says so. */
function Where({ k, agent }: { k: MachineKey; agent: string }): JSX.Element {
  if (!k.fleet) return <>{agent} runs on {k.machines.join(', ') || 'a machine canopy-web did not name'}.</>
  const { id, name, workspace, rsa_approved_by: by, rsa_approved_at: at } = k.fleet
  return (
    <>
      {agent} runs on the fleet{' '}
      <Link className="text-primary hover:underline" to={scopedPath(workspace, `/settings/topology/fleets/${id}`)}>{name}</Link>.
      Its machines share one key, so it does not matter which of them {agent} is on now.
      {by && at ? ` canopy-web's record: ${by} approved this key on ${day(at)}.` : ''}
    </>
  )
}

/**
 * "Is this the key of the machines <agent> runs on?" — machines you already trust by their older key, whose
 * RSA-4096 key nobody you trust has vouched for. canopy-web names the key and the fleet, so what settles it
 * is the fingerprint, checked against the machine or its fleet. Confirming hands back the kids; the caller
 * seals to them and stores your endorsement, so it is asked once per agent.
 */
export function ConfirmMachineKeysPrompt({ keys, agent, busy, onConfirm }: {
  keys: MachineKey[]
  agent: string
  busy?: boolean
  onConfirm: (kids: string[]) => void
}): JSX.Element {
  return (
    <div className="rounded-md border border-warning bg-warning/10 p-3 text-[13px]" data-testid="confirm-machine-keys">
      <p className="font-medium text-foreground">Confirm the new key of the machines {agent} runs on</p>
      <p className="mt-0.5 text-[12px] text-muted-foreground">
        You already trust these machines by their older key. They now also have an RSA-4096 key, and {agent}&rsquo;s
        AWS keys will be locked to it. You are asked once for {agent}.
      </p>
      <ul className="mt-2 space-y-2">
        {keys.map((k) => (
          <li key={k.kid} className="text-[12px] text-muted-foreground">
            <span className="block"><Where k={k} agent={agent} /></span>
            <span className="mt-1 block break-all font-mono text-foreground">{fingerprint(k.kid)}</span>
            <span className="block">
              To check it without taking canopy-web&rsquo;s word, compare it with the RSA fingerprint{' '}
              {k.fleet ? <><code>fleet.sh keys --name {k.fleet.name}</code> prints from AWS.</>
                : <><code>canopy vault device</code> prints on the machine.</>}
            </span>
          </li>
        ))}
      </ul>
      <Button className="mt-2" variant="outline" disabled={busy} data-testid="confirm-machine-keys-accept"
              onClick={() => onConfirm(keys.map((k) => k.kid))}>
        Confirm this key and continue
      </Button>
    </div>
  )
}
