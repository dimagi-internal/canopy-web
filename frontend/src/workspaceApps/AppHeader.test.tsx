// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { openMenu as openTrigger } from '@/testing/interact'
import { MemoryRouter } from 'react-router-dom'
import { AppHeader, type HeaderPage } from './AppHeader'
import { setAssistant } from '@/widget/assistant'

afterEach(cleanup)

const PAGES: HeaderPage[] = ['Today', 'Meeting Logger', 'Email Logger', 'Compose', 'Settings'].map((t) => ({
  slug: t.toLowerCase().replace(' ', '-'), title: t, audience: 'member',
}))
const href = (slug: string) => `/w/apps/sales/${slug}`

function draw(over: Partial<Parameters<typeof AppHeader>[0]> = {}) {
  return render(
    <MemoryRouter>
      <AppHeader appName="Sales" appsHref="/w/apps" pages={PAGES} active="today" hrefFor={href} {...over} />
    </MemoryRouter>,
  )
}

const tabs = () => within(screen.getByRole('navigation', { name: 'App pages' }))

async function openMenu(trigger: HTMLElement) {
  // Base UI opens a menu on a click (pointer events aside).
  await openTrigger(trigger)
}

describe('the app header', () => {
  it('is one row: the name, the pages and the actions', () => {
    draw()
    expect(screen.getByRole('heading', { name: 'Sales' })).toBeTruthy()
    expect(tabs().getByRole('link', { name: 'Today' }).getAttribute('aria-current')).toBe('page')
    expect(tabs().getByRole('link', { name: 'Settings' }).getAttribute('href')).toBe('/w/apps/sales/settings')
  })

  it("draws a declared menu: primary tabs, a group's menu, and More for what it leaves out", async () => {
    draw({ menu: { primary: ['today', 'compose'], groups: [{ label: 'Log', pages: ['meeting-logger', 'email-logger'] }] } })
    const nav = tabs()
    expect(nav.getAllByRole('link').map((a) => a.textContent)).toEqual(['Today', 'Compose'])
    await openMenu(nav.getByRole('button', { name: /Log/ }))
    expect(screen.getByRole('menuitem', { name: 'Email Logger' })).toBeTruthy()
    cleanup()
    draw({ menu: { primary: ['today', 'compose'], groups: [{ label: 'Log', pages: ['meeting-logger', 'email-logger'] }] } })
    await openMenu(tabs().getByRole('button', { name: /More/ }))
    expect(screen.getAllByRole('menuitem').map((i) => i.textContent)).toEqual(['Settings'])
  })

  it('marks the group of the page you are on', () => {
    draw({ active: 'email-logger', menu: { primary: ['today'], groups: [{ label: 'Log', pages: ['meeting-logger', 'email-logger'] }] } })
    expect(tabs().getByRole('button', { name: /Log/ }).className).toContain('bg-muted')
  })

  it("on a phone, names the page you are on and lists every page under its group", async () => {
    draw({ active: 'compose', menu: { primary: ['today'], groups: [{ label: 'Log', pages: ['meeting-logger'] }] } })
    const trigger = screen.getByTestId('app-page-menu')
    expect(trigger.textContent).toBe('Compose')
    expect(trigger.parentElement?.className).toContain('sm:hidden')
    await openMenu(trigger)
    expect(screen.getAllByRole('menuitem').map((i) => i.textContent)).toEqual(['Today', 'Meeting Logger', 'Email Logger', 'Compose', 'Settings'])
    const menu = within(screen.getByRole('menu'))
    expect(menu.getByText('Log')).toBeTruthy()
    expect(menu.getByText('More')).toBeTruthy()
  })

  it('has no page menu for an app of one page', () => {
    draw({ pages: PAGES.slice(0, 1) })
    expect(screen.queryByRole('navigation', { name: 'App pages' })).toBeNull()
    expect(screen.queryByTestId('app-page-menu')).toBeNull()
  })

  it('folds Customize and the public pages into a menu on a phone, and Canopy AI into an icon', async () => {
    draw({ customize: { href: '/w/apps/sales/customize', label: 'Customize' }, publicPages: { href: '/w/app/sales', live: false } })
    const actions = screen.getByTestId('app-actions')
    expect(actions.className).toContain('sm:hidden')
    await openMenu(actions)
    expect(screen.getByRole('menuitem', { name: 'Customize' })).toBeTruthy()
    expect(screen.getByRole('menuitem', { name: /Public pages \(not live\)/ })).toBeTruthy()
    act(() => setAssistant({ toggle: vi.fn() }))
    const slot = screen.getByTestId('app-canopy-ai')
    expect(slot.className).toContain('sm:hidden')
    expect(within(slot).getByRole('button', { name: 'Canopy AI' })).toBeTruthy()
    act(() => setAssistant(null))
  })

  it("says what the screen may do in an account from an info button, not a line of its own", async () => {
    draw({ connections: [{ provider: 'salesforce', as: 'viewer', reads: [{ method: 'GET', path: 'query' }] }] as never })
    expect(screen.queryByText(/This screen can use your Salesforce/)).toBeNull()
    const info = screen.getByRole('button', { name: 'This screen uses your Salesforce: what it can do' })
    await openMenu(info)
    expect(await screen.findByText(/This screen can use your Salesforce:/)).toBeTruthy()
  })

  it('offers the chrome toggle only where the page lets it collapse', () => {
    draw()
    expect(screen.queryByTestId('app-chrome-toggle')).toBeNull()
    cleanup()
    const onToggle = vi.fn()
    draw({ collapse: { folded: false, onToggle } })
    const toggle = screen.getByRole('button', { name: "Hide canopy's top bar" })
    fireEvent.click(toggle)
    expect(onToggle).toHaveBeenCalledOnce()
    cleanup()
    draw({ collapse: { folded: true, onToggle } })
    expect(screen.getByRole('button', { name: "Show canopy's top bar" }).getAttribute('aria-pressed')).toBe('true')
  })
})

describe('AppHeader: Add to my menu', () => {
  it('offers the star only when asked, says which way it goes, and toggles', () => {
    const onToggle = vi.fn()
    const at = (pin: { pinned: boolean; onToggle: () => void } | null) => render(
      <MemoryRouter><AppHeader appName="Home" appsHref="/apps" pages={[]} hrefFor={(s) => s} pin={pin} /></MemoryRouter>,
    )
    at(null)
    expect(screen.queryByTestId('app-menu-pin')).toBeNull()
    cleanup()
    at({ pinned: false, onToggle })
    fireEvent.click(screen.getByRole('button', { name: 'Add to my menu' }))
    expect(onToggle).toHaveBeenCalledTimes(1)
    cleanup()
    at({ pinned: true, onToggle })
    expect(screen.getByRole('button', { name: 'Remove from my menu' }).getAttribute('aria-pressed')).toBe('true')
  })
})
