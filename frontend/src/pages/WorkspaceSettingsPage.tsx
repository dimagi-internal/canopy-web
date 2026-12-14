import type { JSX } from 'react'
import { Link, Outlet, useLocation, useParams } from 'react-router-dom'
import { ObjectPage } from '@/components/objectPage/ObjectPage'
import { useWorkspace } from '@/workspace/WorkspaceProvider'
import { scopedPath } from '@/lib/scopedLinks'
import { roleAllows, type Capability } from '@/lib/workspaceRoles'

/**
 * One settings surface per workspace.
 *
 * Members, Slack, inbound email and host sites were four sibling
 * top-level routes with no home tying them together — so "where do I change
 * something about this workspace" had four answers, three of them in the nav
 * and one (host sites) in no menu at all. They are one thing: how this
 * workspace is configured.
 *
 * They are SECTIONS BEHIND TABS rather than stacked onto one scrolling page,
 * for two reasons. Each fetches its own data (members + invites, the Slack
 * config, the push config + mailboxes + agents, the app list + agents), so
 * stacking them would make every visit pay for all four. And the Slack section
 * holds actions that change the Slack app itself (connecting or reinstalling
 * it, managing its slash commands), which belong on a section you navigated to
 * deliberately, not halfway down a long page you were scrolling through for
 * something else. (Declaring the Slack app an agent is an owner-only API route,
 * POST /api/slack/{workspace}/declare-agent, with no button on this page.)
 *
 * Each section keeps its own heading: the tab says where you are, the heading
 * says what the section is (and carries its count, where it has one).
 */
export interface SettingsSection {
  /** Path segment under /w/:workspace/settings. */
  segment: string
  label: string
  /** Shown only to someone holding this capability (the page gates itself too):
   *  either the server refuses the section's data below it, or the section is
   *  configuration only an admin changes, so below it the tab would be a page of
   *  disabled controls. A tab is offered to the people who can use it. */
  capability?: Capability
  /** What CHANGING anything here takes. Someone who can open the tab but not
   *  hold this gets a "View only" chip, so twelve read-only tabs no longer look
   *  exactly like twelve editable ones. Mirrors the
   *  section's write routes; the server is still the gate. */
  edit: Capability
  /** Not offered in a TEAM, where it has no meaning: a team takes nobody from outside the
   *  organisation, holds no team, and its agents' roles come from the workspace above. */
  notInTeam?: boolean
}

/** The tab row, in the order it renders. `members` is also the index target —
 *  it is the section every workspace has something to say about. */
export const SETTINGS_SECTIONS: SettingsSection[] = [
  { segment: 'members', label: 'Members', edit: 'members.manage' },
  { segment: 'teams', label: 'Teams', edit: 'members.manage', notInTeam: true },
  // The list itself is members.manage (apps/workspaces/api.py, access requests).
  { segment: 'access-requests', label: 'Access requests', capability: 'members.manage', edit: 'members.manage', notInTeam: true },
  // Members and Tasks are the two an editor uses: who is here, and the task statuses
  // and labels (an editor changes those). The rest is an admin's configuration.
  { segment: 'slack', label: 'Slack', capability: 'integrations', edit: 'integrations' },
  { segment: 'inbound', label: 'Inbound email', capability: 'integrations', edit: 'integrations' },
  { segment: 'email', label: 'Email', capability: 'integrations', edit: 'integrations' },
  // Reading host sites is integrations; changing one is the owner's (host_sites_api.py).
  { segment: 'host-sites', label: 'Host sites', capability: 'integrations', edit: 'own' },
  { segment: 'connections', label: 'Connectors', capability: 'integrations', edit: 'integrations' },
  // Anyone may list the vaults, but only an admin has anything to do here; making
  // one is the owner's (api_vaults.py).
  { segment: 'secrets', label: 'Secrets', capability: 'integrations', edit: 'own' },
  { segment: 'tasks', label: 'Tasks', edit: 'agent.work' },
  { segment: 'retention', label: 'Retention', capability: 'retention.manage', edit: 'retention.manage' },
  { segment: 'admission-rules', label: 'Admission rules', capability: 'admission.manage', edit: 'admission.manage' },
  { segment: 'roles', label: 'Agent roles', capability: 'members.manage', edit: 'members.manage', notInTeam: true },
  // The map and its tables read the workspace's logs (api_workspace_routing.py).
  { segment: 'topology', label: 'Topology', capability: 'logs.read', edit: 'runners.route' },
]

/** "Editor" → "an Editor": the role as the chip says it. */
function roleName(role: string): string {
  const name = role.charAt(0).toUpperCase() + role.slice(1)
  return `${/^[AEIOU]/.test(name) ? 'an' : 'a'} ${name}`
}

export function WorkspaceSettingsPage(): JSX.Element {
  const { workspace: slug = '' } = useParams()
  const { workspaces } = useWorkspace()
  const here = workspaces.find((w) => w.slug === slug)
  const name = here?.display_name
  const isTeam = here?.kind === 'team'
  const above = isTeam ? workspaces.find((w) => w.slug === here?.parent) : undefined
  const sections = SETTINGS_SECTIONS.filter((s) => !(isTeam && s.notInTeam) && (!s.capability || roleAllows(here?.role, s.capability)))
  const { pathname } = useLocation()
  const open = SETTINGS_SECTIONS.find((s) => new RegExp(`/settings/${s.segment}(/|$)`).test(pathname))
  const viewOnly = !!here?.role && !!open && !roleAllows(here.role, open.edit)

  return (
    <ObjectPage
      title="Settings"
      context={name}
      wide
      tabsLabel={isTeam ? 'Team settings' : 'Workspace settings'}
      status={viewOnly && here?.role ? (
        <span data-testid="settings-view-only"
          title="You can see this section but not change it. An admin or owner can."
          className="rounded border border-border bg-muted px-1.5 py-0.5 text-[11px] text-muted-foreground">
          View only: you&rsquo;re {roleName(here.role)}
        </span>
      ) : null}
      tabs={sections.map((s) => ({ to: s.segment, label: s.label }))}
      subtitle={isTeam ? <>
        A team{above ? <> in <Link to={scopedPath(above.slug, '/settings/teams')} className="text-primary hover:underline">{above.display_name}</Link></> : null}.
        Only the people and agents on the Members list can see it.
      </> : <>
        How this workspace is configured — who is in it, and how work reaches it. Your own
        account settings (AI backend, tokens, theme) live in{' '}
        <Link to="/settings" className="text-primary hover:underline">your settings</Link>.
      </>}
    >
      <Outlet />
    </ObjectPage>
  )
}
