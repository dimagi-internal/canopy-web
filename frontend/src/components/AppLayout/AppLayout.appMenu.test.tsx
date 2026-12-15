// @vitest-environment jsdom
// The account menu: an entry that asks for an agent opens on a tap (a phone has no hover) and
// lists its agents, each a link to the entry's page; the person chooses which agents it lists;
// a workspace app lists its pages, grouped as its header groups them; and what was loaded shows
// at once on the next open.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import type { AccountMenu, AccountMenuEntry, MenuAgent } from '@/api/accountMenu'

const getAccountMenu = vi.fn<() => Promise<AccountMenu>>()
const getMenuAgents = vi.fn<() => Promise<MenuAgent[]>>()
const setMenuAgents = vi.fn<(entry: AccountMenuEntry, agents: { workspace: string; slug: string }[]) => Promise<AccountMenu>>()
vi.mock('@/api/accountMenu', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/accountMenu')>()),
  getAccountMenu,
  getMenuAgents,
  setMenuAgents,
}))

const { AccountMenuItems } = await import('./AppLayout')
const { resetAccountMenuForTests } = await import('./accountMenuStore')

const HAL = { slug: 'hal', name: 'Hal', workspace: 'jonathan' }
const ACE = { slug: 'ace', name: 'ACE', workspace: 'dimagi' }
const VOICE: AccountMenuEntry = {
  id: 'local:meeting-assistant:voice-session', kind: 'local', label: 'Voice session', path: '/listen/voice',
  source: 'Meeting assistant', workspace: '', workspace_name: '', pick: 'agent', agents: [HAL, ACE], chosen: false,
  links: [], pages: [], page_menu: null, local_app: 'meeting-assistant', local_item: 'voice-session', app_key: '',
  settings_path: '/w/dimagi/apps/personal/meeting-assistant',
}
const APP = (workspace: string, workspace_name: string, label: string, pages: AccountMenuEntry['pages'] = [],
  page_menu: AccountMenuEntry['page_menu'] = null): AccountMenuEntry => ({
  ...VOICE, id: `workspace:${workspace}:x`, kind: 'workspace', label, path: `/w/${workspace}/apps/x`, source: label,
  workspace, workspace_name, pick: '', agents: [], pages, page_menu, local_app: '', local_item: '', app_key: 'x',
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  resetAccountMenuForTests()
})

const draw = () => render(<MemoryRouter><AccountMenuItems onNavigate={() => undefined} /></MemoryRouter>)

describe('AccountMenuItems', () => {
  it('opens an agent-picking item on a tap and links each agent to its page', async () => {
    getAccountMenu.mockResolvedValue({ items: [VOICE] })
    const onNavigate = vi.fn()
    render(<MemoryRouter><AccountMenuItems onNavigate={onNavigate} /></MemoryRouter>)
    const item = await screen.findByRole('button', { name: 'Voice session' })
    expect(item.getAttribute('aria-expanded')).toBe('false')
    expect(screen.queryByRole('link', { name: 'Hal' })).toBeNull()
    fireEvent.click(item)
    const hal = screen.getByRole('link', { name: 'Hal' })
    expect(hal.getAttribute('href')).toBe('/listen/voice?agent=hal&workspace=jonathan')
    expect(screen.getByRole('link', { name: 'ACE' }).getAttribute('href')).toBe('/listen/voice?agent=ace&workspace=dimagi')
    fireEvent.click(hal)
    expect(onNavigate).toHaveBeenCalledTimes(1)
  })

  it('lists the item’s other pages, such as Meeting, beside its agents', async () => {
    getAccountMenu.mockResolvedValue({ items: [{ ...VOICE, label: 'Voice assistant', links: [{ label: 'Meeting', path: '/listen' }] }] })
    const onNavigate = vi.fn()
    render(<MemoryRouter><AccountMenuItems onNavigate={onNavigate} /></MemoryRouter>)
    fireEvent.click(await screen.findByRole('button', { name: 'Voice assistant' }))
    const meeting = screen.getByRole('link', { name: 'Meeting' })
    expect(meeting.getAttribute('href')).toBe('/listen')
    expect(screen.getByRole('link', { name: 'Hal' })).toBeTruthy()
    fireEvent.click(meeting)
    expect(onNavigate).toHaveBeenCalledTimes(1)
  })

  it('shows what it loaded before at once when the menu opens again', async () => {
    getAccountMenu.mockResolvedValue({ items: [VOICE] })
    draw()
    await screen.findByRole('button', { name: 'Voice session' })
    cleanup()
    getAccountMenu.mockReturnValue(new Promise(() => undefined)) // the server is slow this time
    draw()
    expect(screen.getByRole('button', { name: 'Voice session' })).toBeTruthy()
  })

  it('lets the person choose which agents an item lists, in their order', async () => {
    getAccountMenu.mockResolvedValue({ items: [VOICE] })
    getMenuAgents.mockResolvedValue([ACE, HAL, { slug: 'eva', name: 'Eva', workspace: 'dimagi' }])
    setMenuAgents.mockResolvedValue({ items: [{ ...VOICE, agents: [HAL], chosen: true }] })
    draw()
    fireEvent.click(await screen.findByRole('button', { name: 'Voice session' }))
    fireEvent.click(screen.getByRole('button', { name: 'Choose agents…' }))
    fireEvent.click(await screen.findByRole('checkbox', { name: 'Hal' }))
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: 'Save' })) })
    expect(setMenuAgents).toHaveBeenCalledWith(VOICE, [{ workspace: 'jonathan', slug: 'hal' }])
    expect(screen.getByRole('link', { name: 'Hal' })).toBeTruthy()
    expect(screen.queryByRole('link', { name: 'ACE' })).toBeNull()
  })

  it('adds nothing when no app has turned an item on, or the menu fails to load', async () => {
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

  it('links an item that needs no agent straight to its page', async () => {
    getAccountMenu.mockResolvedValue({ items: [{ ...VOICE, id: 'local:meeting-assistant:notes', local_item: 'notes', label: 'My notes', path: '/listen', pick: '', agents: [] }] })
    draw()
    expect((await screen.findByRole('link', { name: 'My notes' })).getAttribute('href')).toBe('/listen')
  })
  it("lists a workspace app's pages beneath it, grouped as its header groups them, beside a local app's items", async () => {
    const page = (slug: string, title: string) => ({ slug, title, path: `/w/marshellis/apps/x/${slug}` })
    const home = APP('marshellis', 'Marshellis', 'Home',
      [page('week', 'Checklist'), page('chores', 'All chores'), page('hours', 'Hours'), page('guide', 'Guide')],
      { primary: ['week'], groups: [{ label: 'Plan', pages: ['chores', 'hours'] }] })
    getAccountMenu.mockResolvedValue({ items: [VOICE, home] })
    draw()
    const item = await screen.findByRole('button', { name: 'Home' })
    expect(screen.getByRole('button', { name: 'Voice session' })).toBeTruthy()       // one menu, both kinds
    fireEvent.click(item)
    expect(screen.getByRole('link', { name: 'Checklist' }).getAttribute('href')).toBe('/w/marshellis/apps/x/week')
    const plan = screen.getByRole('group', { name: 'Plan' })
    expect([...plan.querySelectorAll('a')].map((a) => a.textContent)).toEqual(['All chores', 'Hours'])
    expect(screen.getByRole('group', { name: 'More' }).textContent).toContain('Guide')
    expect(screen.queryByText('No agents you can use yet')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Choose agents…' })).toBeNull()
  })

  it('links a one-page workspace app straight to it, naming workspaces when entries span several', async () => {
    getAccountMenu.mockResolvedValue({ items: [APP('marshellis', 'Marshellis', 'Tasks'), APP('dimagi', 'Dimagi', 'Tasks')] })
    draw()
    const links = await screen.findAllByRole('link', { name: /Tasks/ })
    expect(links.map((l) => [l.textContent, l.getAttribute('href')])).toEqual([
      ['TasksMarshellis', '/w/marshellis/apps/x'], ['TasksDimagi', '/w/dimagi/apps/x']])
  })
})
