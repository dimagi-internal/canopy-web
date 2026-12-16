/**
 * The side panel's list of apps (`ExtPanelPage`): what it shows when no app has a page for the tab
 * in front (a new tab, any other site), and when the person asks for it from an app page.
 *
 * An app with a home page (manifest `browser`, `{"page": …, "home": true}`) opens it in the panel
 * with no `canopy.browser`: nothing matched a tab, so the page gets no tab and no adapter. Its
 * other home pages sit beside it. An app whose pages only open beside a tab says on which sites,
 * and opens on canopy in a new tab. Canopy itself is always one click away, so the panel is never
 * a dead end. Below the apps, "Sign-ins": where the person chooses how apps reach Google and Salesforce
 * and signs in, in the extension (`SigninPathChoice`). Design: docs/architecture/browser-extension.md.
 */
import { ArrowLeft, ChevronRight, ExternalLink, LayoutGrid } from 'lucide-react'
import type { BrowserHomeApp } from '@/api/workspaceApps'
import { CanopyWordmark } from '@/brand/CanopyWordmark'
import { scopedPath } from '@/lib/scopedLinks'

export interface AppPickerProps {
  /** Null while loading. */
  apps: BrowserHomeApp[] | null
  error?: string | null
  /** True when the panel shows the list because nothing matched the tab (not because it was asked for). */
  noMatch: boolean
  /** The tab's host, when it is a site (for "Nothing opens on <host> by itself"). */
  tabHost?: string | null
  /** Where "Back" returns to, when the person came here from an app page. */
  back?: { label: string; onBack: () => void } | null
  onOpen: (app: BrowserHomeApp, pageSlug: string) => void
  /** Open a canopy address (absolute URL) in a new browser tab. */
  onOpenCanopy: (url: string) => void
  /** The "Sign-ins" section below the apps: how apps reach Google and Salesforce, chosen here. */
  signins?: React.ReactNode
}

/** An absolute address on this canopy, for a link that opens in a new tab. */
export function canopyUrl(path: string, origin: string = window.location.origin): string {
  return `${origin}${import.meta.env.BASE_URL.replace(/\/$/, '')}${path}`
}

export function appKey(a: Pick<BrowserHomeApp, 'workspace' | 'app_key'>): string {
  return `${a.workspace}/${a.app_key}`
}

export function AppPicker({ apps, error, noMatch, tabHost, back, onOpen, onOpenCanopy, signins }: AppPickerProps) {
  const manyWorkspaces = new Set((apps ?? []).map((a) => a.workspace)).size > 1
  const external = (url: string) => (e: React.MouseEvent) => {
    e.preventDefault()
    onOpenCanopy(url)
  }
  return (
    <div className="flex min-h-screen flex-col bg-background text-foreground">
      <header className="flex items-center justify-between gap-2 px-4 pb-2 pt-4">
        <div className="text-lg font-semibold"><CanopyWordmark /></div>
        {back && (
          <button type="button" onClick={back.onBack}
            className="inline-flex items-center gap-1 rounded-md px-2 py-1 text-xs text-muted-foreground hover:bg-muted hover:text-foreground">
            <ArrowLeft className="h-3.5 w-3.5" aria-hidden="true" />
            Back to {back.label}
          </button>
        )}
      </header>

      <main className="flex-1 px-4 pb-4">
        {noMatch && (
          <p className="mb-4 text-sm text-muted-foreground" data-testid="no-match">
            {tabHost
              ? <>Nothing opens on <span className="font-medium text-foreground">{tabHost}</span> by itself. Pick an app to open here.</>
              : <>Pick an app to open here.</>}
          </p>
        )}

        <h2 className="mb-2 text-xs font-medium uppercase tracking-wide text-muted-foreground">Your apps</h2>
        {error ? (
          <p className="text-sm text-destructive">{error}</p>
        ) : apps === null ? (
          <p className="text-sm text-muted-foreground">Loading…</p>
        ) : apps.length === 0 ? (
          <div className="rounded-lg border border-dashed border-border p-4 text-sm text-muted-foreground" data-testid="no-apps">
            None of your apps has a page for this panel yet. Apps are installed and set up on Canopy.
          </div>
        ) : (
          <ul className="space-y-2" aria-label="Your apps">
            {apps.map((a) => {
              const [home, ...more] = a.pages
              const sub = [manyWorkspaces ? a.workspace_name : null,
                home ? home.title : a.tab_hosts.length ? `Opens beside ${a.tab_hosts.join(', ')}` : null]
                .filter(Boolean).join(' · ')
              const appHref = canopyUrl(scopedPath(a.workspace, `/apps/${a.app_key}`))
              const body = (
                <>
                  <span aria-hidden="true"
                    className="flex h-9 w-9 shrink-0 items-center justify-center rounded-md bg-brand/15 text-sm font-semibold text-brand">
                    {a.app_name.trim().charAt(0).toUpperCase() || '?'}
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="block truncate text-sm font-medium">{a.app_name}</span>
                    {sub && <span className="block truncate text-xs text-muted-foreground">{sub}</span>}
                  </span>
                  {home
                    ? <ChevronRight className="h-4 w-4 shrink-0 text-muted-foreground" aria-hidden="true" />
                    : <ExternalLink className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />}
                </>
              )
              const row = 'flex w-full items-center gap-3 rounded-lg p-2.5 text-left hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring'
              return (
                <li key={appKey(a)} className="rounded-lg border border-border bg-card">
                  {home ? (
                    <button type="button" className={row} onClick={() => onOpen(a, home.slug)}
                      aria-label={`Open ${a.app_name}: ${home.title}`}>
                      {body}
                    </button>
                  ) : (
                    <a href={appHref} target="_blank" rel="noopener noreferrer" className={row} onClick={external(appHref)}
                      aria-label={`Open ${a.app_name} on Canopy`}>
                      {body}
                    </a>
                  )}
                  {more.length > 0 && (
                    <div className="flex flex-wrap gap-1.5 border-t border-border px-2.5 py-2">
                      {more.map((p) => (
                        <button key={p.slug} type="button" onClick={() => onOpen(a, p.slug)}
                          className="rounded-full border border-border px-2.5 py-0.5 text-xs text-muted-foreground hover:bg-muted hover:text-foreground">
                          {p.title}
                        </button>
                      ))}
                    </div>
                  )}
                </li>
              )
            })}
          </ul>
        )}

        {signins && (
          <section className="mt-6" aria-label="Sign-ins" data-testid="panel-signin-choice">
            <h2 className="mb-2 text-xs font-medium uppercase tracking-wide text-muted-foreground">Sign-ins</h2>
            <div className="rounded-lg border border-border bg-card p-3">{signins}</div>
          </section>
        )}
      </main>

      <footer className="border-t border-border px-4 py-3 text-xs">
        <div className="flex flex-wrap gap-x-4 gap-y-1">
          <a href={canopyUrl('/apps')} target="_blank" rel="noopener noreferrer" onClick={external(canopyUrl('/apps'))}
            className="inline-flex items-center gap-1 text-muted-foreground hover:text-foreground">
            <LayoutGrid className="h-3.5 w-3.5" aria-hidden="true" />
            All apps on Canopy
          </a>
          <a href={canopyUrl('/settings')} target="_blank" rel="noopener noreferrer" onClick={external(canopyUrl('/settings'))}
            className="inline-flex items-center gap-1 text-muted-foreground hover:text-foreground">
            <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
            Settings
          </a>
        </div>
      </footer>
    </div>
  )
}
