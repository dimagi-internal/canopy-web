import { useEffect, useState } from 'react'

import { listStoredLoginUses, type StoredLoginUseOut } from '@/api/storedLogin'
import { Td } from '@/components/DataTable'
import { relativeAge } from '@/lib/relativeAge'

/**
 * How often the agent's STORED canopy login was used in the last 30 days, and by what:
 * route, client, the reason the client gave for not using its turn's own login, last
 * seen. The stored login is a fallback under review; this is what the review reads.
 * Workspace owners only: anyone else is answered 404 and sees nothing here.
 */
export function AgentStoredLoginUses({ slug }: { slug: string }) {
  const [rows, setRows] = useState<StoredLoginUseOut[] | null>(null)

  useEffect(() => {
    let cancelled = false
    listStoredLoginUses(slug).then(
      (r) => !cancelled && setRows(r),
      () => !cancelled && setRows(null),
    )
    return () => {
      cancelled = true
    }
  }, [slug])

  if (rows === null) return null
  const total = rows.reduce((n, r) => n + r.count, 0)
  return (
    <div className="mt-4" data-testid="stored-login-uses">
      <p className="text-[13px]" data-testid="stored-login-uses-total">
        Stored login used {total} {total === 1 ? 'time' : 'times'} in the last 30 days.
      </p>
      {rows.length > 0 && (
        <table className="mt-2 w-full text-[11px]">
          <thead>
            <tr className="text-left text-muted-foreground">
              <th className="py-1 pr-2 font-normal">Route</th>
              <th className="py-1 pr-2 font-normal">Client</th>
              <th className="py-1 pr-2 font-normal">Reason</th>
              <th className="py-1 pr-2 text-right font-normal">Uses</th>
              <th className="py-1 font-normal">Last seen</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-border">
            {rows.map((r) => (
              <tr key={`${r.day}|${r.method}|${r.route}|${r.via}|${r.client}|${r.ip}|${r.reason}|${r.turn_id}`}>
                <Td density="compact-gutter" tone="foreground">
                  <span className="font-mono">{r.method} /{r.route}</span>
                  {r.via === 'mcp' && <span className="text-muted-foreground"> (MCP)</span>}
                </Td>
                <Td density="compact-gutter" tone="muted">{r.client || '—'}</Td>
                <Td density="compact-gutter" tone="muted">{r.reason || 'not given'}</Td>
                <Td density="compact-gutter" tone="muted" align="right">{r.count}</Td>
                <Td density="compact-gutter" tone="muted" nowrap>{relativeAge(r.last_seen)}</Td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  )
}
