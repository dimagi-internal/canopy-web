import { useCallback, useEffect, useState, type JSX } from 'react'
import { Button, Switch } from 'canopy-ui/ui'

import {
  allowProductMailAddress,
  listProductMail,
  setProductMail,
  type ProductMailAdminListOut,
  type ProductMailAdminOut,
} from '@/api/mail'
import { errorText } from '../api/problem'

// A product (a website) sending its own automatic mail from this domain: off until an admin
// names the one address it sends from. Canopy keeps no message, so there is none to show.

const REASON: Record<string, string> = { bounced: 'it bounced', complained: 'marked as spam' }

function week(counts: Record<string, number>): string {
  const parts = Object.entries(counts).map(([status, n]) => `${n} ${status}`)
  return parts.length > 0 ? `Last 7 days: ${parts.join(', ')}.` : 'Nothing sent in the last 7 days.'
}

function ProductRow({ workspace, domainId, domainName, most, item, onChange }: {
  workspace: string
  domainId: number
  domainName: string
  most: number
  item: ProductMailAdminOut
  onChange: (next: ProductMailAdminOut) => void
}): JSX.Element {
  const [local, setLocal] = useState(item.local_part)
  const [cap, setCap] = useState(String(Math.min(item.daily_cap, most)))
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function run(fn: () => Promise<ProductMailAdminOut>, fallback: string) {
    setBusy(true)
    setError(null)
    try { onChange(await fn()) } catch (e: unknown) { setError(errorText(e, fallback)) } finally { setBusy(false) }
  }

  const save = (enabled: boolean) => run(() => setProductMail(workspace, domainId, item.slug, {
    enabled, local_part: local.trim().toLowerCase(), daily_cap: Number(cap),
  }), 'Could not save product mail')

  const complete = local.trim() !== '' && Number(cap) >= 1 && Number(cap) <= most
  const changed = item.address !== '' && (local.trim().toLowerCase() !== item.local_part || Number(cap) !== item.daily_cap)

  return (
    <li className="flex flex-col gap-1.5 text-[12px]" data-testid={`product-mail-${item.slug}`}>
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <Switch label={`${item.name} may send mail`} checked={item.enabled} disabled={busy || (!item.enabled && !complete)}
          onCheckedChange={(on) => void save(on)} />
        <span className="font-medium text-foreground">{item.name}</span>
        <label className="inline-flex items-center gap-1 text-muted-foreground">
          sends as
          <input aria-label={`Address ${item.name} sends from`} placeholder="games" value={local}
            onChange={(e) => setLocal(e.target.value)} className="w-32" />
          <span className="font-mono">{`@${domainName}`}</span>
        </label>
        <label className="inline-flex items-center gap-1 text-muted-foreground">
          up to
          <input type="number" min={1} max={most} aria-label={`Messages a day for ${item.name}`} value={cap}
            onChange={(e) => setCap(e.target.value)} className="w-20" />
          a day
        </label>
        {changed && (
          <Button variant="outline" size="xs" disabled={busy || !complete} onClick={() => void save(item.enabled)}>Save</Button>
        )}
      </div>
      {!item.enabled && local.trim() === '' && !item.sends_elsewhere && (
        <p className="text-muted-foreground">Name the address first, then turn it on.</p>
      )}
      {item.sends_elsewhere && <p className="text-muted-foreground">{`It sends as ${item.sends_elsewhere} now. Turn that off first.`}</p>}
      {item.address && <p className="text-muted-foreground">{`${item.sent_today} sent in 24 hours. ${week(item.last_7_days)}`}</p>}
      {item.suppressed.length > 0 && (
        <div>
          <p className="text-foreground-secondary">Not written to any more:</p>
          <ul>
            {item.suppressed.map((s) => (
              <li key={s.id} className="flex flex-wrap items-center gap-2">
                <span className="font-mono text-foreground">{s.address}</span>
                <span className="text-muted-foreground">{REASON[s.reason] ?? s.reason}</span>
                <Button variant="link" size="inline" className="px-2" disabled={busy} aria-label={`Allow ${s.address} again`}
                  onClick={() => void run(() => allowProductMailAddress(workspace, domainId, item.slug, s.id), 'Could not allow the address')}>
                  Allow again
                </Button>
              </li>
            ))}
          </ul>
        </div>
      )}
      {error && <p className="text-destructive" role="alert">{error}</p>}
    </li>
  )
}

export function ProductMail({ workspace, domainId, domainName }: {
  workspace: string
  domainId: number
  domainName: string
}): JSX.Element | null {
  const [list, setList] = useState<ProductMailAdminListOut | null>(null)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(() => {
    listProductMail(workspace, domainId).then(setList)
      .catch((e: unknown) => setError(errorText(e, 'Could not load product mail')))
  }, [workspace, domainId])
  useEffect(load, [load])

  if (error) return <p className="text-[12px] text-destructive" role="alert">{error}</p>
  // Most workspaces have no product: then there is nothing to set.
  if (!list || list.items.length === 0) return null
  return (
    <div data-testid="product-mail">
      <h4 className="text-[11px] font-medium uppercase tracking-wide text-muted-foreground">Product mail</h4>
      <p className="mb-2 mt-1 max-w-3xl text-[12px] text-muted-foreground">
        {`Let a product send its own automatic mail, such as a link to set a password. It always sends from the address you name here, and canopy keeps no copy of what it says. Together, products may send ${list.most} messages a day.`}
      </p>
      <ul className="flex flex-col gap-4">
        {list.items.map((item) => (
          <ProductRow key={item.slug} workspace={workspace} domainId={domainId} domainName={domainName} most={list.most} item={item}
            onChange={(next) => setList({ ...list, items: list.items.map((x) => (x.slug === next.slug ? next : x)) })} />
        ))}
      </ul>
    </div>
  )
}
