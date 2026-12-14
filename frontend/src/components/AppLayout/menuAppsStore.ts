/**
 * The workspace apps the person put in their account menu ("Add to my menu" on an app's header), kept for
 * the whole page like `appMenuStore`: loaded when the app bar first draws, refreshed each time the menu
 * opens, and replaced at once when they pin or unpin an app.
 */
import { useSyncExternalStore } from 'react'
import { listMenuApps, type MenuApp } from '@/api/workspaceApps'

let current: readonly MenuApp[] | null = null
let inflight: Promise<void> | null = null
const listeners = new Set<() => void>()

function subscribe(listener: () => void): () => void {
  listeners.add(listener)
  return () => listeners.delete(listener)
}

/** Replace the list, from an answer that already carries the whole menu (pin and unpin answer with it). */
export function setMenuApps(apps: readonly MenuApp[] | null): void {
  current = apps
  listeners.forEach((l) => l())
}

/** Load it again. Calls made while one is on its way share it. A failure keeps what was there. */
export function refreshMenuApps(): Promise<void> {
  inflight ??= Promise.resolve()
    .then(() => listMenuApps())
    .then(setMenuApps, () => undefined)
    .finally(() => { inflight = null })
  return inflight
}

export function useMenuApps(): readonly MenuApp[] | null {
  return useSyncExternalStore(subscribe, () => current)
}

export function resetMenuAppsForTests(): void {
  current = null
  inflight = null
}
