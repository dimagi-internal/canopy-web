import type { JSX } from 'react'
import { Link, type LinkProps } from 'react-router-dom'
import { ArrowLeft } from 'lucide-react'

/** The one way back to the list a page belongs to, above its name: "← Projects". It names
 *  where it goes, never "Back". */
export function BackLink({ children, className = '', ...link }: LinkProps): JSX.Element {
  return (
    <Link
      {...link}
      className={`inline-flex min-h-6 items-center gap-1 rounded text-[12px] text-muted-foreground hover:text-foreground ${className}`}
    >
      <ArrowLeft aria-hidden="true" className="size-3.5" />
      {children}
    </Link>
  )
}
