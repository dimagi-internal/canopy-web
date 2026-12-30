// The one computer a task is to be done on: a person's own laptop, whose canopy
// runner asks them to start it there. Only their own laptops are offered.
import { useEffect, useState, type JSX } from 'react'
import { X } from 'lucide-react'
import { Button } from 'canopy-ui/ui'

import { listRunners } from '@/api/harness'
import { putTaskOnComputer, takeTaskOffComputer, type TaskDetail } from '@/api/work'
import { relativeAge } from '@/lib/relativeAge'

interface Laptop {
  id: string
  name: string
}

/** Where it stands, in one line. */
export function computerLine(c: NonNullable<TaskDetail['computer']>, now = new Date()): string {
  if (c.state === 'started') return 'started there'
  if (c.problem) return `not started: ${c.problem}`
  if (!c.asked_at) return 'waiting: it asks when that computer is on'
  return `asked ${relativeAge(c.asked_at, now, { seconds: false, words: true })}, will ask again`
}

export function TaskComputer({
  task,
  onChanged,
  onError,
}: {
  task: TaskDetail
  onChanged: () => void
  onError: (e: string | null) => void
}): JSX.Element {
  const [laptops, setLaptops] = useState<Laptop[]>([])
  const [busy, setBusy] = useState(false)
  const editable = task.may_edit
  useEffect(() => {
    if (!editable) return
    let cancelled = false
    listRunners()
      .then((rows) => {
        if (!cancelled) setLaptops(rows.filter((r) => r.kind === 'emdash' && r.can_manage).map((r) => ({ id: r.id, name: r.name })))
      })
      .catch(() => !cancelled && setLaptops([]))
    return () => {
      cancelled = true
    }
  }, [editable])

  const change = async (work: () => Promise<unknown>) => {
    setBusy(true)
    onError(null)
    try {
      await work()
      onChanged()
    } catch (e) {
      onError(e instanceof Error ? e.message : 'Could not save')
    } finally {
      setBusy(false)
    }
  }

  if (task.computer) {
    return (
      <span className="inline-flex flex-wrap items-center gap-x-1.5" data-testid="task-computer">
        <span className="text-foreground">{task.computer.name}</span>
        <span className="text-muted-foreground">· {computerLine(task.computer)}</span>
        {editable && (
          <Button
            aria-label={`Take it off ${task.computer.name}`} title="Any computer may do it" variant="ghost" size="icon-xs"
            disabled={busy} onClick={() => change(() => takeTaskOffComputer(task.key))}
          >
            <X aria-hidden="true" className="size-3.5" />
          </Button>
        )}
      </span>
    )
  }
  if (!editable || laptops.length === 0) return <span className="text-muted-foreground">Any</span>
  return (
    <select
      value="" disabled={busy} aria-label="Computer" title="Have one of your computers ask you to start it there"
      onChange={(e) => e.target.value && change(() => putTaskOnComputer(task.key, e.target.value))}
    >
      <option value="">Any</option>
      {laptops.map((l) => (
        <option key={l.id} value={l.id}>
          {l.name}
        </option>
      ))}
    </select>
  )
}
