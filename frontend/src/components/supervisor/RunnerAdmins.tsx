import { useMemo, type JSX } from 'react'
import { AdminsTable, type AdminsApi } from '@/components/people/AdminsTable'
import { grantRunnerAdmin, listRunnerAdmins, revokeRunnerAdmin } from '@/api/harness'

// Who may administer this box, and the form to say so.
//
// `GET/POST/DELETE /runners/{id}/admins` back this form, so adding an
// administrator never needs a curl with the owner's token. The grant exists so a
// box does not have a single human who can fix it (a signed-out cloud runner is
// the typical case).
//
// Two tiers, mirrored here rather than guessed at:
//   * LISTING is open to anyone who already administers the box. A non-admin gets
//     a 404 from the server, which this renders as "you can't see this", never as
//     "nobody administers it" — an empty list and a refused read must not look
//     the same.
//   * GRANTING and REVOKING stay with the OWNER (`can_manage`), so a grantee
//     cannot mint more grantees. The add row and Remove are simply absent
//     otherwise. The table is the shared AdminsTable.
export function RunnerAdmins({ runnerId, ...rest }: {
  runnerId: string
  /** The workspace this box belongs to: who may be granted is its members. */
  workspace?: string | null
  /** Is the viewer the owner — the only tier that may grant. */
  canManage: boolean
  ownerEmail?: string | null
}): JSX.Element {
  const api = useMemo<AdminsApi>(() => ({
    list: () => listRunnerAdmins(runnerId),
    grant: (email) => grantRunnerAdmin(runnerId, email),
    revoke: (userId) => revokeRunnerAdmin(runnerId, userId),
  }), [runnerId])
  return <AdminsTable {...rest} api={api} testId="runner-admin" words={WORDS} />
}

const WORDS = {
  owns: 'owns this runner',
  refused: 'Only someone who already administers this box can see its list.',
  nobody: 'Nobody but the owner. If they lose access to this box, nobody can re-authenticate it.',
  note: "An administrator can set this box's credentials, sign it back in, and send work to it — on a cloud runner, that is what lets someone move their own queued work here when their laptop is offline. They cannot add or remove administrators; only the owner can.",
}
