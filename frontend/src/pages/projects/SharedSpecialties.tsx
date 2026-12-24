// Specialties other workspaces give this one use of, above its own projects: an offer to accept or decline, then
// which of its agents work from each. Shown only when there is one
// (`docs/architecture/specialties.md` § Giving use to others).
import { useCallback, useEffect, useState, type JSX } from 'react'
import { Button } from 'canopy-ui/ui'

import {
  acceptSharedSpecialty,
  endSharedSpecialty,
  listSharedSpecialties,
  setSpecialtyAgent,
  type SharedSpecialty,
} from '@/api/work'

export function SharedSpecialties({ workspace }: { workspace: string }): JSX.Element | null {
  const [data, setData] = useState<{ workspace: string; rows: SharedSpecialty[] } | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(
    () =>
      listSharedSpecialties(workspace)
        .then((rows) => setData({ workspace, rows }))
        .catch((e: unknown) => setError(e instanceof Error ? e.message : 'Could not load shared specialties')),
    [workspace],
  )
  useEffect(() => void load(), [load])

  const run = async (act: () => Promise<void>) => {
    setBusy(true)
    setError(null)
    try {
      await act()
      await load()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not change it')
    } finally {
      setBusy(false)
    }
  }

  const rows = data?.workspace === workspace ? data.rows : []
  if (!rows.length && !error) return null
  return (
    <section aria-labelledby="shared-specialties" className="mb-6 space-y-2">
      <h2 id="shared-specialties" className="text-sm font-semibold text-foreground">
        Specialties shared with you
      </h2>
      <p className="text-[13px] text-muted-foreground">
        Ways of working kept by another workspace. An agent that uses one follows its guide and skills, always as last
        published there.
      </p>
      {error && <p role="alert" className="text-[12px] text-destructive">{error}</p>}
      <ul className="divide-y divide-border rounded border border-border">
        {rows.map((s) => (
          <Row key={s.id} s={s} workspace={workspace} busy={busy} run={run} />
        ))}
      </ul>
    </section>
  )
}

function Row({
  s,
  workspace,
  busy,
  run,
}: {
  s: SharedSpecialty
  workspace: string
  busy: boolean
  run: (act: () => Promise<void>) => Promise<void>
}): JSX.Element {
  const waiting = s.status === 'waiting'
  const available = s.available_agents ?? []
  return (
    <li className="space-y-2 px-3 py-2 text-[13px]" data-testid={`shared-specialty-${s.id}`}>
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-medium text-foreground">{s.name}</span>
        <span className={waiting ? 'text-warning' : 'text-muted-foreground'}>
          {waiting ? `Offered by ${s.from_name}` : s.status === 'paused' ? `Paused by ${s.from_name}` : `From ${s.from_name}`}
        </span>
        {s.may_decide && (
          <span className="ml-auto flex gap-2">
            {waiting && (
              <Button size="sm" disabled={busy} aria-label={`Accept ${s.name}`} onClick={() => void run(() => acceptSharedSpecialty(workspace, s.id))}>
                Accept
              </Button>
            )}
            <Button
              size="sm"
              variant="outline"
              disabled={busy}
              aria-label={`${waiting ? 'Decline' : 'Stop using'} ${s.name}`}
              onClick={() => void run(() => endSharedSpecialty(workspace, s.id))}
            >
              {waiting ? 'Decline' : 'Stop using'}
            </Button>
          </span>
        )}
      </div>
      <p className="text-muted-foreground">Use it when {s.use_when}</p>
      <details>
        <summary className="cursor-pointer text-foreground">What it tells an agent</summary>
        <pre className="mt-2 max-h-80 overflow-auto whitespace-pre-wrap rounded bg-muted p-3 text-[12px]">{s.guide}</pre>
        <ul className="mt-2 list-disc space-y-1 pl-5 text-muted-foreground">
          {(s.skills ?? []).map((k) => (
            <li key={k.name}>
              <span className="text-foreground">{k.name}</span>
              {k.description && `: ${k.description}`}
            </li>
          ))}
        </ul>
      </details>
      {!waiting && s.kind !== 'person' && (
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-muted-foreground">{s.agents?.length ? 'Used by' : 'No agent uses it yet.'}</span>
          {(s.agents ?? []).map((a) => (
            <Button key={a} size="sm" variant="outline" disabled={busy} aria-label={`Stop ${a} using ${s.name}`}
              onClick={() => void run(() => setSpecialtyAgent(workspace, s.id, a, false))}>
              {a} ×
            </Button>
          ))}
          {available.length > 0 && s.status === 'accepted' && (
            <select value="" disabled={busy} aria-label={`Add an agent to ${s.name}`}
              onChange={(e) => e.target.value && void run(() => setSpecialtyAgent(workspace, s.id, e.target.value, true))}>
              <option value="">Add an agent…</option>
              {available.map((a) => (
                <option key={a} value={a}>
                  {a}
                </option>
              ))}
            </select>
          )}
        </div>
      )}
    </li>
  )
}
