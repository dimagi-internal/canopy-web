/**
 * What a workspace role may do — the frontend mirror of
 * `apps/workspaces/permissions.py`, so a page shows a control only to someone
 * the server will let use it.
 *
 * The SERVER decides; this only avoids offering a button that 403s. Pages ask
 * by capability (`roleAllows(myRole, 'members.manage')`), never by comparing a
 * role string, for the same reason the backend does: adding `admin` between
 * editor and owner silently changed what every `role === 'owner'` meant.
 * `workspaceRoles.test.ts` pins this table to the backend's.
 */

export type WorkspaceRole = 'viewer' | 'editor' | 'admin' | 'owner' | 'superuser'

export const ROLE_RANK: Record<WorkspaceRole, number> = { viewer: 0, editor: 1, admin: 2, owner: 3, superuser: 4 }

/** Lowest-first, for role pickers. */
export const ROLES_ASCENDING: WorkspaceRole[] = ['viewer', 'editor', 'admin', 'owner', 'superuser']

export type Capability =
  | 'read'
  | 'content.write'
  | 'agent.work'
  | 'session.drive'
  | 'events.write'
  | 'logs.read'
  | 'members.manage'
  | 'integrations'
  | 'runners.route'
  | 'retention.manage'
  | 'admission.manage'
  | 'projects.decide'
  | 'brain.manage'
  | 'learning.read'
  | 'sessions.operate'
  | 'own'
  | 'control'

export const MINIMUM_ROLE: Record<Capability, WorkspaceRole> = {
  read: 'viewer',
  'content.write': 'editor',
  'agent.work': 'editor',
  'session.drive': 'editor',
  'events.write': 'editor',
  'logs.read': 'admin',
  'members.manage': 'admin',
  integrations: 'admin',
  'runners.route': 'admin',
  'retention.manage': 'admin',
  'admission.manage': 'admin',
  'projects.decide': 'admin',
  'brain.manage': 'admin',
  'learning.read': 'admin',
  'sessions.operate': 'admin',
  own: 'owner',
  control: 'owner',
}

function rank(role: string | null | undefined): number {
  return role && role in ROLE_RANK ? ROLE_RANK[role as WorkspaceRole] : -1
}

export function roleAllows(role: string | null | undefined, capability: Capability): boolean {
  return rank(role) >= ROLE_RANK[MINIMUM_ROLE[capability]]
}

/**
 * The capability that marks someone who RUNS canopy in a workspace (admin and
 * up), as opposed to someone who works in it. Operator scaffolding — runner
 * names, fleet failure counts, approval-mode columns, an agent's triggers and
 * settings — is shown by this, so a member's everyday screens carry their work
 * and not the machinery under it. It is the same cut the
 * nav already makes for Runners and Health.
 */
export const OPERATOR_CAPABILITY: Capability = 'logs.read'

/** Does `role` run canopy here (see OPERATOR_CAPABILITY)? */
export function operates(role: string | null | undefined): boolean {
  return roleAllows(role, OPERATOR_CAPABILITY)
}

/**
 * May `actor` change a member holding `target` (to `next`), or invite at
 * `next`? An owner or a superuser may do anything; anyone else with members.manage acts
 * strictly below themselves and grants only roles below themselves.
 */
export function mayManageMember(
  actor: string | null | undefined,
  target: string | null,
  next: string | null = null,
): boolean {
  if (actor === 'owner' || actor === 'superuser') return true
  if (!roleAllows(actor, 'members.manage')) return false
  const mine = rank(actor)
  if (target !== null && rank(target) >= mine) return false
  if (next !== null && rank(next) >= mine) return false
  return true
}

/** An app member: in one or more of a workspace's apps, not the workspace
 *  (docs/architecture/access.md § App members). The API says `app_member`; `guest` is its old name. */
export function isAppMember(role: string | null | undefined): boolean {
  return role === 'app_member' || role === 'guest'
}

/** A workspace role as people read it: "App member" for an app member, else the role itself. */
export function memberRoleWord(role: string | null | undefined): string {
  return isAppMember(role) ? 'App member' : (role ?? '')
}

/** The roles `actor` may hand out, lowest first. */
export function grantableRoles(actor: string | null | undefined): WorkspaceRole[] {
  return ROLES_ASCENDING.filter((r) => mayManageMember(actor, null, r))
}
