// @vitest-environment jsdom
// The account menu: every entry drawn the same way whatever app offered it. An entry with items under it opens on a
// tap (a phone has no hover) and lists them, grouped as the app groups them; the person chooses which items show; an
// entry with nothing under it is a link; and what was loaded shows at once on the next open.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import type { AccountMenu, AccountMenuEntry, MenuEntryChildren } from '@/api/accountMenu'

const getAccountMenu = vi.fn<() => Promise<AccountMenu>>()
const getEntryChildren = vi.fn<(id: string) => Promise<MenuEntryChildren>>()
const setEntryChildren = vi.fn<(id: string, ids: string[] | null) => Promise<AccountMenu>>()
vi.mock('@/api/accountMenu', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/accountMenu')>()),
  getAccountMenu,
  getEntryChildren,
  setEntryChildren,
}))

const { AccountMenuItems } = await import('./AppLayout')
const { resetAccountMenuForTests } = await import('./accountMenuStore')

const child = (id: string, label: string, path: string) => ({ id, label, path })
const MEETING = child('link:/listen', 'Meeting', '/listen')
const HAL = child('agent:jonathan/hal', 'Hal', '/listen/voice?agent=hal&workspace=jonathan')
const ACE = child('agent:dimagi/ace', 'ACE', '/listen/voice?agent=ace&workspace=dimagi')
const VOICE: AccountMenuEntry = {
  id: 'store:meeting-assistant:voice-session', label: 'Voice assistant', path: '/listen/voice',
  source: 'Meeting assistant', group: 'Canopy', children: [MEETING, HAL, ACE], child_menu: null,
  choosable: true, chosen: false,
}
const page = (slug: string, title: string) => child(slug, title, `/w/marshellis/apps/home/${slug}`)
const HOME: AccountMenuEntry = {
  id: 'workspace:marshellis:home', label: 'Home', path: '/w/marshellis/apps/home', source: 'Home',
  group: 'Marshellis', children: [page('week', 'Checklist'), page('chores', 'All chores'), page('hours', 'Hours'),
    page('guide', 'Guide')],
  child_menu: { primary: ['week'], groups: [{ label: 'Plan', pages: ['chores', 'hours'] }] }, choosable: true,
  chosen: false,
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  resetAccountMenuForTests()
})

const draw = (onNavigate = () => undefined) =>
  render(<MemoryRouter><AccountMenuItems onNavigate={onNavigate} /></MemoryRouter>)

describe('AccountMenuItems', () => {
  it("opens an entry on a tap and links each item under it: an assistant's agents and pages alike", async () => {
    getAccountMenu.mockResolvedValue({ items: [VOICE] })
    const onNavigate = vi.fn()
    draw(onNavigate)
    const entry = await screen.findByRole('button', { name: /Voice assistant/ })
    expect(entry.getAttribute('aria-expanded')).toBe('false')
    expect(screen.queryByRole('link', { name: 'Hal' })).toBeNull()
    fireEvent.click(entry)
    expect(screen.getByRole('link', { name: 'Hal' }).getAttribute('href')).toBe(HAL.path)
    expect(screen.getByRole('link', { name: 'Meeting' }).getAttribute('href')).toBe('/listen')
    fireEvent.click(screen.getByRole('link', { name: 'ACE' }))
    expect(onNavigate).toHaveBeenCalledTimes(1)
  })

  it("draws every entry the same way, grouping a workspace app's pages as its header does", async () => {
    getAccountMenu.mockResolvedValue({ items: [VOICE, HOME] })
    draw()
    fireEvent.click(await screen.findByRole('button', { name: /Home/ }))
    expect(screen.getByRole('link', { name: 'Checklist' }).getAttribute('href')).toBe('/w/marshellis/apps/home/week')
    const plan = screen.getByRole('group', { name: 'Plan' })
    expect([...plan.querySelectorAll('a')].map((a) => a.textContent)).toEqual(['All chores', 'Hours'])
    expect(screen.getByRole('group', { name: 'More' }).textContent).toContain('Guide')
    expect(screen.getAllByRole('button', { name: 'Choose…' })).toHaveLength(1)
  })

  it('links an entry with nothing under it straight to its page, naming where entries come from', async () => {
    const one = { ...HOME, id: 'workspace:dimagi:crm', label: 'CRM', path: '/w/dimagi/apps/crm', group: 'Dimagi',
      children: [], child_menu: null, choosable: false }
    getAccountMenu.mockResolvedValue({ items: [VOICE, one] })
    draw()
    const link = await screen.findByRole('link', { name: /CRM/ })
    expect([link.textContent, link.getAttribute('href')]).toEqual(['CRMDimagi', '/w/dimagi/apps/crm'])
  })

  it('shows what it loaded before at once when the menu opens again', async () => {
    getAccountMenu.mockResolvedValue({ items: [VOICE] })
    draw()
    await screen.findByRole('button', { name: /Voice assistant/ })
    cleanup()
    getAccountMenu.mockReturnValue(new Promise(() => undefined)) // the server is slow this time
    draw()
    expect(screen.getByRole('button', { name: /Voice assistant/ })).toBeTruthy()
  })

  it('lets the person choose what shows under an entry, in their order', async () => {
    getAccountMenu.mockResolvedValue({ items: [VOICE] })
    getEntryChildren.mockResolvedValue({ id: VOICE.id, label: VOICE.label,
      children: [MEETING, HAL, ACE].map((c) => ({ ...c, shown: true })) })
    setEntryChildren.mockResolvedValue({ items: [{ ...VOICE, children: [HAL], chosen: true }] })
    draw()
    fireEvent.click(await screen.findByRole('button', { name: /Voice assistant/ }))
    fireEvent.click(screen.getByRole('button', { name: 'Choose…' }))
    fireEvent.click(await screen.findByRole('checkbox', { name: 'Hal' }))
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Save' })) })
    expect(setEntryChildren).toHaveBeenCalledWith(VOICE.id, [HAL.id])
    expect(await screen.findByRole('link', { name: 'Hal' })).toBeTruthy()
    expect(screen.queryByRole('link', { name: 'ACE' })).toBeNull()
  })

  it('adds nothing when the menu is empty or fails to load', async () => {
    getAccountMenu.mockResolvedValue({ items: [] })
    const { container } = draw()
    await vi.waitFor(() => expect(getAccountMenu).toHaveBeenCalled())
    expect(container.innerHTML).toBe('')
    cleanup()
    resetAccountMenuForTests()
    getAccountMenu.mockRejectedValue(new Error('offline'))
    const failed = draw()
    await vi.waitFor(() => expect(getAccountMenu).toHaveBeenCalledTimes(2))
    expect(failed.container.innerHTML).toBe('')
  })
})
