/**
 * The account menu: the menu behind a person's picture, one ordered list of what apps offer, every entry treated
 * alike (`docs/architecture/account-menu.md`). Every call is the person's own; every change answers with the menu.
 */
import { apiV2 } from './client.v2'
import type { components } from './generated'
import { unwrap } from './problem'

export type AccountMenu = components['schemas']['AccountMenuOut']
export type AccountMenuEntry = components['schemas']['AccountMenuEntryOut']
export type MenuChild = components['schemas']['MenuChildOut']
export type MenuAvailable = components['schemas']['MenuAvailableOut']
export type MenuEntryChildren = components['schemas']['MenuEntryChildrenOut']

export async function getAccountMenu(): Promise<AccountMenu> {
  return unwrap(await apiV2.GET('/api/account-menu/'), 'Failed to load your menu') as AccountMenu
}

/** Everything you can have in your menu, each saying whether it is there now. */
export async function listMenuAvailable(): Promise<MenuAvailable[]> {
  return Array.from(unwrap(await apiV2.GET('/api/account-menu/available/'), 'Failed to load what you can add')) as MenuAvailable[]
}

/** Keep the menu in this order (entry ids, first to last). */
export async function setAccountMenuOrder(ids: string[]): Promise<AccountMenu> {
  return unwrap(await apiV2.PUT('/api/account-menu/order', { body: { ids } }), 'Failed to arrange your menu') as AccountMenu
}

export async function putInMenu(id: string): Promise<AccountMenu> {
  const res = await apiV2.PUT('/api/account-menu/entries/{entry_id}', { params: { path: { entry_id: id } } })
  return unwrap(res, 'Failed to add it to your menu') as AccountMenu
}

export async function takeOutOfMenu(id: string): Promise<AccountMenu> {
  const res = await apiV2.DELETE('/api/account-menu/entries/{entry_id}', { params: { path: { entry_id: id } } })
  return unwrap(res, 'Failed to take it out of your menu') as AccountMenu
}

/** Every item an entry offers under it (an app's pages, an assistant's agents), each saying whether you keep it. */
export async function getEntryChildren(id: string): Promise<MenuEntryChildren> {
  const res = await apiV2.GET('/api/account-menu/entries/{entry_id}/children', { params: { path: { entry_id: id } } })
  return unwrap(res, 'Failed to load what it offers') as MenuEntryChildren
}

/** The items to keep under an entry, in order; null keeps everything it offers. */
export async function setEntryChildren(id: string, ids: string[] | null): Promise<AccountMenu> {
  const res = await apiV2.PUT('/api/account-menu/entries/{entry_id}/children', {
    params: { path: { entry_id: id } }, body: { ids },
  })
  return unwrap(res, 'Failed to save what shows under it') as AccountMenu
}

/** The id the menu gives a workspace app. */
export function workspaceAppEntryId(workspace: string, key: string): string {
  return `workspace:${workspace}:${key}`
}

export function inMenu(menu: AccountMenu | null, id: string): boolean {
  return !!menu?.items.some((e) => e.id === id)
}
