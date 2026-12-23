import { useState, type FormEvent, type JSX } from 'react'
import { Link } from 'react-router-dom'
import { Button, confirmAction, CopyButton, Input } from 'canopy-ui/ui'

import {
  createProduct, getProductConnection, linkProductSite, listProductKeys, mintProductKey, revokeProductKey,
  type ProductConnectionOut, type ProductKeyMintedOut, type ProductKeyOut,
} from '@/api/products'
import { Ago } from '@/components/Ago'
import { useLoad } from '@/hooks/useLoad'
import { scopedPath } from '@/lib/scopedLinks'

// How a product reports to canopy, for the people who manage it: the host site whose own signing key speaks for it
// (preferred: canopy holds no secret), or product keys. And adding a product. `docs/architecture/connecting-a-product.md`.

export const SETUP_GUIDE = 'https://github.com/dimagi-internal/canopy-web/blob/main/docs/architecture/connecting-a-product.md'

/** The host site and the keys that speak for a product. `folded` puts them behind a button. */
export function ProductConnection({ product, workspace, folded = false }: {
  product: string; workspace: string; folded?: boolean
}): JSX.Element {
  const [open, setOpen] = useState(!folded)
  // Held here and not in what folds away: canopy never shows a key again.
  const [newKey, setNewKey] = useState<ProductKeyMintedOut | null>(null)
  return (
    <div>
      {folded && (
        <Button size="xs" variant="ghost" aria-expanded={open} onClick={() => setOpen(!open)}>How it reports</Button>
      )}
      {open && <Connection product={product} workspace={workspace} mayMake={newKey === null} onMade={setNewKey} />}
      {newKey && <NewKey made={newKey} onStored={() => setNewKey(null)} />}
    </div>
  )
}

function NewKey({ made, onStored }: { made: ProductKeyMintedOut; onStored: () => void }): JSX.Element {
  return (
    <div className="mt-2 space-y-2 rounded-md border border-warning/30 bg-warning/10 p-3 text-[12px] text-foreground"
         data-testid="new-product-key">
      <p role="status">The new key for {made.label}. Canopy shows it only this once, so store it there now.</p>
      <p className="flex flex-wrap items-center gap-2">
        <code className="break-all">{made.key}</code><CopyButton text={made.key} aria-label="Copy the key" />
      </p>
      <Button size="xs" variant="outline" onClick={onStored}>I have stored it</Button>
    </div>
  )
}

const VIA: Record<ProductConnectionOut['last_report_via'], string> = {
  '': '', site: ', signed by its host site', key: ', with a product key', built_in: '',
}

function Connection({ product, workspace, mayMake, onMade }: {
  product: string; workspace: string
  /** False while a new key is still on screen, waiting to be stored. */
  mayMake: boolean
  onMade: (key: ProductKeyMintedOut) => void
}): JSX.Element {
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')
  const { data, error, reload } = useLoad(
    () => Promise.all([getProductConnection(product), listProductKeys(product)]), [product])
  const act = async (run: () => Promise<void>) => {
    setBusy(true); setErr('')
    try { await run(); reload() } catch (e) { setErr((e as Error).message) } finally { setBusy(false) }
  }
  const failed = error && <p role="alert" className="text-[12px] text-destructive">{error.message}</p>
  if (!data) return failed || <p className="text-[12px] text-muted-foreground">Loading…</p>
  const [c, keys] = data
  if (c.built_in) {
    return (
      <p className="mt-2 rounded-md border border-border p-3 text-[12px] text-muted-foreground" data-testid={`product-connection-${product}`}>
        Built in: Canopy counts its own use every hour, so there is nothing to connect. Last counted: <Ago at={c.last_report_at} />.
      </p>
    )
  }
  return (
    <div className="mt-2 space-y-3 rounded-md border border-border p-3 text-[12px]" data-testid={`product-connection-${product}`}>
      <p className="text-muted-foreground">
        Last report: <Ago at={c.last_report_at} />{VIA[c.last_report_via]}.{' '}
        <a href={SETUP_GUIDE} target="_blank" rel="noreferrer" className="text-primary hover:underline">Setup guide</a>
      </p>
      <div className="flex flex-wrap items-center gap-2">
        <label htmlFor={`site-${product}`} className="font-medium text-foreground">Host site</label>
        <select id={`site-${product}`} value={c.site} disabled={busy}
                onChange={(e) => { const site = e.target.value; void act(() => linkProductSite(product, site)) }}>
          <option value="">None</option>
          {c.sites.map((s) => <option key={s} value={s}>{s}</option>)}
        </select>
        <Link to={scopedPath(workspace, '/settings/host-sites')} className="text-primary hover:underline">Connect a site</Link>
        <span className="w-full text-muted-foreground">
          The product signs its reports with the key this site already has, so there is no secret to share.
        </span>
      </div>
      <div className="space-y-2">
        <p className="text-muted-foreground">
          <span className="font-medium text-foreground">Product keys</span> For a product that is not a host site.</p>
        <LiveKeys keys={keys.filter((k) => !k.revoked_at)} busy={busy}
                  onRevoke={(k) => void act(() => revokeProductKey(product, k.id))} />
        {mayMake && (
          <MakeKey product={product} busy={busy}
                   onMake={(label) => void act(async () => onMade(await mintProductKey(product, label)))} />
        )}
      </div>
      {failed}
      {err && <p role="alert" className="text-destructive">{err}</p>}
    </div>
  )
}

function LiveKeys({ keys, busy, onRevoke }: {
  keys: readonly ProductKeyOut[]; busy: boolean; onRevoke: (k: ProductKeyOut) => void
}): JSX.Element {
  const revoke = async (k: ProductKeyOut, name: string) => {
    if (await confirmAction({ title: `Revoke ${name}?`, body: 'Reports sent with it are refused immediately.', action: 'Revoke', destructive: true })) onRevoke(k)
  }
  return (
    <ul className="space-y-1">
      {keys.map((k) => {
        const name = k.label || `Key ${k.id}`
        return (
          <li key={k.id} className="flex flex-wrap items-center gap-2 text-muted-foreground">
            <span><span className="text-foreground">{name}</span>, made <Ago at={k.created_at} />, last used <Ago at={k.last_used_at} /></span>
            <Button size="xs" variant="ghost" disabled={busy} aria-label={`Revoke ${name}`} onClick={() => revoke(k, name)}>Revoke</Button>
          </li>
        )
      })}
    </ul>
  )
}

function MakeKey({ product, busy, onMake }: {
  product: string; busy: boolean; onMake: (label: string) => void
}): JSX.Element {
  const [label, setLabel] = useState('')
  const make = (e: FormEvent) => { e.preventDefault(); onMake(label.trim()) }
  return (
    <form onSubmit={make} className="flex flex-wrap items-center gap-2">
      <label htmlFor={`key-${product}`} className="text-foreground">Where the key will live</label>
      <Input id={`key-${product}`} required maxLength={100} value={label} placeholder="Production secrets"
             className="h-8 w-56 text-[12px]" onChange={(e) => setLabel(e.target.value)} />
      <Button type="submit" size="xs" variant="outline" disabled={busy || !label.trim()}>Make a key</Button>
    </form>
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
