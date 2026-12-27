/**
 * What the page on screen has read, so the agent can read the same.
 *
 * A page that declares its view (`usePageState`) names the tool behind its rows. Most pages declare
 * nothing, and then the agent knew only the address: asked about a warning on screen, it had to work out
 * from the code where the warning came from. Every page reads through `apiV2`, so its reads answer that
 * for free. canopy turns each address into the tool and arguments that read the same thing
 * (`apps/mcp/tools/page.py`), run with the agent's own access. Addresses only: never what came back.
 */

/** Reads kept, newest last. Enough for a page beside what the shell itself reads. */
export const MAX_READS = 20
/** All of them together, so they never crowd a page's own declaration out of the 8 KiB state. */
export const MAX_READS_CHARS = 2000
const SETTLE_MS = 1000

let page = ''
let reads: string[] = []
let timer: ReturnType<typeof setTimeout> | null = null
const listeners = new Set<() => void>()

const here = () => window.location.pathname

/** Note a GET, as an address under this deployment: `/api/…?…`. A read made from another page starts over. */
export function noteRead(address: string): void {
  if (!address.startsWith('/api/')) return
  if (page !== here()) {
    page = here()
    reads = []
  }
  if (reads.includes(address)) return
  reads = [...reads, address].slice(-MAX_READS)
  // A page makes its reads in a burst: say so once, when they have settled.
  if (timer) clearTimeout(timer)
  timer = setTimeout(() => {
    timer = null
    listeners.forEach((l) => l())
  }, SETTLE_MS)
}

/** The reads of the page on screen now; none of the page before it. */
export function currentReads(): string[] {
  if (page !== here()) return []
  const kept: string[] = []
  let room = MAX_READS_CHARS
  for (const r of [...reads].reverse()) {
    room -= r.length
    if (room < 0) break
    kept.unshift(r)
  }
  return kept
}

export function onReadsChanged(fn: () => void): () => void {
  listeners.add(fn)
  return () => listeners.delete(fn)
}
