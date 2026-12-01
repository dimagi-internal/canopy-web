import { lazy, Suspense } from 'react'
import { lazyRoute } from '@/pwa/staleChunk'

/**
 * `lazy()`, plus recovery when the chunk is gone.
 *
 * Every lazy route is fetched on first use, which can be long after the page
 * loaded — and a deploy in between deletes the filename this page would ask for.
 * `lazyRoute` reloads once in that case (see src/pwa/staleChunk.ts) instead of
 * leaving the section broken behind a Try again button. Use this, not bare
 * `lazy()`, for anything route-shaped.
 */
export const lazySection: typeof lazy = (load) => lazy(lazyRoute(load))

// Each lazy section renders inside the workspace shell's scrolling <main>; this
// keeps a minimal fallback in that same content area while the chunk loads.
export function LazySection({ children }: { children: React.ReactNode }) {
  return (
    <Suspense
      fallback={
        <div className="max-w-4xl px-6 py-8 text-[13px] text-muted-foreground">Loading…</div>
      }
    >
      {children}
    </Suspense>
  )
}
