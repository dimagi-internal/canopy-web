/**
 * `canopy.host.emit(name, payload)`: an app page tells the site that frames it (`/embed/app`) one of the
 * host events its app declares (`host_events`). Checked HERE, by the canopy page, never by the frame:
 * a host must be framing the page, the name must be declared, the call must come from a click on the
 * page (as a write does), and the payload must be plain JSON of at most `MAX_HOST_PAYLOAD_BYTES`.
 * Design: docs/architecture/embedding-app-pages.md.
 */
import { NEEDS_CLICK } from './connectionCalls'
import { NO_HOST } from './protocol'

/** The most a payload may be, as UTF-8 JSON: 1 MiB. */
export const MAX_HOST_PAYLOAD_BYTES = 1024 * 1024

/** What the canopy page drawing an app page framed on a host site offers it (`EmbedAppPage`). */
export interface AppHost {
  /** The names the app declares (`host_events[].name`). */
  events: readonly string[]
  /** Forward one checked event to the site. */
  emit(name: string, payload: unknown): void
}

/** The payload to forward, or the sentence a refusal rejects with. */
export function checkHostEmit(
  host: AppHost | undefined,
  name: unknown,
  payload: unknown,
  clicked: boolean,
): { name: string; payload: unknown } | string {
  if (!host) return NO_HOST
  if (typeof name !== 'string' || !host.events.includes(name)) {
    return `This app declares no host event "${String(name)}" (its manifest's host_events lists what a page may send).`
  }
  if (!clicked) return NEEDS_CLICK
  let text: string | undefined
  try {
    text = JSON.stringify(payload === undefined ? null : payload)
  } catch {
    return 'A host event\'s payload must be plain JSON.'
  }
  if (text === undefined) return 'A host event\'s payload must be plain JSON.'
  if (new TextEncoder().encode(text).length > MAX_HOST_PAYLOAD_BYTES) {
    return 'A host event\'s payload is at most 1 MiB of JSON.'
  }
  return { name, payload: JSON.parse(text) }
}
