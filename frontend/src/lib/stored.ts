/** A small choice kept in this browser. Storage is a convenience: a private window simply forgets. No key keeps nothing. */
export function readStored(key: string | undefined): string | null {
  if (!key) return null
  try {
    return window.localStorage.getItem(key)
  } catch {
    return null
  }
}

export function writeStored(key: string | undefined, value: string): void {
  if (!key) return
  try {
    window.localStorage.setItem(key, value)
  } catch {
    // Forgotten, as above.
  }
}
