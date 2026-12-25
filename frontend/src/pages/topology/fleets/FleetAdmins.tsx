import { useMemo, type JSX } from 'react'

import { grantFleetAdmin, listFleetAdmins, revokeFleetAdmin, type RunnerFleetOut } from '@/api/runnerFleets'
import { AdminsTable, type AdminsApi } from '@/components/people/AdminsTable'

const WORDS = {
  owns: 'owns this fleet',
  refused: 'Only its owner and its admins can see this list.',
  nobody: 'Nobody but the owner.',
  note: 'An admin, a person or an agent, sees the machines, why each was added or removed, which organisations share '
    + 'them and who started each session, can replace a machine, and can check whether the agents they administer '
    + 'are ready to run on one. They cannot read a session through this, or '
    + 'change how many machines there are, credentials, approvals or this list.',
}

/** Who else may look after the fleet. The grant is on the fleet, so it outlasts its machines. */
export function FleetAdmins({ fleet }: { fleet: RunnerFleetOut }): JSX.Element {
  const id = fleet.id
  const api = useMemo<AdminsApi>(() => ({
    list: () => listFleetAdmins(id),
    grant: (email) => grantFleetAdmin(id, email),
    revoke: (userId) => revokeFleetAdmin(id, userId),
  }), [id])
  return (
    <section id="admins">
      <h3 className="mb-2 text-[15px] font-semibold text-foreground">Admins</h3>
      <AdminsTable api={api} words={WORDS} testId="fleet-admin" workspace={fleet.workspace}
                   canManage={!!fleet.can_manage} ownerEmail={fleet.owner_email} />
    </section>
  )
}
