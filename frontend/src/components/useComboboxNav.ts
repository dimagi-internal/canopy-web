import { useState, type KeyboardEvent } from 'react'

/** The keys every type-to-narrow picker answers to (`ShareWithPicker`, `AddPeoplePicker`), so they all behave
 *  alike: Down opens the list and moves down, Up moves up, Enter picks the highlighted one (it never submits
 *  what was typed), Escape closes. `onKeyDown` says whether it used the key, so a caller can add its own
 *  (Backspace to drop the last one picked). */
export function useComboboxNav<T>(items: readonly T[], pick: (item: T) => void) {
  const [open, setOpen] = useState(false)
  const [rawActive, setActive] = useState(0)
  const active = Math.min(rawActive, Math.max(items.length - 1, 0))

  const onKeyDown = (e: KeyboardEvent<HTMLInputElement>): boolean => {
    switch (e.key) {
      case 'ArrowDown':
        e.preventDefault()
        if (open) setActive(Math.min(active + 1, Math.max(items.length - 1, 0)))
        setOpen(true)
        return true
      case 'ArrowUp':
        e.preventDefault()
        setActive(Math.max(active - 1, 0))
        return true
      case 'Enter':
        e.preventDefault()
        if (open && items[active] !== undefined) pick(items[active])
        return true
      case 'Escape':
        if (!open) return false
        e.preventDefault()
        setOpen(false)
        return true
      default:
        return false
    }
  }

  return { open, setOpen, active, setActive, onKeyDown }
}
