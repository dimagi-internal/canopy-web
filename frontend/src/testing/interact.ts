/** Test helpers for interactions that race a loaded CI runner. */
import { expect } from 'vitest'
import { fireEvent, getConfig, screen, waitFor } from '@testing-library/react'

/** `waitFor` for a callback that ACTS on the page (clicks, focuses, sets an attribute) each time it asks.
 *  Plain `waitFor` also asks again on every change to the page, before any timer gets a turn, so a callback that
 *  changes the page and is not satisfied at once asks itself forever: the worker hangs, and neither `waitFor`'s
 *  timeout nor the test's can fire. This one watches an element nothing changes, so it asks every 50 ms only. */
export function actUntil(callback: () => void): Promise<void> {
  return waitFor(callback, {
    container: document.createElement('div'),
    // The page as it was, as `waitFor` prints it, and not the empty element.
    onTimeout: (error) => {
      error.message = getConfig().getElementError(error.message, document.body).message
      return error
    },
  })
}

/** Click a menu's trigger only while it is closed, for a caller that asks again until it is open (`actUntil`).
 *  The mark tells `vitest.setup.ts`, which fails a test that clicks one any other way. */
export function clickClosed(trigger: HTMLElement): void {
  if (trigger.getAttribute('aria-expanded') === 'true') return
  trigger.setAttribute('data-test-opens', '')
  fireEvent.click(trigger)
}

/** Open a Base UI menu/popover trigger and wait until it says it is open. A single click can be
 *  dropped or undone on a busy runner (the popup closes again before it renders), so click
 *  again only while the trigger still reports `aria-expanded="false"` — never toggling it shut. */
export async function openMenu(trigger: HTMLElement): Promise<void> {
  await actUntil(() => {
    clickClosed(trigger)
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

/** Open every share picker (`ShareWithPicker`) on the page, as a person clicking it would. */
function openSharePickers(): void {
  document.querySelectorAll<HTMLInputElement>('input[data-share-with]').forEach((box) => {
    if (box.getAttribute('aria-expanded') !== 'true') fireEvent.focus(box)
  })
}

/** A share picker's choice ("Add agent Eva"), opening the picker first and waiting until it is offered and
 *  enabled: the picker is disabled, and its list closed, while the page is busy. */
export async function shareChoice(name: string): Promise<HTMLElement> {
  let found: HTMLElement | undefined
  await actUntil(() => {
    openSharePickers()
    found = screen.getByRole('option', { name })
    expect((found as HTMLButtonElement).disabled).toBe(false)
  })
  return found as HTMLElement
}

/** The choice if a share picker offers it now, else null. */
export function queryShareChoice(name: string): HTMLElement | null {
  openSharePickers()
  return screen.queryByRole('option', { name })
}
