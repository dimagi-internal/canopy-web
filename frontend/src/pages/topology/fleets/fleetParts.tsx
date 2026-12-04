import { useState, type JSX, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { cn } from 'canopy-ui/lib'
import { Button, buttonVariants, Dialog, DialogContent, DialogDescription, DialogTitle } from 'canopy-ui/ui'

import { scopedPath } from '@/lib/scopedLinks'

/** "Fleets / dimagi / 0647a7c4", the last one the page you are on. */
export function FleetTrail({ workspace, fleet, machine }: {
  workspace: string
  fleet?: { id: string; name: string }
  machine?: string
}): JSX.Element {
  const base = scopedPath(workspace, '/settings/topology/fleets')
  return (
    <nav aria-label="Where you are" className="mb-2 text-[12px] text-muted-foreground">
      <Link to={base} className="hover:underline">Fleets</Link>
      {fleet && <> / {machine ? <Link to={`${base}/${fleet.id}`} className="hover:underline">{fleet.name}</Link> : fleet.name}</>}
      {machine && <> / {machine}</>}
    </nav>
  )
}

/** A link that looks like a button: it goes somewhere, it does nothing. `href` leaves the app. */
export function LinkButton({ to, href, variant = 'outline', children }: {
  to?: string
  href?: string
  variant?: 'default' | 'outline'
  children: ReactNode
}): JSX.Element {
  const className = cn(buttonVariants({ variant, size: 'sm' }))
  return href ? <a href={href} className={className}>{children}</a> : <Link to={to ?? '.'} className={className}>{children}</Link>
}

/** Something only a person can settle, with the one thing to do about it. */
export function WaitingRow({ title, children, action }: { title: string; children: ReactNode; action?: ReactNode }): JSX.Element {
  return (
    <div className="flex flex-wrap items-center gap-x-4 gap-y-2 rounded-lg border border-warning/30 bg-warning/10 px-4 py-3">
      <div className="min-w-0 flex-1 basis-72">
        <p className="text-[13px] font-medium text-foreground">
          <span className="text-warning">Waiting on you:</span> {title}
        </p>
        <p className="mt-0.5 break-words text-[12.5px] text-foreground-secondary">{children}</p>
      </div>
      {action}
    </div>
  )
}

/** A button that says what it will do and asks once before it does it. */
export function ConfirmButton({ label, title, children, confirm, onConfirm, variant = 'outline', disabled }: {
  label: string
  title: string
  children: ReactNode
  confirm: string
  onConfirm: () => Promise<unknown>
  variant?: 'outline' | 'ghost'
  disabled?: boolean
}): JSX.Element {
  const [open, setOpen] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  async function go() {
    setBusy(true)
    setError('')
    try {
      await onConfirm()
      setOpen(false)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Something went wrong')
    } finally {
      setBusy(false)
    }
  }
  return (
    <>
      <Button type="button" size="sm" variant={variant} disabled={disabled} onClick={() => { setError(''); setOpen(true) }}>
        {label}
      </Button>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent className="block w-[calc(100%-2rem)] max-w-lg bg-card p-5">
          <DialogTitle className="text-base font-semibold">{title}</DialogTitle>
          <DialogDescription className="mt-2 text-[13px] text-foreground-secondary">{children}</DialogDescription>
          {error && <p role="alert" className="mt-3 text-[13px] text-destructive">{error}</p>}
          <div className="mt-4 flex justify-end gap-2">
            <Button type="button" size="sm" variant="ghost" onClick={() => setOpen(false)}>Not now</Button>
            <Button type="button" size="sm" disabled={busy} onClick={() => void go()}>{confirm}</Button>
          </div>
        </DialogContent>
      </Dialog>
    </>
  )
}
