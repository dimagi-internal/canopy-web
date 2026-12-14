/**
 * The account menu: the menu behind a person's picture, one list every kind of app adds to
 * (`docs/architecture/account-menu.md`). Every call is the person's own.
 */
import { apiV2 } from './client.v2'
import type { components } from './generated'
import { unwrap } from './problem'

export type AccountMenu = components['schemas']['AccountMenuOut']
export type AccountMenuEntry = components['schemas']['AccountMenuEntryOut']
export type MenuAgent = components['schemas']['MenuAgentOut']
export type AddableApp = components['schemas']['AddableAppOut']

export async function getAccountMenu(): Promise<AccountMenu> {
  return unwrap(await apiV2.GET('/api/account-menu/'), 'Failed to load your menu') as AccountMenu
}

/** Keep the menu in this order (entry ids, first to last); answers with the menu. */
export async function setAccountMenuOrder(ids: string[]): Promise<AccountMenu> {
  return unwrap(await apiV2.PUT('/api/account-menu/order', { body: { ids } }), 'Failed to arrange your menu') as AccountMenu
}

/** Every workspace app you can open, in every workspace you are in, and whether it is in your menu. */
export async function listAddableApps(): Promise<AddableApp[]> {
  return Array.from(unwrap(await apiV2.GET('/api/account-menu/workspace-apps/'), 'Failed to load the apps you can add')) as AddableApp[]
}

export async function addAppToMenu(workspace: string, key: string): Promise<AccountMenu> {
  const res = await apiV2.PUT('/api/account-menu/workspace-apps/{workspace}/{key}', { params: { path: { workspace, key } } })
  return unwrap(res, 'Failed to add the app to your menu') as AccountMenu
}

export async function removeAppFromMenu(workspace: string, key: string): Promise<AccountMenu> {
  const res = await apiV2.DELETE('/api/account-menu/workspace-apps/{workspace}/{key}', { params: { path: { workspace, key } } })
  return unwrap(res, 'Failed to take the app out of your menu') as AccountMenu
}

/** Every agent you may use, to choose which ones an agent item lists. */
export async function getMenuAgents(): Promise<MenuAgent[]> {
  return (unwrap(await apiV2.GET('/api/account-menu/agents/'), 'Failed to load your agents') as { agents: MenuAgent[] }).agents
}

/** Which agents a local app's item lists, in order; an empty list goes back to all of them. */
export async function setMenuAgents(entry: AccountMenuEntry, agents: { workspace: string; slug: string }[]): Promise<AccountMenu> {
  const res = await apiV2.PUT('/api/account-menu/local/{app}/{item}/agents', {
    params: { path: { app: entry.local_app, item: entry.local_item } },
    body: { agents },
  })
  return unwrap(res, 'Failed to save your agents') as AccountMenu
}

/** Where an entry goes: its page, with the agent it was opened for when it asks for one. */
export function menuEntryHref(entry: AccountMenuEntry, agent?: MenuAgent): string {
  if (!agent) return entry.path
  const q = new URLSearchParams({ agent: agent.slug, workspace: agent.workspace })
  return `${entry.path}?${q.toString()}`
}

/** The id the menu gives a workspace app. */
export function workspaceAppEntryId(workspace: string, key: string): string {
  return `workspace:${workspace}:${key}`
}

/** Is this workspace app in the menu? */
export function inMenu(menu: AccountMenu | null, workspace: string, key: string): boolean {
  const id = workspaceAppEntryId(workspace, key)
  return !!menu?.items.some((e) => e.id === id)
}
