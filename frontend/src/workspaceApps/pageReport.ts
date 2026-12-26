/**
 * Counts for the app's settings screen (`apps/workspace_apps/page_health.py`): this page was opened, and an error
 * stopped it. The page is sandboxed code reporting on itself, so only what is on `TYPES` and a plain number leave the
 * browser, each error once per opening, and for an app with encrypted collections no number either.
 */
import { reportAppPage } from '@/api/workspaceApps'

/** The same list is in `page_health.TYPES`. */
export const TYPES = [
  'Error', 'TypeError', 'ReferenceError', 'RangeError', 'SyntaxError', 'URIError', 'EvalError', 'AggregateError',
  'AbortError', 'DataCloneError', 'InvalidStateError', 'NetworkError', 'NotAllowedError', 'NotFoundError',
  'NotSupportedError', 'QuotaExceededError', 'SecurityError', 'TimeoutError',
]
/** Different errors counted in one opening of a page. */
const MOST = 5

export interface Opening { workspace: string; app: string; page: string; version?: number; isPublic: boolean; encrypted: boolean }

/** Count the opening now; answers what to call with each error the page reports. */
export function openingOf(o: Opening, send: typeof reportAppPage = reportAppPage): (error: unknown, line: unknown) => void {
  const about = { page: o.page, version: o.version ?? null }
  const seen = new Set<string>()
  void send(o.workspace, o.app, o.isPublic, { ...about, opened: true, error: '', line: 0 })
  return (error, line) => {
    const type = typeof error === 'string' && TYPES.includes(error) ? error : 'Error'
    const at = !o.encrypted && typeof line === 'number' && Number.isInteger(line) && line > 0 && line <= 1_000_000 ? line : 0
    const key = `${type}:${at}`
    if (seen.has(key) || seen.size >= MOST) return
    seen.add(key)
    void send(o.workspace, o.app, o.isPublic, { ...about, opened: false, error: type, line: at })
  }
}
