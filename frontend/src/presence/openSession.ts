import { useSyncExternalStore } from 'react'

/**
 * The session open in the chat, as the workspace-scoped address the presence
 * rules read. `/ide/:id` names no workspace, and only the loaded session knows
 * it, so ChatPage says it here and the header's badge reads it.
 */
let openPath: string | null = null
const listeners = new Set<() => void>()

export function setOpenSessionPath(next: string | null) {
  openPath = next
  for (const l of listeners) l()
}

function subscribe(l: () => void) {
  listeners.add(l)
  return () => listeners.delete(l)
}

export function useOpenSessionPath(): string | null {
  return useSyncExternalStore(subscribe, () => openPath, () => null)
}
