import type { JSX } from 'react'
import { Button } from 'canopy-ui/ui'
import type { MachineKey } from '@/aws/sealedSession'
import { fingerprint } from '@/vault/zk'

/**
 * "Is this the RSA key of <whose> machines?" — machines you already trust by their older key, whose
 * RSA-4096 key nobody you trust has vouched for. canopy-web names the key, so the fingerprint is
 * checked against the machine or its fleet. Confirming hands back the kids; the caller seals to them
 * and stores your endorsement, so it is asked once per agent.
 */
export function ConfirmMachineKeysPrompt({ keys, whose, busy, onConfirm }: {
  keys: MachineKey[]
  whose: string
  busy?: boolean
  onConfirm: (kids: string[]) => void
}): JSX.Element {
  return (
    <div className="rounded-md border border-warning bg-warning/10 p-3 text-[13px]" data-testid="confirm-machine-keys">
      <p className="font-medium text-foreground">Is this the RSA key of {whose} machines?</p>
      <p className="mt-0.5 text-[12px] text-muted-foreground">
        You trust these machines, but nobody you trust has confirmed their RSA-4096 key yet. Check the fingerprint
        against the one <code>fleet.sh</code> printed for the fleet, or <code>canopy vault device</code> on a machine.
        You are asked once for this agent.
      </p>
      <ul className="mt-2 space-y-1">
        {keys.map((k) => (
          <li key={k.kid} className="text-[12px]">
            <span className="break-all font-mono">{fingerprint(k.kid)}</span>
            <span className="block text-muted-foreground">{k.machines.join(', ')}</span>
          </li>
        ))}
      </ul>
      <Button className="mt-2" variant="outline" disabled={busy} data-testid="confirm-machine-keys-accept"
              onClick={() => onConfirm(keys.map((k) => k.kid))}>
        I checked: confirm and continue
      </Button>
    </div>
  )
}
