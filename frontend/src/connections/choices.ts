/**
 * The person's choices about how their apps reach outside systems (Settings → Connections, "Your apps on this
 * computer"; `apps/connections/choices.py`), as this page knows them. One copy per page (`myChoices`): the
 * Settings section, the panel's mode label, `ModeStore` and (for the sign-in path) the credential source all
 * read and write through it, so nothing else on the page keeps its own.
 *
 * Kept on canopy-web, not in `localStorage`: the extension's panel frame and a canopy tab don't share
 * `localStorage`, and both must see the same choice.
 *
 * Until the first read answers, the defaults stand (`canopy_web`, every app `server`). A change shows at once
 * and is put back if the server refuses it. A page that can't reach the server keeps the defaults.
 *
 * Free of React; the network is passed in (choices.test.ts).
 */
import { getConnectionChoices, setConnectionChoices } from '@/api/connections'
import type { Mode } from '@/dynamicViews/protocol'

export type SigninPath = 'extension' | 'canopy_web'

/** A provider a person may sign in to in the browser. `must_be` / `switch_account`: when the browser signs it in with
 * the browser's own account (Google: the Chrome profile's), the address it must be (theirs) and how to change it. */
export interface BrowserSigninChoice {
  provider: string
  title: string
  must_be?: string | null
  switch_account?: string
}

export interface Choices {
  signin_path: SigninPath
  /** Only apps whose mode was chosen, keyed `<workspace>/<app key>`; any other is `DEFAULT_MODE`. */
  gmail_mode: Readonly<Record<string, Mode>>
  /** The extension ids this canopy talks to (server configuration, not a choice): how a canopy tab reaches the
   * extension (`ext/extensionClient.ts`). */
  extension_ids?: readonly string[]
  /** The providers canopy-web lets a person sign in to in the browser (its registry's `browser_signin`), with
   * their titles: server configuration, not a choice. */
  browser_signins?: readonly BrowserSigninChoice[]
}

export interface ChoicesPatch {
  signin_path?: SigninPath
  gmail_mode?: Record<string, Mode | null>
}

export interface ChoicesBackend {
  load(): Promise<Choices>
  save(patch: ChoicesPatch): Promise<Choices>
}

export const DEFAULT_MODE: Mode = 'server'
export const DEFAULTS: Choices = { signin_path: 'canopy_web', gmail_mode: {} }

export function appRef(workspace: string, appKey: string): string {
  return `${workspace}/${appKey}`
}

export class ChoicesStore {
  private now: Choices = DEFAULTS
  private loading: Promise<Choices> | null = null
  private listeners = new Set<(c: Choices) => void>()
  private backend: ChoicesBackend | null

  /** No backend: kept on this page only (a test, a preview). */
  constructor(backend: ChoicesBackend | null) {
    this.backend = backend
  }

  /** What is known now, without waiting: the defaults until the first read answers. */
  snapshot(): Choices {
    return this.now
  }

  /**
   * The person's choices as they stand now, once canopy-web's answer is in: read once per page (`refresh` reads
   * again). Always the CURRENT value, not the first read's: a change made on this page since (the panel's
   * Sign-ins, a page's `canopy.mode.set`) shows in every later call.
   */
  ready(): Promise<Choices> {
    if (!this.loading) this.loading = this.read()
    return this.loading.then(() => this.now)
  }

  /** Read again (the panel regains focus after the person changed Settings in a tab). */
  refresh(): Promise<Choices> {
    this.loading = this.read()
    return this.loading.then(() => this.now)
  }

  modeFor(ref: string): Mode {
    return this.now.gmail_mode[ref] ?? DEFAULT_MODE
  }

  setGmailMode(ref: string, mode: Mode): Promise<Choices> {
    const gmail_mode = { ...this.now.gmail_mode }
    if (mode === DEFAULT_MODE) delete gmail_mode[ref]
    else gmail_mode[ref] = mode
    return this.change({ ...this.now, gmail_mode }, { gmail_mode: { [ref]: mode === DEFAULT_MODE ? null : mode } })
  }

  setSigninPath(signin_path: SigninPath): Promise<Choices> {
    return this.change({ ...this.now, signin_path }, { signin_path })
  }

  subscribe(listener: (c: Choices) => void): () => void {
    this.listeners.add(listener)
    return () => this.listeners.delete(listener)
  }

  private read(): Promise<Choices> {
    if (!this.backend) return Promise.resolve(this.now)
    return this.backend.load().then(
      (c) => {
        this.show(c)
        return c
      },
      () => this.now, // can't reach canopy-web: the defaults (or what is shown) stand
    )
  }

  /** Show `next` at once; keep the server's answer, or put back what was there if it refuses. */
  private change(next: Choices, patch: ChoicesPatch): Promise<Choices> {
    const before = this.now
    this.show(next)
    if (!this.backend) return Promise.resolve(next)
    return this.backend.save(patch).then(
      (saved) => {
        this.show(saved)
        return saved
      },
      (e) => {
        if (this.now === next) this.show(before)
        throw e
      },
    )
  }

  private show(c: Choices) {
    if (sameChoices(c, this.now)) return
    this.now = c
    this.listeners.forEach((l) => l(c))
  }
}

function sameChoices(a: Choices, b: Choices): boolean {
  const ka = Object.keys(a.gmail_mode)
  return a.signin_path === b.signin_path && (a.extension_ids ?? []).join() === (b.extension_ids ?? []).join()
    && ka.length === Object.keys(b.gmail_mode).length
    && ka.every((k) => a.gmail_mode[k] === b.gmail_mode[k])
}

/** canopy-web's routes. */
const apiBackend: ChoicesBackend = {
  load: () => getConnectionChoices() as Promise<Choices>,
  save: (patch) => setConnectionChoices(patch) as Promise<Choices>,
}

/** This page's one copy. */
export const myChoices = new ChoicesStore(apiBackend)
