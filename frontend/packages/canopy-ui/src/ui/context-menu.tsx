import {
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ComponentProps,
  type KeyboardEvent as ReactKeyboardEvent,
  type ReactNode,
} from 'react'

import { cn } from '../lib/cn'

/** A menu opened at a point (a right-click, a long press) rather than from a button. The
 *  page holds the point and renders this while it is open. Kept on screen; closed by a
 *  press away, Escape, or leaving the window. The arrow keys move between its items. A menu
 *  under a button is a `DropdownMenu`. */
function ContextMenu({
  x,
  y,
  title,
  onDismiss,
  className,
  children,
  ...props
}: Omit<ComponentProps<'div'>, 'title' | 'role' | 'style'> & {
  x: number
  y: number
  /** What was pressed, above the items. */
  title?: string
  onDismiss: () => void
  children: ReactNode
}) {
  const ref = useRef<HTMLDivElement>(null)
  const [pos, setPos] = useState({ left: x, top: y })

  // Again whenever the items change: an opened submenu makes it taller.
  useLayoutEffect(() => {
    const el = ref.current
    if (!el) return
    const { width, height } = el.getBoundingClientRect()
    const left = Math.max(4, Math.min(x, window.innerWidth - width - 4))
    const top = Math.max(4, Math.min(y, window.innerHeight - height - 4))
    setPos((p) => (p.left === left && p.top === top ? p : { left, top }))
  }, [x, y, children])

  useEffect(() => {
    const before = document.activeElement
    ref.current?.focus({ preventScroll: true })
    return () => {
      if (before instanceof HTMLElement && before.isConnected) before.focus({ preventScroll: true })
    }
  }, [])

  useEffect(() => {
    const away = (e: Event) => {
      if (ref.current && e.target instanceof Node && ref.current.contains(e.target)) return
      onDismiss()
    }
    const key = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onDismiss()
    }
    // Armed on the next tick: React flushes this effect while the opening contextmenu event
    // is still bubbling, so a listener added now would see that same event reach `document`
    // and close the menu it just opened.
    const arm = window.setTimeout(() => {
      document.addEventListener('mousedown', away)
      document.addEventListener('contextmenu', away)
      document.addEventListener('keydown', key)
      window.addEventListener('blur', onDismiss)
      window.addEventListener('resize', onDismiss)
    }, 0)
    return () => {
      window.clearTimeout(arm)
      document.removeEventListener('mousedown', away)
      document.removeEventListener('contextmenu', away)
      document.removeEventListener('keydown', key)
      window.removeEventListener('blur', onDismiss)
      window.removeEventListener('resize', onDismiss)
    }
  }, [onDismiss])

  const onKeyDown = (e: ReactKeyboardEvent) => {
    if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(e.key)) return
    const items = [...(ref.current?.querySelectorAll<HTMLElement>('[role="menuitem"]:not([disabled])') ?? [])]
    if (!items.length) return
    e.preventDefault()
    const at = items.indexOf(document.activeElement as HTMLElement)
    const to =
      e.key === 'Home' ? 0
        : e.key === 'End' ? items.length - 1
          : e.key === 'ArrowDown' ? (at + 1) % items.length
            : (Math.max(at, 0) - 1 + items.length) % items.length
    items[to].focus()
  }

  return (
    <div
      ref={ref}
      role="menu"
      tabIndex={-1}
      aria-label={title}
      data-slot="context-menu"
      style={{ left: pos.left, top: pos.top }}
      className={cn('fixed z-50 w-60 rounded-md border border-border bg-popover p-1 text-popover-foreground shadow-lg outline-none', className)}
      onContextMenu={(e) => e.preventDefault()}
      onKeyDown={onKeyDown}
      {...props}
    >
      {title && (
        <div className="truncate px-2 pb-1 pt-0.5 text-[11px] text-muted-foreground" title={title}>
          {title}
        </div>
      )}
      {children}
    </div>
  )
}

function ContextMenuItem({ danger = false, className, ...props }: ComponentProps<'button'> & { danger?: boolean }) {
  return (
    <button
      type="button"
      role="menuitem"
      tabIndex={-1}
      data-slot="context-menu-item"
      className={cn(
        'flex min-h-10 w-full items-center gap-2 rounded px-2 py-1 text-left text-[13px] outline-none disabled:cursor-default disabled:opacity-40 sm:min-h-0',
        danger
          ? 'text-destructive enabled:hover:bg-destructive/10 focus:bg-destructive/10'
          : 'text-foreground enabled:hover:bg-muted focus:bg-muted',
        className,
      )}
      {...props}
    />
  )
}

const ContextMenuSeparator = () => <div role="separator" className="my-1 h-px bg-border" />

export { ContextMenu, ContextMenuItem, ContextMenuSeparator }
