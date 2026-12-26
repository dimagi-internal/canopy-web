/**
 * What a drawn page's own error is, as two facts canopy counts (`apps/workspace_apps/page_health.py`): its type and
 * the line of the page's code it came from. Never its message or stack, which can hold what a person wrote.
 */

/** Lines `new Function` and `compile` put around the app's shared code and before the page's: two for the
 *  function's head, "use strict", and the opening line of each of the two scopes. */
const AROUND = 5
let before = AROUND + 1
/** Told by `compile` for each page: the page's own lines start after the app's shared code. */
export function pageStartsAfter(shared: string): void {
  before = AROUND + shared.split('\n').length
}
/** The name the compiled code goes by in a stack (`compile`'s sourceURL). */
export const VIEW_FILE = 'canopy-view.js'
const IN_VIEW = /canopy-view\.js:(\d+)/
const EVERY = /canopy-view\.js:(\d+)/g
/** Code that runs in the frame without being the page's: a browser extension's. */
const EXTENSION = /\b[a-z-]+-extension:\/\//

export interface Fault { error: string; line: number }

const stackOf = (e: unknown): string => {
  const stack = (e as { stack?: unknown } | null)?.stack
  return typeof stack === 'string' ? stack : ''
}

export function faultOf(e: unknown): Fault {
  const named = (e as { name?: unknown } | null)?.name
  // The first frame in the page's own code: an error inside the shared code is counted at the line that called it,
  // and at no line when none did.
  const at = [...stackOf(e).matchAll(EVERY)].map((m) => Number(m[1]) - before).find((n) => n > 0)
  const parsed = (e as { loc?: { line?: unknown } } | null)?.loc?.line  // a syntax error, found before the code ran
  const line = at ?? (typeof parsed === 'number' ? parsed : 0)
  return { error: typeof named === 'string' && named ? named : 'Error', line: Math.max(0, line) }
}

/** An uncaught error is the page's when its stack goes through the page's code. */
export const isPages = (e: unknown): boolean => IN_VIEW.test(stackOf(e))
/** A rejection may have no stack at all, or one from canopy's own calls (a refused read): only an extension's is not. */
export const isPagesRejection = (e: unknown): boolean => !EXTENSION.test(stackOf(e))
