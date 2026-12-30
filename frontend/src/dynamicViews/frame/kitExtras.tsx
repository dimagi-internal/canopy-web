/** The kit's dialog, money and connect prompt (`kit.tsx` hands them to a page with the rest). */
import { useCallback, useContext, useEffect, useId, useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { Button, Card, Labelled, NavigateContext } from './kit'
import { money } from './money'

const WIDTHS: Record<string, string> = { sm: '24rem', md: '32rem', lg: '48rem' }
const FOCUSABLE = 'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
/** Open dialogs, the newest last: Escape and Tab belong to that one. */
const open: symbol[] = []

/**
 * A dialog over the page. The page draws it while it is open and drops it on `onClose` (the ✕ and Escape).
 *
 * The frame is as tall as its page and the canopy page scrolls it, so "the middle of the window" may be far off
 * screen: it opens in the part of the frame a person can see (an IntersectionObserver on the backdrop says which,
 * across origins), and makes a frame shorter than itself grow.
 */
export function Dialog({ title, onClose, actions, size = 'md', children }: {
  title: ReactNode
  onClose: () => void
  actions?: ReactNode
  size?: 'sm' | 'md' | 'lg'
  children?: ReactNode
}) {
  const titleId = useId()
  const backdrop = useRef<HTMLDivElement>(null)
  const panel = useRef<HTMLDivElement>(null)
  const close = useRef(onClose)
  close.current = onClose
  const [top, setTop] = useState(16)
  const root = document.getElementById('dv-root') ?? document.body

  useLayoutEffect(() => {
    const el = panel.current
    const back = backdrop.current
    if (!el || !back) return
    const me = Symbol('dialog')
    open.push(me)
    const opener = document.activeElement as HTMLElement | null
    const before = root.style.minHeight
    let seen = { top: opener?.getBoundingClientRect().top ?? 0, height: 0 }
    const place = () => {
      const height = el.offsetHeight
      const at = Math.max(16, seen.top + Math.max(16, (seen.height - height) / 3))
      setTop(at)
      // Only a frame that grows with its page can be shorter than the dialog; one that fills its box scrolls it.
      if (window.innerHeight < at + height + 16) root.style.minHeight = `${Math.ceil(at + height + 16)}px`
    }
    place()
    const watch = typeof IntersectionObserver === 'undefined' ? null : new IntersectionObserver((entries) => {
      const r = entries[entries.length - 1].intersectionRect
      watch?.disconnect()
      if (r.height > 0) { seen = { top: r.top, height: r.height }; place() }
    })
    watch?.observe(back)
    const first = el.querySelector<HTMLElement>('[data-dialog-body] :is(input, select, textarea):not([disabled])')
    ;(first ?? el).focus({ preventScroll: true })
    const onKey = (e: KeyboardEvent) => {
      if (open[open.length - 1] !== me) return
      if (e.key === 'Escape') {
        e.preventDefault()
        close.current()
      } else if (e.key === 'Tab') {
        const stops = [...el.querySelectorAll<HTMLElement>(FOCUSABLE)]
        const [from, to] = e.shiftKey ? [stops[0], stops[stops.length - 1]] : [stops[stops.length - 1], stops[0]]
        const inside = el.contains(document.activeElement)
        if (!inside || document.activeElement === from || (e.shiftKey && document.activeElement === el)) {
          e.preventDefault()
          to?.focus()
        }
      }
    }
    document.addEventListener('keydown', onKey)
    return () => {
      watch?.disconnect()
      document.removeEventListener('keydown', onKey)
      open.splice(open.indexOf(me), 1)
      root.style.minHeight = before
      if (opener?.isConnected) opener.focus({ preventScroll: true })
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  return createPortal(
    <div ref={backdrop} className="overflow-auto" style={{ position: 'fixed', inset: 0, zIndex: 50, background: 'oklch(0 0 0 / 0.5)' }}>
      <div ref={panel} role="dialog" aria-modal="true" aria-labelledby={titleId} tabIndex={-1}
        className="rounded-lg border border-border bg-card text-card-foreground shadow-md"
        style={{ position: 'absolute', top, left: 16, right: 16, margin: '0 auto', maxWidth: WIDTHS[size] ?? WIDTHS.md, outline: 'none' }}>
        <header className="flex items-center justify-between gap-2 border-b border-border px-4 py-2">
          <h2 id={titleId} className="text-sm font-semibold">{title}</h2>
          <button type="button" aria-label="Close" className="rounded px-2 py-1 text-sm text-muted-foreground hover:text-foreground" onClick={() => onClose()}>✕</button>
        </header>
        <div data-dialog-body className="p-4">{children}</div>
        {actions && <footer className="flex flex-wrap items-center justify-end gap-2 border-t border-border px-4 py-3">{actions}</footer>}
      </div>
    </div>,
    root,
  )
}

/** An amount, grouped and exact. One that is not an amount shows as it is, never as a guess. */
export function Money({ value, currency, places }: { value: string | number | null | undefined; currency?: string; places?: number }) {
  let shown: string
  try {
    shown = money.format(value, { currency, places })
  } catch {
    shown = String(value)
  }
  return <span className="whitespace-nowrap tabular-nums">{shown}</span>
}

/** Takes an amount as people type one; `onChange` gets plain decimal text ("1234.50"), or null while it is not an amount. */
export function MoneyInput({ label, value, onChange, placeholder, required }: {
  label?: ReactNode
  value?: string | number | null
  onChange?: (value: string | null) => void
  placeholder?: string
  required?: boolean
}) {
  const read = (t: string): { amount: string | null; bad: boolean } => {
    try { return { amount: money.parse(t), bad: false } } catch { return { amount: null, bad: true } }
  }
  const given = value == null ? '' : String(value)
  const [typed, setTyped] = useState(given)
  // The page's own change (a reset, another record) replaces what was typed; its echo of this input's does not.
  const sent = useRef<string>(given)
  useEffect(() => {
    if (given !== sent.current) {
      sent.current = given
      setTyped(given)
    }
  }, [given])
  const { bad } = read(typed)
  const input = useCallback((el: HTMLInputElement | null) => {
    el?.setCustomValidity(bad ? 'Write an amount like 1,234.50' : '')
  }, [bad])
  return (
    <Labelled label={label}>
      <input ref={input} className="w-full tabular-nums" type="text" inputMode="decimal" value={typed} placeholder={placeholder}
        required={required} aria-invalid={bad || undefined}
        onChange={(e) => {
          const { amount } = read(e.target.value)
          setTyped(e.target.value)
          sent.current = amount ?? ''
          onChange?.(amount)
        }} />
    </Labelled>
  )
}

/**
 * What to show when a call to a connected account is refused: the reason and, when connecting (again) would fix it, the
 * button that does. `<ConnectPrompt error={e}/>`, with whatever `canopy.connection` or `canopy.google` rejected with;
 * nothing while there is no error.
 */
export function ConnectPrompt({ error, title = 'Connect your account' }: { error: unknown; title?: ReactNode }) {
  const navigate = useContext(NavigateContext)
  if (!error) return null
  const e = error as { message?: string; connect_url?: string }
  const message = e.message ?? String(error)
  if (!e.connect_url) return <div role="alert" className="text-sm text-destructive">{message}</div>
  return (
    <Card title={title}>
      <p className="mb-3 text-sm text-muted-foreground">{message}</p>
      <Button tone="primary" onClick={() => navigate(e.connect_url as string)}>Connect</Button>
    </Card>
  )
}
