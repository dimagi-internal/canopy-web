// @vitest-environment jsdom
import { afterEach, expect, it } from 'vitest'
import { useEffect, useState } from 'react'
import { cleanup, configure, render } from '@testing-library/react'
import { DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuTrigger } from 'canopy-ui/ui'
import { openMenu, shareChoice } from './interact'

function closedTrigger(onClick?: (b: HTMLElement) => void): HTMLElement {
  const b = document.createElement('button')
  b.setAttribute('aria-haspopup', 'menu')
  b.setAttribute('aria-expanded', 'false')
  if (onClick) b.addEventListener('click', () => onClick(b))
  document.body.append(b)
  return b
}

afterEach(() => {
  configure({ asyncUtilTimeout: 5000 })
  cleanup()
  document.body.replaceChildren()
})

it('opens a menu that answers a click only later', async () => {
  const b = closedTrigger((el) => setTimeout(() => el.setAttribute('aria-expanded', 'true'), 0))
  await openMenu(b)
  expect(b.getAttribute('aria-expanded')).toBe('true')
})

it('fails, and does not hang, on a menu that never opens', async () => {
  configure({ asyncUtilTimeout: 300 })
  const b = closedTrigger((el) => el.toggleAttribute('data-pressed'))
  await expect(openMenu(b)).rejects.toThrow(/to be 'true'[\s\S]*aria-haspopup/)
})

it('fails, and does not hang, on a share picker that never offers the choice', async () => {
  configure({ asyncUtilTimeout: 300 })
  const box = document.createElement('input')
  box.setAttribute('data-share-with', '')
  box.addEventListener('focus', () => box.toggleAttribute('data-pressed'))
  document.body.append(box)
  await expect(shareChoice('Add agent Eva')).rejects.toThrow('Add agent Eva')
})

/** A menu on a page that loads first, as every one a test opens is. */
function LoadedMenu({ loaded }: { loaded: Promise<void> }) {
  const [ready, setReady] = useState(false)
  useEffect(() => { void loaded.then(() => setReady(true)) }, [loaded])
  return ready ? (
    <DropdownMenu>
      <DropdownMenuTrigger>More</DropdownMenuTrigger>
      <DropdownMenuContent><DropdownMenuItem>Snooze</DropdownMenuItem></DropdownMenuContent>
    </DropdownMenu>
  ) : null
}

it('opens a real menu clicked the moment it is on the page, before React ran its effects', async () => {
  // What a slow runner does now and then: the click is lost, and only a later task makes the menu answer one.
  const env = globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }
  let load = () => {}
  render(<LoadedMenu loaded={new Promise((resolve) => { load = resolve })} />)
  const before = env.IS_REACT_ACT_ENVIRONMENT
  env.IS_REACT_ACT_ENVIRONMENT = false
  try {
    const trigger = await new Promise<HTMLElement>((resolve) => {
      const observer = new MutationObserver(() => {
        const found = document.querySelector<HTMLElement>('[data-slot="dropdown-menu-trigger"]')
        if (!found) return
        observer.disconnect()
        resolve(found)
      })
      observer.observe(document.body, { childList: true, subtree: true })
      load()
    })
    await openMenu(trigger)
    expect(trigger.getAttribute('aria-expanded')).toBe('true')
  } finally {
    env.IS_REACT_ACT_ENVIRONMENT = before
  }
})
