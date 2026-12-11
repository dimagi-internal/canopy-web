import { useEffect, useState } from 'react'

import { addMyViewer, listMyViewers, removeMyViewer } from '../../api/people'
import type { MemoryViewers } from '../../api/people'
import { AgentPicker } from '@/components/agents/AgentPicker'

/** "Who can see this page": agents you let read everything on it, read-only. */
export function PageViewers({ onChange }: { onChange?: (v: MemoryViewers) => void } = {}) {
  const [data, setData] = useState<MemoryViewers | null>(null)
  const [pick, setPick] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    listMyViewers()
      .then((v) => {
        setData(v)
        onChange?.(v)
      })
      .catch((e: Error) => setError(e.message))
  }, []) // once, on mount

  const act = async (work: () => Promise<MemoryViewers>) => {
    setBusy(true)
    setError(null)
    try {
      const v = await work()
      setData(v)
      onChange?.(v)
      setPick('')
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  if (!data) return error ? <p className="text-sm text-destructive">{error}</p> : null
  return (
    <div className="rounded-xl border border-border p-4">
      <h3 className="text-sm font-semibold text-foreground">Who can see this page</h3>
      <p className="text-xs text-muted-foreground">
        Let an agent read this whole page, so it can help you with it. Read-only; each look shows in Changes and access.
      </p>
      {data.viewers.length > 0 && (
        <ul className="mt-3 space-y-2">
          {data.viewers.map((v) => (
            <li key={v.agent} className="flex items-center justify-between gap-3 text-sm">
              <span>
                <span className="font-medium text-foreground">{v.name}</span>{' '}
                <span className="text-xs text-muted-foreground">
                  since {new Date(v.granted_at).toLocaleDateString()}
                  {v.last_viewed_at ? ` · last looked ${new Date(v.last_viewed_at).toLocaleString()}` : ' · has not looked yet'}
                </span>
              </span>
              <button
                className="text-xs text-destructive hover:underline disabled:opacity-50"
                disabled={busy}
                onClick={() => void act(() => removeMyViewer(v.agent))}
              >
                Stop
              </button>
            </li>
          ))}
        </ul>
      )}
      <div className="mt-3 flex items-center gap-2">
        <AgentPicker agents={data.agents} value={pick} onChange={setPick}
          className="rounded-md border border-border bg-background px-2 py-1 text-sm"
          empty="No other agent of yours can be given this page." />
        {data.agents.length > 0 && (
          <button
            className="rounded-md bg-primary px-3 py-1 text-sm text-primary-foreground disabled:opacity-50"
            disabled={!pick || busy}
            onClick={() => void act(() => addMyViewer(pick))}
          >
            Let it see this page
          </button>
        )}
      </div>
      {error && <p role="alert" className="mt-2 text-xs text-destructive">{error}</p>}
    </div>
  )
}
