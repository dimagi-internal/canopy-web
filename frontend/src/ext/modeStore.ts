/**
 * The person's mode for one app in the extension's panel: `server` until they choose, then what they chose,
 * kept on canopy-web as their `gmail_mode` choice (`connections/choices.ts`; Settings → Connections, "Your apps
 * on this computer"), so the panel and a canopy tab agree. A page's `canopy.mode.set` (from a click) and the
 * Settings section both write it; every page of the app hears the change
 * (docs/architecture/local-and-server-modes.md).
 */
import { ChoicesStore, DEFAULT_MODE, appRef, myChoices } from '@/connections/choices'
import type { Mode } from '@/dynamicViews/protocol'

export { DEFAULT_MODE }

export class ModeStore {
  private ref: string
  private choices: ChoicesStore

  /** `choices` null: kept on this page only (a test). */
  constructor(workspace: string, appKey: string, choices: ChoicesStore | null = myChoices) {
    this.ref = appRef(workspace, appKey)
    this.choices = choices ?? new ChoicesStore(null)
    void this.choices.ready()
  }

  get(): Mode {
    return this.choices.modeFor(this.ref)
  }

  set(mode: Mode): void {
    if (mode !== 'local' && mode !== 'server') throw new Error('A mode is "local" or "server".')
    if (mode === this.get()) return
    // Shown at once; put back (and heard again) if canopy-web refuses it.
    this.choices.setGmailMode(this.ref, mode).catch(() => undefined)
  }

  /** Hears this app's mode change, whoever changed it (this page, Settings, the first read). */
  subscribe(listener: (mode: Mode) => void): () => void {
    let last = this.get()
    return this.choices.subscribe(() => {
      const now = this.get()
      if (now === last) return
      last = now
      listener(now)
    })
  }
}
