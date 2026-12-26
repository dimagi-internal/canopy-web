import { useEffect, useState } from 'react'
import { Td, Th, Tr } from '@/components/DataTable'
import { getPageHealth, type PageHealth } from '@/api/workspaceApps'

/**
 * How the app's live pages are doing, for whoever maintains it: openings and errors as totals over the last days.
 * Never who opened a page or what an error said (`apps/workspace_apps/page_health.py`).
 */
export function PageHealthSection({ workspace, appKey }: { workspace: string; appKey: string }) {
  const [health, setHealth] = useState<PageHealth | null>(null)
  const [failed, setFailed] = useState('')
  useEffect(() => {
    getPageHealth(workspace, appKey).then(setHealth, (e: Error) => setFailed(e.message))
  }, [workspace, appKey])
  const used = health?.pages.filter((p) => p.opened || p.errors) ?? []
  return (
    <section className="rounded-lg border border-border bg-card">
      <header className="border-b border-border px-4 py-2.5"><h2 className="font-semibold">How the pages are doing</h2></header>
      <div className="space-y-4 p-4 text-sm">
        {failed && <p role="alert" className="text-destructive">{failed}</p>}
        {health && !used.length && <p className="text-muted-foreground">Nobody has opened a page in the last {health.days} days.</p>}
        {used.length > 0 && (
          <div className="overflow-x-auto">
            <table className="w-full">
              <thead><Tr rule="bottom" head="xs">
                <Th density="cozy" weight="inherit">Page, last {health!.days} days</Th>
                <Th density="none" weight="inherit">Opened</Th><Th density="none" weight="inherit">Errors</Th>
              </Tr></thead>
              <tbody>
                {used.map((p) => (
                  <Tr rule="bottom-last" key={p.page}><Td density="cozy">{p.title}</Td><td>{p.opened}</td><td>{p.errors}</td></Tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {!!health?.errors.length && (
          <div className="overflow-x-auto">
            <table className="w-full">
              <thead><Tr rule="bottom" head="xs">
                <Th density="cozy" weight="inherit">Error</Th><Th density="none" weight="inherit">Page</Th>
                <Th density="none" weight="inherit">Line</Th><Th density="none" weight="inherit">Version</Th>
                <Th density="none" weight="inherit">Times opened with it</Th><Th density="none" weight="inherit">Last seen</Th>
              </Tr></thead>
              <tbody>
                {health.errors.map((e) => (
                  <Tr rule="bottom-last" key={`${e.page}:${e.error}:${e.line}:${e.version}`}>
                    <Td density="cozy">{e.error}</Td><td>{e.title}</td><td>{e.line || 'not known'}</td><td>{e.version}</td>
                    <td>{e.times}</td><td>{e.last_day}</td>
                  </Tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        <p className="text-xs text-muted-foreground">Totals only. Canopy doesn’t keep who opened a page or what an error said.</p>
      </div>
    </section>
  )
}
