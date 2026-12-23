import { useState, type FormEvent, type JSX } from 'react'
import { Link } from 'react-router-dom'
import { Button, CopyButton, Input } from 'canopy-ui/ui'

import {
  createProduct, getProductConnection, linkProductSite, listProductKeys, mintProductKey, revokeProductKey,
} from '@/api/products'
import { useLoad } from '@/hooks/useLoad'
import { scopedPath } from '@/lib/scopedLinks'

// How a product reports to canopy, for the people who manage it: the host site whose own signing key speaks for it
// (preferred: canopy holds no secret), or product keys. And adding a product. `docs/architecture/connecting-a-product.md`.

const GUIDE = 'https://github.com/dimagi-internal/canopy-web/blob/main/docs/architecture/connecting-a-product.md'

function when(at: string | null | undefined): string {
  return at ? new Date(at).toLocaleString() : 'never'
}

export function ProductConnection({ product, workspace }: { product: string; workspace: string }): JSX.Element {
  const [open, setOpen] = useState(false)
  return (
    <div>
      <Button size="xs" variant="ghost" aria-expanded={open} onClick={() => setOpen(!open)}>How it reports</Button>
      {open && <Connection product={product} workspace={workspace} />}
    </div>
  )
}

function Connection({ product, workspace }: { product: string; workspace: string }): JSX.Element {
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const [made, setMade] = useState('')
  const { data, error, reload } = useLoad(
    () => Promise.all([getProductConnection(product), listProductKeys(product)]), [product])
  const act = async (run: () => Promise<void>) => {
    setBusy(true); setErr('')
    try { await run(); reload() } catch (e) { setErr((e as Error).message) } finally { setBusy(false) }
  }
  const failed = error && <p className="text-[12px] text-destructive">{error.message}</p>
  if (!data) return failed || <p className="text-[12px] text-muted-foreground">Loading…</p>
  const [c, keys] = data
  if (c.built_in) {
    return (
      <p className="mt-2 rounded-md border border-border p-3 text-[12px] text-muted-foreground" data-testid={`product-connection-${product}`}>
        Built in: Canopy counts its own use every hour, so there is nothing to connect. Last counted: {when(c.last_report_at)}.
      </p>
    )
  }
  const live = keys.filter((k) => !k.revoked_at)
  return (
    <div className="mt-2 space-y-3 rounded-md border border-border p-3 text-[12px]" data-testid={`product-connection-${product}`}>
      <p className="text-muted-foreground">
        Last report: {when(c.last_report_at)}
        {c.last_report_via === 'site' ? ', signed by its host site' : c.last_report_via === 'key' ? ', with a product key' : ''}.{' '}
        <a href={GUIDE} target="_blank" rel="noreferrer" className="text-primary hover:underline">Setup guide</a>
      </p>
      <div className="flex flex-wrap items-center gap-2">
        <label htmlFor={`site-${product}`} className="font-medium text-foreground">Host site</label>
        <select id={`site-${product}`} value={c.site} disabled={busy}
                className="h-7 rounded-md border border-border bg-background px-2 text-foreground"
                onChange={(e) => { const site = e.target.value; void act(() => linkProductSite(product, site)) }}>
          <option value="">None</option>
          {c.sites.map((s) => <option key={s} value={s}>{s}</option>)}
        </select>
        <Link to={scopedPath(workspace, '/settings/host-sites')} className="text-primary hover:underline">Connect a site</Link>
        <span className="w-full text-muted-foreground">
          The product signs its reports with the key this site already has, so there is no secret to share.
        </span>
      </div>
      <div className="space-y-1">
        <div className="flex flex-wrap items-center gap-2">
          <span className="font-medium text-foreground">Product keys</span>
          <Button size="xs" variant="outline" disabled={busy}
                  onClick={() => void act(async () => { setMade((await mintProductKey(product, '')).key) })}>Make a key</Button>
          <span className="text-muted-foreground">For a product that is not a host site.</span>
        </div>
        {made && (
          <p className="flex flex-wrap items-center gap-2 text-foreground">
            <code className="break-all">{made}</code><CopyButton text={made} aria-label="Copy the key" />
            <span className="text-warning">Shown once. Store it in the product’s own secrets.</span>
          </p>
        )}
        <ul className="space-y-1">
          {live.map((k) => (
            <li key={k.id} className="flex flex-wrap items-center gap-2 text-muted-foreground">
              <span>{k.label || `Key ${k.id}`}, made {when(k.created_at)}, last used {when(k.last_used_at)}</span>
              <Button size="xs" variant="ghost" disabled={busy}
                      onClick={() => void act(() => revokeProductKey(product, k.id))}>Revoke</Button>
            </li>
          ))}
        </ul>
      </div>
      {failed}
      {err && <p role="alert" className="text-destructive">{err}</p>}
    </div>
  )
}

/** A product's name as the kebab-case slug it keeps. */
function slugOf(name: string): string {
  return name.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 64)
}

export function AddProduct({ workspace, onAdded }: { workspace: string; onAdded: () => void }): JSX.Element {
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const slug = slugOf(name)
  const add = async (e: FormEvent) => {
    e.preventDefault()
    setBusy(true); setErr('')
    try {
      await createProduct({ workspace, slug, name: name.trim(), description: description.trim() })
      setName(''); setDescription(''); onAdded()
    } catch (x) { setErr((x as Error).message) } finally { setBusy(false) }
  }
  return (
    <form onSubmit={(e) => void add(e)} className="space-y-2 rounded-lg border border-border bg-card p-4 text-[13px]">
      <h2 className="text-[14px] font-semibold text-foreground">Add a product</h2>
      <p className="text-muted-foreground">
        Anything people use, yours or a partner’s. It sends canopy weekly counts for each of its areas, never who.</p>
      <div className="flex flex-wrap items-end gap-2">
        <div className="min-w-[12rem] flex-1">
          <label htmlFor="product-name" className="mb-1 block text-foreground">Name</label>
          <Input id="product-name" required maxLength={100} value={name} onChange={(e) => setName(e.target.value)} />
        </div>
        <div className="min-w-[16rem] flex-[2]">
          <label htmlFor="product-description" className="mb-1 block text-foreground">What it is</label>
          <Input id="product-description" maxLength={500} value={description} onChange={(e) => setDescription(e.target.value)} />
        </div>
        <Button type="submit" disabled={busy || !slug}>Add product</Button>
      </div>
      {slug && <p className="text-[12px] text-muted-foreground">It is known as <code>{slug}</code>, which does not change.</p>}
      {err && <p role="alert" className="text-destructive">{err}</p>}
    </form>
  )
}
