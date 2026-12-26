import type { JSX } from 'react'

import { ROLE_TEXT_CLASS } from './RoleSelect'

/** The app roles one person holds in an app: tick each. At least one stays, since holding none is being out of the
 *  app, which is its own button. A role they hold that the app no longer declares is shown and opens nothing. */
export function AppRolesPicker({ roles, held, onChange, label, disabled = false }: {
  roles: readonly string[]
  held: readonly string[]
  onChange: (next: string[]) => void
  /** Whose roles, for a screen reader. */
  label: string
  disabled?: boolean
}): JSX.Element {
  const gone = held.filter((r) => !roles.includes(r))
  const live = held.filter((r) => roles.includes(r))
  if (roles.length === 1 && !gone.length) return <span className={ROLE_TEXT_CLASS}>{roles[0]}</span>
  return (
    <div role="group" aria-label={label} className="flex flex-wrap gap-x-3 gap-y-1">
      {roles.map((r) => {
        const on = live.includes(r)
        return (
          <label key={r} className="inline-flex items-center gap-1.5 text-sm capitalize">
            <input type="checkbox" checked={on} disabled={disabled || (on && live.length === 1)}
              onChange={() => onChange(roles.filter((x) => (x === r ? !on : live.includes(x))))} />
            {r}
          </label>
        )
      })}
      {gone.length > 0 && <span className="text-xs text-muted-foreground">{gone.join(', ')} (no longer in the app)</span>}
    </div>
  )
}
