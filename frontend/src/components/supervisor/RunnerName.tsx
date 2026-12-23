import { useState, type JSX } from 'react'
import { Button } from 'canopy-ui/ui'
import { setRunnerName, type RunnerOut } from '@/api/harness'
import { SettingRow } from '@/components/objectPage/SettingRow'

// The runner's one name (`Runner.name`): what people see for it everywhere; a cloud
// box's host is the same string, so renaming moves both. A runner administrator's
// setting. Routing, pins and the vault follow the runner's id; `paired_as` is the
// box's internal pairing key and is not shown.
export function RunnerName({
  runner,
  onChange,
}: {
  runner: RunnerOut
  onChange: (fresh: RunnerOut) => void
}): JSX.Element {
  const [editing, setEditing] = useState(false)
  const [value, setValue] = useState(runner.name)
  const [saving, setSaving] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  const start = () => {
    setValue(runner.name)
    setErr(null)
    setEditing(true)
  }
  const save = () => {
    const name = value.trim()
    if (saving) return
    if (!name) {
      setErr('a name cannot be blank')
      return
    }
    if (name === runner.name) {
      setEditing(false)
      return
    }
    setSaving(true)
    setErr(null)
    setRunnerName(runner.id, name)
      .then((fresh) => {
        setEditing(false)
        onChange(fresh)
      })
      .catch((e: unknown) => setErr(e instanceof Error ? e.message : 'could not rename it'))
      .finally(() => setSaving(false))
  }

  return (
    <SettingRow
      label="Name"
      testId="runner-name"
      help={editing ? 'The one name for this runner, shown everywhere. Routing and the vault are unchanged.' : runner.name}
      control={
        editing ? (
          <div className="flex items-center gap-1.5">
            <input
              autoFocus
              value={value}
              disabled={saving}
              maxLength={100}
              onChange={(e) => setValue(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') save()
                if (e.key === 'Escape') setEditing(false)
              }}
              aria-label="Runner name"
              data-testid="runner-name-input"
              className="w-56"
            />
            <Button
              onClick={save}
              disabled={saving}
              data-testid="runner-name-save"
              size="xs"
            >
              Save
            </Button>
            <Button
              onClick={() => setEditing(false)}
              disabled={saving}
              variant="ghost" size="xs" className="text-muted-foreground"
            >
              Cancel
            </Button>
          </div>
        ) : (
          <Button
            onClick={start}
            data-testid="runner-name-edit"
            variant="outline" size="xs"
          >
            Rename
          </Button>
        )
      }
    >
      {err && <p className="text-[12px] text-destructive" data-testid="runner-name-error">{err}</p>}
    </SettingRow>
  )
}
