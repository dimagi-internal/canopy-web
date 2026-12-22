import { useState, type FormEvent, type JSX } from 'react'
import { Button, Dialog, DialogContent, DialogTitle, Input, Textarea } from 'canopy-ui/ui'

import {
  editArea, listAreaChanges, retireArea, type AreaChangeOut, type PulseProductAreaOut, type PulseProductOut,
} from '@/api/products'
import { Td, Th } from '@/components/DataTable'
import { useLoad } from '@/hooks/useLoad'
import { relativeAge } from '@/lib/relativeAge'
import { Sparkline } from './PulseLens'
import { formatValue, weekLabel } from './pulseMath'

// A product's areas for one week, in two tables with one set of columns: its FEATURES, read by who uses them, and the
// FOUNDATIONS they stand on (sign-in, agent access), read by whether they work. The list comes from the product's own
// manifest and takes effect at once; an owner may change an area here, and their word stands over the manifest's.

const FLAG = { spike: 'Spike', growth: 'Growing', drop: 'Drop', failing: 'Failing more' } as const
type Kind = PulseProductAreaOut['kind']
const GROUPS: { kind: Kind; title: string; help: string }[] = [
  { kind: 'feature', title: 'Features', help: 'What people choose to use.' },
  { kind: 'foundation', title: 'Foundations', help: 'What the features stand on: judged by whether it works, not by how much it is used.' },
]

/** The share of an area's use in week `at` that was agents, 0-100; null where the product does not tell them apart. */
export function agentShare(u: PulseProductAreaOut['usage'], at: number): number | null {
  const people = u?.by_people[at], agents = u?.by_agents[at]
  if (people == null || agents == null || people + agents === 0) return null
  return Math.round((100 * agents) / (people + agents))
}

/** Errors per 100 uses in week `at`; null where either was not counted. */
export function errorRate(u: PulseProductAreaOut['usage'], at: number): number | null {
  const errors = u?.errors[at], work = u?.work[at]
  return errors == null || !work ? null : Math.round((1000 * errors) / work) / 10
}

export function ProductAreas({ p, at, since, onChanged }: {
  p: PulseProductOut; at: number
  /** The start of the oldest week a flag is still news from. */
  since: string
  onChanged: () => void
}): JSX.Element {
  const [editing, setEditing] = useState<PulseProductAreaOut | null>(null)
  const groups = GROUPS.map((g) => ({ ...g, areas: p.areas.filter((a) => a.kind === g.kind) })).filter((g) => g.areas.length > 0)
  return (
    <>
      {groups.map((g) => (
        <div key={g.kind} className="overflow-x-auto" data-testid={`pulse-areas-${p.slug}-${g.kind}`}>
          <h3 className="text-[13px] font-medium text-foreground">
            {g.title} <span className="font-normal text-muted-foreground">{g.help}</span>
          </h3>
          <table className="w-full min-w-[760px] table-fixed text-[12px] [&_td]:pr-3 [&_th]:pr-3">
            <thead className="text-left text-muted-foreground">
              <tr>
                <Th density="none">Area</Th>
                <Th density="none" align="right" className="w-[72px]">Use</Th>
                <Th density="none" align="right" className="w-[76px]">{g.kind === 'feature' ? 'By agents' : ''}</Th>
                <Th density="none" align="right" className="w-[64px]">{g.kind === 'feature' ? 'People' : 'Errors'}</Th>
                <Th density="none" align="right" className="w-[76px]">{g.kind === 'feature' ? 'Top share' : 'Failed'}</Th>
                <Th density="none" className="w-[108px]">{g.kind === 'feature' ? 'Weeks' : 'Errors by week'}</Th>
                <Th density="none" className="w-[150px]"><span className="sr-only">Flag</span></Th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {g.areas.map((a) => (
                <AreaRow key={a.key} a={a} at={at} since={since} reported={p.reports[at]?.state !== 'none'}
                         onEdit={p.may_manage ? () => setEditing(a) : undefined} />
              ))}
            </tbody>
          </table>
        </div>
      ))}
      {editing && (
        <EditArea product={p.slug} a={editing} onClose={() => setEditing(null)}
                  onDone={() => { setEditing(null); onChanged() }} />
      )}
    </>
  )
}

const share = (v: number | null | undefined): string => (v == null ? '—' : formatValue(v, 'percent'))

function AreaRow({ a, at, since, reported, onEdit }: {
  a: PulseProductAreaOut; at: number; since: string; reported: boolean; onEdit?: () => void
}): JSX.Element {
  const u = a.usage
  const feature = a.kind === 'feature'
  const flag = u?.flags.findLast((f) => f.week >= since)
  const count = (v: number | null | undefined) => (v == null || !reported ? '—' : v.toLocaleString())
  const weeks = feature ? u?.work : u?.errors
  return (
    <tr data-testid={`pulse-product-area-${a.key}`} className="group">
      <Td density="cozy" tone="foreground">
        <div className="flex items-baseline gap-2">
          {a.name}
          {onEdit && (
            <button type="button" onClick={onEdit} aria-label={`Edit ${a.name}`}
                    className="text-[11px] text-muted-foreground underline sm:opacity-0 sm:group-hover:opacity-100 sm:focus-visible:opacity-100">
              Edit
            </button>
          )}
        </div>
        <div className="text-[11px] text-muted-foreground">{a.description}</div>
      </Td>
      <Td density="none" numeric align="right" title={u?.unit}>{count(u?.work[at])}</Td>
      <Td density="none" numeric align="right">{feature ? share(agentShare(u, at)) : ''}</Td>
      <Td density="none" numeric align="right">{count(feature ? u?.people[at] : u?.errors[at])}</Td>
      <Td density="none" numeric align="right">{share(feature ? u?.top_share_pct[at] : errorRate(u, at))}</Td>
      <Td density="none">{weeks ? <Sparkline values={weeks.slice(0, at + 1)} label={a.name} /> : null}</Td>
      <Td density="none">
        {flag && (
          <span className={flag.kind === 'drop' ? 'text-muted-foreground' : flag.kind === 'failing' ? 'text-destructive' : 'text-warning'}
                title={flag.kind === 'failing' ? `${flag.value} errors per 100 uses, against ${flag.baseline}` : `Against a baseline of ${flag.baseline}`}>
            {FLAG[flag.kind]}, {weekLabel({ start: flag.week, end: flag.week, partial: false })}
          </span>
        )}
      </Td>
    </tr>
  )
}

function EditArea({ product, a, onClose, onDone }: {
  product: string; a: PulseProductAreaOut; onClose: () => void; onDone: () => void
}): JSX.Element {
  const [name, setName] = useState(a.name)
  const [description, setDescription] = useState(a.description)
  const [kind, setKind] = useState<Kind>(a.kind)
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
            <select id="area-kind" value={kind} onChange={(e) => setKind(e.target.value as Kind)} className="w-full">
              <option value="feature">How it is used (a feature)</option>
              <option value="foundation">Whether it works (a foundation the others stand on)</option>
            </select>
          </div>
          {err && <p role="alert" className="text-destructive">{err}</p>}
          <div className="flex flex-wrap items-center gap-2">
            <Button type="submit" size="sm" disabled={busy || !name.trim()}>Save</Button>
            <Button type="button" size="sm" variant="ghost" disabled={busy} onClick={onClose}>Cancel</Button>
            <Button type="button" size="sm" variant="ghost" className="ml-auto text-destructive" disabled={busy}
                    onClick={() => { if (window.confirm(`Retire ${a.name}? Its numbers are kept, but it leaves this list and its key is not used again.`)) void act(() => retireArea(product, a.key)) }}>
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

export function AreaHistory({ product }: { product: string }): JSX.Element {
  const [open, setOpen] = useState(false)
  return (
    <div>
      <Button size="xs" variant="ghost" aria-expanded={open} onClick={() => setOpen(!open)}>What changed in this list</Button>
      {open && <Changes product={product} />}
    </div>
  )
}

function Changes({ product }: { product: string }): JSX.Element {
  const { data, error } = useLoad(() => listAreaChanges(product), [product])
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
            <span className="text-foreground">{name}</span> {DID[c.action] ?? c.action}{what && ` (${what})`} by {changedBy(c)}, {relativeAge(c.at)}
          </li>
        )
      })}
    </ul>
  )
}
