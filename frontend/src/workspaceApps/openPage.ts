import { useEffect, useState } from 'react'
import { getInstalledApp, type AppPage, type InstalledApp, type TestCopy } from '@/api/workspaceApps'

/**
 * An app is loaded with one page's code (`?code=<slug>`); another page's is fetched when it is opened.
 *
 * Code and the app around it always come from ONE version. A version published in between brings the whole
 * app again, never its page into the app opened before: the page's fields and actions would not match, and
 * an app with encrypted records asks its people to accept a version (`useAppEncryption`, by `live_version`)
 * before that version's code sees any of them.
 */
export function withPage(app: InstalledApp, got: InstalledApp, slug: string): InstalledApp {
  const same = app.live_version === got.live_version && app.draft?.id === got.draft?.id
  const page = got.pages.find((p) => p.slug === slug)
  if (!same || !page) return got
  return { ...app, pages: app.pages.map((p) => (p.slug === slug ? page : p)) }
}

/** Fetch `page`'s code when it was left out. `ready` once it can be drawn. */
export function useOpenPage(
  workspace: string, app: InstalledApp | null, page: AppPage | undefined, copy: TestCopy | null,
  onApp: (next: InstalledApp) => void,
): { ready: boolean; error: string | null } {
  const [failed, setFailed] = useState<{ slug: string; message: string } | null>(null)
  const missing = app && page?.code_left_out ? page.slug : null
  useEffect(() => {
    if (!app || missing === null) return
    let cancelled = false
    setFailed(null)
    getInstalledApp(workspace, app.key, copy, missing).then(
      (got) => { if (!cancelled) onApp(withPage(app, got, missing)) },
      (e: unknown) => { if (!cancelled) setFailed({ slug: missing, message: e instanceof Error ? e.message : String(e) }) },
    )
    return () => { cancelled = true }
    // `app` as it was when the page was opened: a new object for the same version asks for nothing new.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [workspace, app?.key, app?.live_version, copy, missing])
  return { ready: missing === null, error: missing !== null && failed?.slug === missing ? failed.message : null }
}
