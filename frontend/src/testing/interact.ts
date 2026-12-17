/** Test helpers for interactions that race a loaded CI runner. */
import { expect } from 'vitest'
import { fireEvent, waitFor } from '@testing-library/react'

/** Open a Base UI menu/popover trigger and wait until it says it is open. A single click can be
 *  dropped or undone on a busy runner (the popup closes again before it renders), so click
 *  again only while the trigger still reports `aria-expanded="false"` — never toggling it shut. */
export async function openMenu(trigger: HTMLElement): Promise<void> {
  await waitFor(() => {
    if (trigger.getAttribute('aria-expanded') !== 'true') fireEvent.click(trigger)
    expect(trigger.getAttribute('aria-expanded')).toBe('true')
  })
}

/** Wait until a control a component disables while it is busy (saving, then refetching) is
 *  enabled again. A mock having been called does not mean the component is idle: clicking a
 *  disabled control does nothing, and the next `waitFor` times out. */
export async function enabled<T extends HTMLElement>(el: T): Promise<T> {
  await waitFor(() => expect((el as unknown as HTMLButtonElement).disabled).toBe(false))
  return el
}
