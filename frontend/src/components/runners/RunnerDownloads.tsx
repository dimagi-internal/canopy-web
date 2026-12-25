import { useEffect, useState, type JSX } from 'react'
import { buttonVariants, Loading } from 'canopy-ui/ui'
import { getRunnerDownloads, RunnerPairingError, type RunnerDownloadOut } from '@/api/runnerPairings'
import { currentNext, loginHref } from '@/auth/loginHref'
import { Td, Th, Tr } from '@/components/DataTable'

type State =
  | { kind: 'loading' }
  | { kind: 'signed-out' }
  | { kind: 'error'; message: string }
  | { kind: 'ready'; sha: string; downloads: readonly RunnerDownloadOut[] }

function megabytes(size: number): string {
  return size > 0 ? `${(size / (1024 * 1024)).toFixed(0)} MB` : ''
}

function buildNote(d: RunnerDownloadOut): string {
  // SmartScreen also warns about a signed file until enough people have downloaded it.
  if (d.signed && d.platform.startsWith('windows')) return 'Signed. If Windows still warns, choose More info, check the publisher is Dimagi, then Run anyway'
  if (d.signed && d.notarized) return 'Signed'
  if (d.platform.startsWith('windows')) return 'Unsigned build: Windows SmartScreen will warn — choose More info → Run anyway'
  return 'Unsigned build: macOS will block it — System Settings → Privacy & Security → Open Anyway'
}

/**
 * Download Canopy Runner — the installers of the runner version this Canopy
 * runs (GET /api/harness/runner-releases/downloads), then open it and approve
 * the pairing in the browser. Signed out: a sign-in link, since the downloads
 * are for signed-in people. `developerCommand` is the install-runner.sh line
 * for someone working from a canopy-web checkout, kept collapsed.
 */
export function RunnerDownloads({ authed, developerCommand }: { authed: boolean; developerCommand: string }): JSX.Element {
  const [state, setState] = useState<State>(authed ? { kind: 'loading' } : { kind: 'signed-out' })

  useEffect(() => {
    if (!authed) {
      setState({ kind: 'signed-out' })
      return
    }
    let cancelled = false
    setState({ kind: 'loading' })
    getRunnerDownloads()
      .then((r) => {
        if (!cancelled) setState({ kind: 'ready', sha: r.sha, downloads: r.downloads })
      })
      .catch((e: unknown) => {
        if (cancelled) return
        if (e instanceof RunnerPairingError && e.status === 401) setState({ kind: 'signed-out' })
        else if (e instanceof RunnerPairingError && e.status === 503)
          setState({ kind: 'error', message: 'Downloads are not set up on this Canopy.' })
        else setState({ kind: 'error', message: e instanceof Error ? e.message : 'Could not load the downloads' })
      })
    return () => {
      cancelled = true
    }
  }, [authed])

  const base = (import.meta.env.BASE_URL || '/').replace(/\/$/, '')

  return (
    <div className="flex flex-col gap-2 text-[13px]" data-testid="runner-downloads">
      <ol className="m-0 list-decimal space-y-0.5 pl-5 text-foreground-secondary">
        <li>Download Canopy Runner for your computer.</li>
        <li>Open it. It installs for your account only, with no administrator password.</li>
        <li>It opens this site in your browser: check the code matches, pick a workspace, and approve.</li>
      </ol>

      {state.kind === 'loading' && <Loading rows={2} />}
      {state.kind === 'signed-out' && (
        <p className="m-0">
          <a href={loginHref(currentNext())} className="font-medium text-primary hover:underline">
            Sign in to download
          </a>
        </p>
      )}
      {state.kind === 'error' && <p className="m-0 text-destructive">{state.message}</p>}
      {state.kind === 'ready' && state.downloads.length === 0 && (
        <p className="m-0 text-muted-foreground">
          No installer has been built yet for the runner version this Canopy runs. Builds appear a few minutes after
          a change ships.
        </p>
      )}
      {state.kind === 'ready' && state.downloads.length > 0 && (
        <div className="overflow-x-auto">
          <table className="w-full text-left text-[13px]" aria-label="Canopy Runner downloads">
            <thead className="text-[12px] text-muted-foreground">
              <tr>
                <Th density="compact-gap">Computer</Th>
                <Th density="compact-gap">Size</Th>
                <Th density="compact-gap">Build</Th>
                <Th>
                  <span className="sr-only">Download</span>
                </Th>
              </tr>
            </thead>
            <tbody>
              {state.downloads.map((d) => (
                <Tr rule="top" key={d.platform} data-testid="runner-download">
                  <Td density="compact-gap" tone="foreground">{d.label}</Td>
                  <Td density="compact-gap" tone="muted" nowrap>{megabytes(d.size)}</Td>
                  <Td density="compact-gap" className={d.signed ? 'text-muted-foreground' : 'text-warning'}>{buildNote(d)}</Td>
                  <Td align="right">
                    <a
                      href={`${base}${d.href}`}
                      className={buttonVariants({ size: 'sm' })}
                    >
                      Download
                    </a>
                  </Td>
                </Tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      <details className="text-[12px] text-muted-foreground">
        <summary className="cursor-pointer select-none hover:text-foreground">Developers</summary>
        <p className="mt-1">
          From a canopy-web checkout, <code className="font-mono">runner/canopy_runner/scripts/install-runner.sh</code>{' '}
          still installs a runner with <code className="font-mono">uv</code> and your canopy token:
        </p>
        <code className="mt-1 block break-all rounded-md border border-input bg-background p-2 font-mono text-foreground">
          {developerCommand}
        </code>
        <p className="mt-1">
          Both installs run the same runner and pairing: opening the app on a developer account takes it over, and
          re-running <code className="font-mono">install-runner.sh</code> switches back.{' '}
          <code className="font-mono">touch ~/.canopy/hold-updates</code> (on Windows, in PowerShell:{' '}
          <code className="font-mono">New-Item -ItemType File $HOME\.canopy\hold-updates</code>) keeps a box on the
          build you installed. To try the app without touching your runner, use a second account on the computer.
        </p>
      </details>
    </div>
  )
}
