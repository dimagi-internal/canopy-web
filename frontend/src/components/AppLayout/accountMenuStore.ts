/**
 * The account menu (`@/api/accountMenu`), kept for the whole page. It loads when the app bar first draws and
 * refreshes each time the menu opens, so opening the menu shows it at once; a change answers with the whole menu,
 * which replaces it here (`setAccountMenu`).
 */
import { useSyncExternalStore } from 'react'
import { getAccountMenu, type AccountMenu } from '@/api/accountMenu'

let current: AccountMenu | null = null
let inflight: Promise<void> | null = null
const listeners = new Set<() => void>()

function subscribe(listener: () => void): () => void {
  listeners.add(listener)
  return () => listeners.delete(listener)
}

/** Replace what the menu shows, from an answer that already carries the whole menu. */
export function setAccountMenu(menu: AccountMenu | null): void {
  current = menu
  listeners.forEach((l) => l())
}

/** Load it again. Calls made while one is on its way share it. A failure keeps what was there. */
export function refreshAccountMenu(): Promise<void> {
  inflight ??= Promise.resolve()
    .then(() => getAccountMenu())
    .then(setAccountMenu, () => undefined)
    .finally(() => { inflight = null })
  return inflight
}

export function useAccountMenu(): AccountMenu | null {
  return useSyncExternalStore(subscribe, () => current)
}

export function resetAccountMenuForTests(): void {
  current = null
  inflight = null
}
