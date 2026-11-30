import type { JSX, ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { Plus } from 'lucide-react'
import { Button, buttonVariants } from 'canopy-ui/ui'
import { cn } from 'canopy-ui/lib'

/**
 * The one create button: "New agent", "New project", "New task", "New session". A small primary
 * button with a +, in the page header's action slot (or an empty state). Given `to` it is a link
 * (a create page: New agent); otherwise a button that opens a dialog or a menu.
 *
 * New session is a menu trigger (`NewChatMenu`), so it renders a `Button` itself; it shares the
 * look through `CREATE_BUTTON` and `CreatePlus`.
 */
export const CREATE_BUTTON = { size: 'sm', variant: 'default' } as const

export function CreatePlus(): JSX.Element {
  return <Plus className="mr-1 h-4 w-4" aria-hidden />
}

export function CreateButton({ to, onClick, title, disabled, className, children, ...rest }: {
  /** A create page: the button is a link to it. */
  to?: string
  onClick?: () => void
  title?: string
  disabled?: boolean
  className?: string
  children: ReactNode
  'data-testid'?: string
}): JSX.Element {
  if (to) {
    return (
      <Link to={to} title={title} className={cn(buttonVariants(CREATE_BUTTON), className)} {...rest}>
        <CreatePlus />
        {children}
      </Link>
    )
  }
  return (
    <Button {...CREATE_BUTTON} type="button" onClick={onClick} title={title} disabled={disabled} className={className} {...rest}>
      <CreatePlus />
      {children}
    </Button>
  )
}
