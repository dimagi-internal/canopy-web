import { useState, type FormEvent, type JSX } from 'react'
import { Button, confirmAction, Dialog, DialogContent, DialogTitle, Input, Textarea } from 'canopy-ui/ui'

import { editArea, listAreaChanges, retireArea, type AreaChangeOut, type PulseProductAreaOut } from '@/api/products'
import { Ago } from '@/components/Ago'
import { useLoad } from '@/hooks/useLoad'

// Changing a product's list of areas, and what was changed in it. An owner's word stands over the product's own manifest.

/** Change one area of a product, or retire it. */
export function EditArea({ product, a, onClose, onDone }: {
  product: string; a: PulseProductAreaOut; onClose: () => void; onDone: () => void
}): JSX.Element {
  const [name, setName] = useState(a.name)
  const [description, setDescription] = useState(a.description)
  const [kind, setKind] = useState(a.kind)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const act = async (run: () => Promise<void>) => {
    setBusy(true); setErr('')
    try { await run(); onDone() } catch (e) { setErr((e as Error).message); setBusy(false) }
  }
  const save = (e: FormEvent) => {
    e.preventDefault()
    // Only what changed: a field left alone keeps following the product's own list.
    void act(() => editArea(product, a.key, {
      ...(name.trim() !== a.name && { name: name.trim() }),
      ...(description.trim() !== a.description && { description: description.trim() }),
      ...(kind !== a.kind && { kind }),
    }))
  }
  return (
    <Dialog open onOpenChange={(o) => { if (!o) onClose() }}>
      <DialogContent aria-modal="true" className="block w-[calc(100%-2rem)] max-w-lg bg-card p-4 text-[13px]">
        <DialogTitle className="text-[14px]">Edit {a.name}</DialogTitle>
        <form onSubmit={save} className="mt-3 space-y-3">
          <p className="text-muted-foreground">
            What you change stays as you put it; the rest keeps following the product’s own list.</p>
          <div>
            <label htmlFor="area-name" className="mb-1 block text-foreground">Name</label>
            <Input id="area-name" required maxLength={100} value={name} onChange={(e) => setName(e.target.value)} />
          </div>
          <div>
            <label htmlFor="area-description" className="mb-1 block text-foreground">What it is</label>
            <Textarea id="area-description" maxLength={500} rows={3} value={description} onChange={(e) => setDescription(e.target.value)} />
          </div>
          <div>
            <label htmlFor="area-kind" className="mb-1 block text-foreground">Judged by</label>
            <select id="area-kind" value={kind} onChange={(e) => setKind(e.target.value as typeof kind)} className="w-full">
              <option value="feature">How it is used (a feature)</option>
              <option value="foundation">Whether it works (a foundation the others stand on)</option>
            </select>
          </div>
          {err && <p role="alert" className="text-destructive">{err}</p>}
          <div className="flex flex-wrap items-center gap-2">
            <Button type="submit" size="sm" disabled={busy || !name.trim()}>Save</Button>
            <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={onClose}>Cancel</Button>
            <Button type="button" size="sm" variant="ghost" className="ml-auto text-destructive" disabled={busy}
                    onClick={async () => { if (await confirmAction({ title: `Retire ${a.name}?`, body: 'Its numbers are kept, but it leaves this list and its key is not used again.', action: 'Retire', destructive: true })) void act(() => retireArea(product, a.key)) }}>
              Retire this area
            </Button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  )
}

const DID: Record<string, string> = {
  created: 'added', edited: 'changed', retired: 'retired', restored: 'brought back',
  proposed: 'proposed', confirmed: 'confirmed', rejected: 'rejected',
}

/** Who made a change, in words: a person, an agent for a person, or the product's own list. */
export function changedBy(c: AreaChangeOut): string {
  if (c.agent) return c.by_for ? `${c.agent}, for ${c.by_for}` : c.agent
  return c.by || 'the product’s own list'
}

/** What one change altered, in words; '' when it added or retired the whole area. */
export function whatChanged(c: AreaChangeOut): string {
  const before = c.before as Record<string, unknown> | null, after = c.after as Record<string, unknown> | null
  if (c.action !== 'edited' || !before || !after) return ''
  const fields = ['name', 'description', 'kind', 'matchers', 'evidence'].filter((f) => JSON.stringify(before[f]) !== JSON.stringify(after[f]))
  return fields.map((f) => (f === 'name' ? `name, was “${String(before.name)}”`
    : f === 'kind' ? `now a ${String(after.kind)}` : f === 'matchers' ? 'the code and pages it covers' : f)).join('; ')
}

export function AreaHistory({ product, edits }: {
  product: string
  /** How many times the areas were changed on this page: each one reads the history again. */
  edits: number
}): JSX.Element {
  const [open, setOpen] = useState(false)
  return (
    <div>
      <Button size="xs" variant="ghost" aria-expanded={open} onClick={() => setOpen(!open)}>What changed in this list</Button>
      {open && <Changes product={product} edits={edits} />}
    </div>
  )
}

function Changes({ product, edits }: { product: string; edits: number }): JSX.Element {
  const { data, error } = useLoad(() => listAreaChanges(product), [product, edits], { keepData: true })
  if (error) return <p className="text-[12px] text-destructive">{error.message}</p>
  if (!data) return <p className="text-[12px] text-muted-foreground">Loading…</p>
  if (data.length === 0) return <p className="text-[12px] text-muted-foreground">Nothing yet.</p>
  return (
    <ul className="mt-2 max-h-80 space-y-1 overflow-y-auto rounded-md border border-border p-3 text-[12px] text-muted-foreground"
        data-testid={`area-history-${product}`}>
      {data.map((c, i) => {
        const name = String((c.after ?? c.before ?? {})['name'] ?? c.area_key), what = whatChanged(c)
        return (
          <li key={`${c.at}-${c.area_key}-${i}`}>
            <span className="text-foreground">{name}</span> {DID[c.action] ?? c.action}{what && ` (${what})`} by {changedBy(c)}, <Ago at={c.at} />
          </li>
        )
      })}
    </ul>
  )
}
