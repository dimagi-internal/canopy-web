import { useEffect, useState } from 'react'
import { listBrowserHome, type BrowserHomeApp } from '@/api/workspaceApps'
import { Td, Tr } from '@/components/DataTable'
import { appRef, myChoices, type Choices } from '@/connections/choices'
import type { Mode } from '@/dynamicViews/protocol'
import { SigninPathChoice } from './SigninPathChoice'

/** The anchor the panel's "Change" link lands on (`ext/ExtPanelPage.tsx::SETTINGS_PATH`). */
export const SECTION_ID = 'apps-on-this-computer'
const GMAIL_HOST = 'mail.google.com'

/**
 * Settings → Connections, "Your apps on this computer": every per-person choice about how apps reach outside
 * systems, kept on canopy-web (`connections/choices.ts`) so the extension's panel and a canopy tab agree.
 *
 * - How apps reach Google and Salesforce: through the Dimagi Canopy extension (sign in once per computer) or
 *   through canopy-web (Allow when asked). Both are complete; neither is a fallback for the other. Shown here
 *   read-only (`SigninPathChoice`): the person chooses it, and signs in, in the extension's side panel. With the
 *   extension chosen, this computer's sign-ins show without buttons (the `extensionStatus` slot, for tests).
 * - Gmail beside the side panel, per app with a Gmail page: Local (the Gmail tab) or Server
 *   (docs/architecture/local-and-server-modes.md).
 */
export function AppsOnThisComputerPanel({ extensionStatus }: { extensionStatus?: React.ReactNode }) {
  const [choices, setChoices] = useState<Choices>(() => myChoices.snapshot())
  const [apps, setApps] = useState<BrowserHomeApp[] | null>(null)
  const [error, setError] = useState('')

  useEffect(() => {
    const off = myChoices.subscribe(setChoices)
    void myChoices.ready().then(setChoices)
    return off
  }, [])
  useEffect(() => {
    listBrowserHome().then(setApps, () => setApps([]))
    // Arrived from the panel's "Change" link: show this section, which draws after the page.
    if (window.location.hash === `#${SECTION_ID}`) document.getElementById(SECTION_ID)?.scrollIntoView?.()
  }, [])

  const save = (p: Promise<unknown>) => {
    setError('')
    p.catch((e) => setError(e instanceof Error ? e.message : 'Could not save your choice.'))
  }

  const gmailApps = gmailRows(apps ?? [], choices)

  return (
    <div id={SECTION_ID} className="rounded-xl border border-border bg-card p-5 space-y-4" data-testid="apps-on-this-computer">
      <div>
        <h2 className="text-sm font-semibold text-foreground">Your apps on this computer</h2>
        <p className="mt-1 text-sm text-muted-foreground">How your workspace apps reach outside systems for you.</p>
      </div>
      {error && <p className="text-[13px] text-destructive">{error}</p>}

      <SigninPathChoice editable={false} apps={apps ?? []} extensionStatus={extensionStatus} />

      <section className="space-y-2">
        <h3 className="text-[13px] font-semibold text-foreground">Gmail beside the side panel</h3>
        {apps === null ? null : gmailApps.length === 0 ? (
          <p className="text-[13px] text-muted-foreground">None of your apps has a page beside Gmail.</p>
        ) : (
          <table className="w-full text-[13px]">
            <tbody>
              {gmailApps.map((a) => (
                <Tr key={a.ref} rule="top">
                  <Td density="cozy-gutter" tone="foreground">{a.name}</Td>
                  <Td density="cozy" align="right">
                    <ModePicker app={a.name} mode={choices.gmail_mode[a.ref] ?? 'server'}
                      onPick={(m) => save(myChoices.setGmailMode(a.ref, m))} />
                  </Td>
                </Tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
    </div>
  )
}

/** Apps with a page beside Gmail, plus any whose mode was chosen and that the list no longer shows. */
export function gmailRows(apps: readonly BrowserHomeApp[], choices: Choices): { ref: string; name: string }[] {
  const rows = apps
    .filter((a) => a.tab_hosts.some((host) => host === GMAIL_HOST))
    .map((a) => ({ ref: appRef(a.workspace, a.app_key), name: `${a.app_name} (${a.workspace_name})` }))
  for (const ref of Object.keys(choices.gmail_mode)) {
    if (!rows.some((r) => r.ref === ref)) rows.push({ ref, name: ref })
  }
  return rows
}

function ModePicker({ app, mode, onPick }: { app: string; mode: Mode; onPick: (m: Mode) => void }) {
  const option = (m: Mode, label: string, title: string) => (
    <button type="button" role="radio" aria-checked={mode === m} title={title} onClick={() => onPick(m)}
      className={`rounded px-2 py-0.5 ${mode === m ? 'bg-background text-foreground shadow-sm' : 'text-muted-foreground hover:text-foreground'}`}>
      {label}
    </button>
  )
  return (
    <div role="radiogroup" aria-label={`Where ${app}'s Gmail work runs`} className="inline-flex rounded-md bg-muted p-0.5 text-xs">
      {option('local', 'Local', 'From the Gmail tab on screen. Nothing goes through canopy-web.')}
      {option('server', 'Server', 'Through your Google account, by canopy-web. Works without the tab open.')}
    </div>
  )
}
