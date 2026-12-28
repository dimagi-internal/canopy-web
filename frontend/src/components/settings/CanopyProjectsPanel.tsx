import { useEffect, useState } from 'react'
import {
  Button,
  DropdownMenu,
  DropdownMenuCheckboxItem,
  DropdownMenuContent,
  DropdownMenuTrigger,
} from 'canopy-ui/ui'
import { getCanopyProjects, setCanopyProjects, type CanopyProjects } from '@/api/canopyProjects'

/**
 * "Use canopy in…" — every repo, or only the ones you tick
 * (apps/harness/models/runner.py::ProjectOptIn). Everything else on your boxes is plain
 * Claude Code: canopy routes nothing to it and mirrors nothing from it. Lists the
 * repos your own runners report, plus any you type in, each with the workspaces it
 * may be worked in from.
 */
export function CanopyProjectsPanel() {
  const [saved, setSaved] = useState<CanopyProjects | null>(null)
  const [everything, setEverything] = useState(false)
  const [chosen, setChosen] = useState<Set<string>>(new Set())
  const [assigned, setAssigned] = useState<Record<string, string[]>>({})
  const [addresses, setAddresses] = useState<Record<string, string>>({})
  const [extra, setExtra] = useState('')
  const [saving, setSaving] = useState(false)
  const [justSaved, setJustSaved] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const load = (p: CanopyProjects) => {
    setSaved(p)
    setEverything(p.everything)
    setChosen(new Set(p.projects))
    setAssigned(p.repo_workspaces)
    setAddresses(p.repo_addresses)
  }

  useEffect(() => {
    getCanopyProjects()
      .then(load)
      .catch((e) => setError(e instanceof Error ? e.message : 'could not load'))
  }, [])

  if (saved === null) {
    return error ? (
      <div className="rounded-xl border border-border bg-card p-5 text-[12px] text-destructive">{error}</div>
    ) : null
  }

  const repos = [...new Set([...saved.available, ...chosen])].sort()
  const dirty =
    everything !== saved.everything ||
    chosen.size !== saved.projects.length ||
    saved.projects.some((p) => !chosen.has(p)) ||
    JSON.stringify(sortedEntries(assigned)) !== JSON.stringify(sortedEntries(saved.repo_workspaces)) ||
    repos.some((r) => (addresses[r] ?? '').trim() !== (saved.repo_addresses[r] ?? ''))

  const toggle = (repo: string) => {
    const next = new Set(chosen)
    if (next.has(repo)) next.delete(repo)
    else next.add(repo)
    setChosen(next)
  }

  const add = () => {
    const typed = extra.trim()
    const name = typed.slice(typed.lastIndexOf('/') + 1)
    if (!name) return
    if (typed !== name) setAddresses({ ...addresses, [name]: typed })
    setChosen(new Set([...chosen, name]))
    setExtra('')
  }

  const save = async () => {
    setSaving(true)
    setError(null)
    setJustSaved(false)
    try {
      load(await setCanopyProjects(everything, [...chosen], assigned, addresses))
      setJustSaved(true)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'could not save')
    } finally {
      setSaving(false)
    }
  }

  const nothing = !everything && chosen.size === 0

  return (
    <div id="canopy-projects" className="rounded-xl border border-border bg-card p-5 space-y-3" data-testid="settings-canopy-projects">
      <div>
        <h2 className="text-sm font-semibold text-foreground">Opted-in repos</h2>
        <p className="mt-1 text-sm text-muted-foreground">
          The repos you use canopy in. Every other repo on your machines stays plain Claude Code:
          canopy sends no work there and mirrors no sessions, transcripts or usage from it. An
          agent&apos;s own repo always counts.
        </p>
        <p className="mt-1 text-sm text-muted-foreground">
          A repo chat runs only in the workspaces you pick for its repo, and the ones below them.
          People in a workspace can run chats in a repo assigned there on your machine if the
          workspace&apos;s runner order lists it.
        </p>
        <p className="mt-1 text-sm text-muted-foreground">
          Say which GitHub repo each one is, as owner/name, so a cloud machine can fetch it. One with
          none works only on your own computers.
        </p>
      </div>
      <fieldset className="space-y-1 text-[13px] text-foreground" disabled={saving}>
        <label className="flex items-center gap-2">
          <input
            type="radio"
            name="canopy-projects-mode"
            checked={everything}
            onChange={() => setEverything(true)}
            data-testid="canopy-projects-everything"
          />
          Every repo
        </label>
        <label className="flex items-center gap-2">
          <input
            type="radio"
            name="canopy-projects-mode"
            checked={!everything}
            onChange={() => setEverything(false)}
            data-testid="canopy-projects-chosen"
          />
          Only the repos I choose
        </label>
      </fieldset>
      <div className="space-y-2">
        {repos.length === 0 ? (
          <p className="text-[12px] text-muted-foreground">
            None of your runners has reported a repo yet. Type a repo name to add it.
          </p>
        ) : (
          <ul className="divide-y divide-border rounded-md border border-border">
            {repos.map((repo) => (
              <li key={repo} className="flex items-center gap-2 px-2 py-1 text-[13px] text-foreground">
                <label className="flex min-w-0 flex-1 items-center gap-2">
                  {!everything && (
                    <input
                      type="checkbox"
                      checked={chosen.has(repo)}
                      disabled={saving}
                      onChange={() => toggle(repo)}
                      data-testid={`canopy-project-${repo}`}
                    />
                  )}
                  <span className="truncate font-mono" title={repo}>{repo}</span>
                  {!saved.available.includes(repo) && (
                    <span className="text-[11px] text-muted-foreground">not on your runners yet</span>
                  )}
                </label>
                <input
                  value={addresses[repo] ?? ''}
                  onChange={(e) => setAddresses({ ...addresses, [repo]: e.target.value })}
                  disabled={saving || (!everything && !chosen.has(repo))}
                  placeholder="owner/name"
                  aria-label={`GitHub repo of ${repo}`}
                  className="w-52 shrink font-mono text-[12px]"
                />
                <RepoWorkspaces
                  repo={repo}
                  options={saved.workspaces}
                  value={assigned[repo] ?? saved.default_workspaces[repo] ?? []}
                  disabled={saving || (!everything && !chosen.has(repo))}
                  onChange={(next) => setAssigned({ ...assigned, [repo]: next })}
                />
              </li>
            ))}
          </ul>
        )}
        {!everything && (
          <div className="flex gap-2">
            <input
              value={extra}
              onChange={(e) => setExtra(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') add()
              }}
              placeholder="Add a repo: name or owner/name"
              data-testid="canopy-projects-add"
              className="max-w-xs flex-1"
            />
            <Button
              onClick={add}
              variant="outline" size="sm"
            >
              Add
            </Button>
          </div>
        )}
      </div>
      <div className="flex items-center gap-3">
        <Button
          disabled={!dirty || saving}
          onClick={() => void save()}
          data-testid="canopy-projects-save"
          size="sm"
        >
          {saving ? 'Saving…' : 'Save'}
        </Button>
        {justSaved && !dirty && <span className="text-[12px] text-success">Saved.</span>}
        {nothing && !dirty && (
          <p className="text-[12px] text-warning">
            Canopy is off in every repo: your runners take no repo work and mirror no sessions.
          </p>
        )}
      </div>
      {error && <p className="text-[12px] text-destructive">{error}</p>}
    </div>
  )
}

function sortedEntries(m: Record<string, string[]>): [string, string[]][] {
  return Object.entries(m)
    .map(([k, v]): [string, string[]] => [k, [...v].sort()])
    .sort(([a], [b]) => a.localeCompare(b))
}

/** The workspaces one repo may be worked in from. Showing a repo's default does not
 *  save it: only a repo you change here gets an assignment of its own. */
function RepoWorkspaces({ repo, options, value, disabled, onChange }: {
  repo: string
  options: { slug: string; display_name: string }[]
  value: string[]
  disabled: boolean
  onChange: (next: string[]) => void
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger
        disabled={disabled}
        data-testid={`canopy-project-workspaces-${repo}`}
        className="shrink-0 rounded-md border border-border px-2 py-0.5 text-[12px] text-foreground hover:bg-muted disabled:opacity-50"
      >
        {value.length ? value.join(', ') : 'No workspace'}
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="max-h-80 overflow-y-auto">
        {options.map((w) => (
          <DropdownMenuCheckboxItem
            key={w.slug}
            closeOnClick={false}
            checked={value.includes(w.slug)}
            onCheckedChange={(on: boolean) =>
              onChange(on ? [...value, w.slug].sort() : value.filter((s) => s !== w.slug))
            }
            data-testid={`canopy-project-workspace-${repo}-${w.slug}`}
          >
            {w.display_name}
          </DropdownMenuCheckboxItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
