import type { ReactNode } from 'react'
import { Button } from 'canopy-ui/ui'
import { Link } from 'react-router-dom'
import type { InstalledApp } from '@/api/workspaceApps'
import { SCENARIOS, type Scenario } from './pageVault'

/** What says, on every page of a test copy, that nothing here is real: a draft's copy, or the viewer's own practice. */
export function TestCopyBanner({ app, hrefs, practice, locking }: {
  app: InstalledApp
  hrefs: { live: string; customize: string }
  practice?: { onRestart: (empty: boolean) => void; onLeave: () => void; busy: boolean } | null
  /** An app with encrypted data: where its locking screens start. */
  locking?: { scenario: Scenario; onStart: (s: Scenario) => void } | null
}) {
  const d = app.draft
  const what = d?.origin === 'upgrade' ? ` (template ${d.template_version})` : d?.origin === 'release' ? ` (the whole of version ${d.template_version})` : ''
  const box = (title: string, text: ReactNode, actions: ReactNode) => (
    <div className="mb-3 space-y-2 rounded-lg border-2 border-warning bg-warning/10 px-4 py-2 text-sm" data-testid="test-copy-banner">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0 flex-1 basis-80"><span className="font-semibold">{title}</span> — {text}</div>
        <div className="flex flex-wrap items-center gap-3">{actions}</div>
      </div>
      {locking && (
        <label className="flex flex-wrap items-center gap-2 text-xs">
          Encrypted records stay in this browser, under test keys made for this copy. Try its locking screens:
          <select value={locking.scenario} onChange={(e) => locking.onStart(e.target.value as Scenario)} data-testid="locking-scenario"
                  className="rounded-md border border-input bg-background px-2 py-1 text-foreground">
            {Object.entries(SCENARIOS).map(([k, label]) => <option key={k} value={k}>{label}</option>)}
          </select>
        </label>
      )}
    </div>
  )
  if (practice) {
    const empty = !!app.practice?.empty
    return box('PRACTICE', <>
      {empty ? 'the live version with no records, to try with your own.' : 'the live version on made-up data.'} Nothing you do
      here reaches the real app, a connected account, the AI model or a task, and nobody is emailed. Only you see
      it, and it is deleted when you leave, or after 12 hours.
    </>, <>
      <Button size="sm" variant="outline" disabled={practice.busy} onClick={() => practice.onRestart(!empty)} data-testid="practice-restart">
        {empty ? 'Use the made-up data' : 'Start empty'}
      </Button>
      <Button size="sm" disabled={practice.busy} onClick={practice.onLeave} data-testid="practice-leave">Leave practice</Button>
    </>)
  }
  return box('TEST COPY', <>
    draft v{d?.number}{what}. Made-up data and made-up answers only; nothing you do here reaches the live app, a
    connected account or the AI model, or emails anyone.
  </>, <>
    <Link className="font-medium underline" to={hrefs.customize}>Back to the draft</Link>
    <Link className="underline" to={hrefs.live}>Leave the test copy</Link>
  </>)
}
