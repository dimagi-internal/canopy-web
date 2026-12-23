import { useLayoutEffect, useRef, useState, type ReactNode } from 'react'

import { cn } from '../lib/cn'

/** Long content cut to `lines` with "Show all" under it, which appears only when something
 *  is hidden. For words a person wrote of any length (an update, a goal) on a page where
 *  they are one part among several. */
function Clamp({ lines = 6, children, className, more = 'Show all', less = 'Show less' }: {
  lines?: number
  children: ReactNode
  className?: string
  more?: string
  less?: string
}) {
  const box = useRef<HTMLDivElement>(null)
  const [open, setOpen] = useState(false)
  const [cut, setCut] = useState(false)
  useLayoutEffect(() => {
    const el = box.current
    if (!el || open) return
    const measure = () => setCut(el.scrollHeight > el.clientHeight + 1)
    measure()
    if (typeof ResizeObserver === 'undefined') return
    const watch = new ResizeObserver(measure)
    watch.observe(el)
    return () => watch.disconnect()
  }, [open, lines, children])
  return (
    <div data-slot="clamp" className={className}>
      <div
        ref={box}
        className={cn(!open && 'overflow-hidden')}
        // A height, not `line-clamp`: that hides nothing inside nested blocks (lists, paragraphs).
        style={open ? undefined : { maxHeight: `${lines * 1.6}em` }}
      >
        {children}
      </div>
      {(cut || open) && (
        <button
          type="button"
          aria-expanded={open}
          onClick={() => setOpen((on) => !on)}
          className="mt-1 rounded py-1 text-[12px] font-medium text-primary hover:underline"
        >
          {open ? less : more}
        </button>
      )}
    </div>
  )
}

export { Clamp }
