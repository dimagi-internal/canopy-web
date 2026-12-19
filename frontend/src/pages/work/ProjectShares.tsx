// Who else a project is open to: the workspaces of its own tree it is shared with (and the ones below
// them), and the teams. A workspace's members can read it and its agents can join it; a team's people
// and agents can only read it. Nobody it is shared with leads it, and it is never shared across
// organisations (`docs/architecture/work.md` § Sharing a project across its workspace tree).
import { useCallback, useEffect, useState, type JSX } from 'react'

import {
  addProjectShare,
  listProjectShares,
  removeProjectShare,
  type ProjectDetail,
  type ProjectShare,
} from '@/api/work'
import { listWorkspaces, type WorkspaceOut } from '@/api/workspaces'
import { Section } from '@/components/objectPage/settingsLayout'
import { SharedWithList, type SharedWithRow } from '@/components/sharing/SharedWithList'
import { ShareWithPicker, type ShareRecipient } from '@/components/sharing/ShareWithPicker'

/** What a share lets its side do, beside its name. */
function noteFor(s: ProjectShare): string {
  if (s.kind === 'team') return 'its people and agents can read it; its agents do not join it'
  const agents = s.member_agents ?? []
  return agents.length ? `Agents on it: ${agents.join(', ')}` : 'No agents from here yet'
}

export function ProjectShares({
  detail,
  workspace,
  handle,
  onChanged,
  onContent,
}: {
  detail: ProjectDetail
  workspace: string
  handle: string
  onChanged: () => void
  /** Whether it is shared anywhere (the page hides an empty section). */
  onContent?: (has: boolean) => void
}): JSX.Element | null {
  const [shares, setShares] = useState<ProjectShare[]>([])
  const [tree, setTree] = useState<WorkspaceOut[]>([])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [note, setNote] = useState<string | null>(null)

  const load = useCallback(() => {
    listProjectShares(workspace, handle)
      .then(setShares)
      .catch(() => setShares([]))
  }, [workspace, handle])
  useEffect(load, [load])
  useEffect(() => {
    if (!detail.may_edit) return
    listWorkspaces()
      .then(setTree)
      .catch(() => setTree([]))
  }, [detail.may_edit])

  const has = shares.length > 0
  useEffect(() => onContent?.(has), [has, onContent])

  if (!shares.length && !detail.may_edit) return null

  // Only the project's own tree, and not where it already reaches: its workspace, or one above it. The
  // workspaces list holds only the teams the caller is in, so those are the teams offered.
  const own = tree.find((w) => w.slug === workspace)
  const taken = new Set(shares.map((s) => s.workspace))
  const above = new Set<string>()
  for (let cur = own; cur; cur = tree.find((w) => w.slug === cur?.parent)) above.add(cur.slug)
  const choices: ShareRecipient[] =
    own && own.kind !== 'team'
      ? tree
          .filter((w) => w.root === own.root && !above.has(w.slug) && !taken.has(w.slug))
          .map((w) => ({
            kind: w.kind === 'team' ? ('team' as const) : ('workspace' as const),
            id: w.slug,
            name: w.display_name || w.slug,
            group: w.kind === 'team' ? 'Teams' : 'Workspaces',
            detail: w.kind === 'team' ? undefined : w.slug,
          }))
          .sort((a, b) => (a.group === b.group ? 0 : a.group === 'Workspaces' ? -1 : 1))
      : []

  const rows: SharedWithRow[] = shares.map((s) => ({
    key: String(s.id),
    kind: s.kind === 'team' ? 'team' : 'workspace',
    name: s.name || s.workspace,
    note: noteFor(s),
    fixed: !detail.may_edit,
  }))

  const add = async (choice: ShareRecipient) => {
    setBusy(true)
    setError(null)
    setNote(null)
    try {
      await addProjectShare(workspace, handle, choice.id)
      load()
      onChanged()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not share it')
    } finally {
      setBusy(false)
    }
  }

  const remove = async (row: SharedWithRow) => {
    const s = shares.find((x) => String(x.id) === row.key)
    if (!s) return
    setError(null)
    setNote(null)
    try {
      const out = await removeProjectShare(workspace, handle, s.workspace, s.id)
      const removed = out.removed_agents ?? []
      if (removed.length) setNote(`Removed from the project: ${removed.join(', ')}`)
      load()
      onChanged()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not stop sharing')
    }
  }

  return (
    <Section
      id="project-shares"
      title="Shared with"
      description="Other workspaces of this organisation (and the ones below them) and teams that can see this project."
    >
      <div className="space-y-3">
        {(shares.length > 0 || detail.may_edit) && (
          <SharedWithList rows={rows} onRemove={(r) => void remove(r)} disabled={busy} testId="project-shares"
            empty="Not shared with another workspace or team." />
        )}
        {detail.may_edit && (
          <ShareWithPicker
            choices={choices}
            onAdd={(c) => void add(c)}
            disabled={busy}
            label="Share with"
            placeholder="Choose a workspace or team"
            empty={
              own?.kind === 'team'
                ? "A team's project stays in the team: add people to the team instead."
                : 'No other workspace or team of this organisation to share it with.'
            }
            testId="add-share"
          />
        )}
        {note && <p className="text-[12px] text-muted-foreground">{note}</p>}
        {error && <p role="alert" className="text-[12px] text-destructive">{error}</p>}
      </div>
    </Section>
  )
}
