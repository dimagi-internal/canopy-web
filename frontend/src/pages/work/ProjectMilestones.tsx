// A project's milestones: the stops on the way, each a link to its own tasks.
import { useState, type FormEvent, type JSX } from 'react'
import { Link } from 'react-router-dom'
import { Pencil, Trash2 } from 'lucide-react'
import { Button, Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle, Field, IconButton, Input, confirmAction } from 'canopy-ui/ui'
import { errorText } from '@/api/problem'
import { createMilestone, deleteMilestone, updateMilestone, type Milestone } from '@/api/work'
import { DateField } from '@/components/DateField'
import { Td, Th, Tr } from '@/components/DataTable'
import { Section } from '@/components/objectPage/settingsLayout'
import { ProgressBar } from '@/components/work/projectBits'
import { projectPath } from './projectContext'

export function MilestonesSection({
  milestones,
  editable,
  workspace,
  handle,
  onChanged,
  onAdd,
}: {
  milestones: readonly Milestone[]
  editable: boolean
  workspace: string
  handle: string
  onChanged: () => void
  /** Open the "Add a milestone" dialog. */
  onAdd: () => void
}): JSX.Element {
  const [error, setError] = useState<string | null>(null)
  const run = (p: Promise<unknown>) => {
    setError(null)
    p.then(onChanged).catch((err: unknown) => setError(errorText(err, 'Could not save the milestone')))
  }
  const remove = async (m: Milestone) => {
    const yes = await confirmAction({
      title: `Delete the milestone “${m.name}”?`,
      body: m.total > 0 ? `Its ${m.total} ${m.total === 1 ? 'task stays' : 'tasks stay'} on the project, without a milestone.` : undefined,
      action: 'Delete',
      destructive: true,
    })
    if (yes) run(deleteMilestone(workspace, handle, m.id))
  }
  return (
    <Section
      id="project-milestones"
      title="Milestones"
      action={editable && <Button size="sm" variant="outline" onClick={onAdd}>Add a milestone</Button>}
    >
      <div className="overflow-x-auto rounded-lg border border-border bg-card" data-testid="milestone-table">
        <table className="w-full border-collapse text-[13px]">
          <thead className="border-b border-border">
            <Tr head="label">
              <Th density="snug">Milestone</Th>
              <Th density="tight">Progress</Th>
              <Th density="tight">Target</Th>
              {editable && <Th density="tight" weight="inherit" className="w-16"><span className="sr-only">Actions</span></Th>}
            </Tr>
          </thead>
          <tbody>
            {milestones.map((m) => (
              <MilestoneRow
                key={m.id}
                milestone={m}
                editable={editable}
                tasksHref={`${projectPath(workspace, handle, 'tasks')}?milestone=${encodeURIComponent(m.name)}`}
                onRename={(name) => run(updateMilestone(workspace, handle, m.id, { name }))}
                onDate={(target_date) => run(updateMilestone(workspace, handle, m.id, { target_date }))}
                onDelete={() => void remove(m)}
              />
            ))}
          </tbody>
        </table>
      </div>
      {error && <p role="alert" className="mt-2 text-[12px] text-destructive">{error}</p>}
    </Section>
  )
}

function MilestoneRow({
  milestone: m,
  editable,
  tasksHref,
  onRename,
  onDate,
  onDelete,
}: {
  milestone: Milestone
  editable: boolean
  /** Its tasks, on the project's Tasks tab. */
  tasksHref: string
  onRename: (name: string) => void
  onDate: (d: string | null) => void
  onDelete: () => void
}): JSX.Element {
  const [renaming, setRenaming] = useState(false)
  const [draft, setDraft] = useState(m.name)
  return (
    <Tr rule="bottom-last" className="hover:bg-muted/50" data-milestone={m.name}>
      <Td density="snug">
        {renaming ? (
          <input
            autoFocus
            value={draft}
            aria-label="Milestone name"
            onChange={(e) => setDraft(e.target.value)}
            onBlur={() => {
              setRenaming(false)
              if (draft.trim() && draft.trim() !== m.name) onRename(draft.trim())
              else setDraft(m.name)
            }}
            onKeyDown={(e) => {
              if (e.key === 'Enter') (e.target as HTMLInputElement).blur()
              if (e.key === 'Escape') {
                setDraft(m.name)
                setRenaming(false)
              }
            }}
            className="w-full"
          />
        ) : (
          <Link to={tasksHref} className="font-medium text-foreground hover:text-primary hover:underline">
            {m.name}
          </Link>
        )}
        {m.description && <div className="text-[12px] text-muted-foreground">{m.description}</div>}
      </Td>
      <Td density="tight">
        <ProgressBar done={m.done} total={m.total} />
      </Td>
      <Td density="tight">
        <DateField label={`${m.name} target date`} value={m.target_date} disabled={!editable} onChange={onDate} />
      </Td>
      {editable && (
        <Td density="tight" align="right">
          <span className="inline-flex gap-1">
            <IconButton label={`Rename ${m.name}`} onClick={() => setRenaming(true)}>
              <Pencil aria-hidden="true" className="size-3.5" />
            </IconButton>
            <IconButton label={`Delete ${m.name}`} danger onClick={onDelete}>
              <Trash2 aria-hidden="true" className="size-3.5" />
            </IconButton>
          </span>
        </Td>
      )}
    </Tr>
  )
}

export function MilestoneDialog({ open, onOpenChange, workspace, handle, onAdded }: {
  open: boolean
  onOpenChange: (open: boolean) => void
  workspace: string
  handle: string
  onAdded: () => void
}): JSX.Element {
  const [name, setName] = useState('')
  const [target, setTarget] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const submit = (e: FormEvent) => {
    e.preventDefault()
    if (!name.trim() || busy) return
    setBusy(true)
    setError(null)
    createMilestone(workspace, handle, { name: name.trim(), target_date: target || null })
      .then(() => {
        setName('')
        setTarget('')
        onOpenChange(false)
        onAdded()
      })
      .catch((err: unknown) => setError(errorText(err, 'Could not add the milestone')))
      .finally(() => setBusy(false))
  }
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent>
        <form onSubmit={submit} className="flex flex-col gap-4" data-testid="project-milestones-form">
          <DialogHeader>
            <DialogTitle>Add a milestone</DialogTitle>
          </DialogHeader>
          <Field label="Name" error={error}>
            <Input value={name} onChange={(e) => setName(e.target.value)} placeholder="First pilot running" />
          </Field>
          <Field label="Target date" optional>
            <Input type="date" value={target} onChange={(e) => setTarget(e.target.value)} />
          </Field>
          <DialogFooter>
            <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>Cancel</Button>
            <Button type="submit" disabled={busy || !name.trim()}>{busy ? 'Adding…' : 'Add milestone'}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  )
}
