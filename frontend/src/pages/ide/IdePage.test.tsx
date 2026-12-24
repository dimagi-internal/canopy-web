// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { Route, Routes, useLocation } from 'react-router-dom'
import { renderWithRouter } from '@/testing/render'

import { IdePage } from './IdePage'
import type * as ChatApi from '@/api/chat'
import type * as HarnessApi from '@/api/harness'
import type * as AgentsApi from '@/api/agents'
import type { ChatSession } from '@/api/chat'
import { makeSession } from '@/testing/factories'
import { partial } from '@/testing/partial'

const chat = vi.hoisted(() => ({ listSessions: vi.fn<typeof ChatApi.listSessions>(), closeSession: vi.fn<typeof ChatApi.closeSession>() }))
const harness = vi.hoisted(() => ({ listRunners: vi.fn<typeof HarnessApi.listRunners>() }))
const agents = vi.hoisted(() => ({ listMyAgents: vi.fn<typeof AgentsApi.listMyAgents>() }))

vi.mock(import('@/api/chat'), async (orig) => ({ ...(await orig()), ...chat }))
vi.mock(import('@/api/harness'), async (orig) => ({ ...(await orig()), ...harness }))
vi.mock(import('@/api/agents'), async (orig) => ({ ...(await orig()), ...agents }))
vi.mock('@/hooks/useReconnectingSocket', () => ({
  useReconnectingSocket: () => ({ connected: false }),
}))
vi.mock('./useCloseReview', () => ({ useCloseReview: () => {} }))
// The pane stands in for the real chat; its two ways of closing are what /ide
// hands it. useSessionActions has its own tests for when each is called.
vi.mock('@/pages/ChatPage', () => ({
  ChatPage: ({ onLeave }: { onLeave: (relayed: boolean) => void }) => (
    <div data-testid="pane">
      <button type="button" onClick={() => onLeave(true)}>pane-relayed</button>
      <button type="button" onClick={() => onLeave(false)}>pane-closed</button>
    </div>
  ),
}))

const session = (id: string, minutesAgo: number, project = 'repo') => ({
  id,
  title: id,
  status: 'active',
  workspace: 'w',
  emdash_project: project,
  runner_name: 'box',
  runner_online: true,
  runner_status: 'online',
  runner_requirements: [],
  // Yours, so the default top level ("mine and handed to me") lists it.
  started_by_you: true,
  last_activity_at: new Date(Date.now() - minutesAgo * 60_000).toISOString(),
})

function Where() {
  return <div data-testid="where">{useLocation().pathname}</div>
}

async function open(path: string, ready: () => Promise<unknown> = () => screen.findByTestId('ide-row-a')) {
  renderWithRouter(
    <>
      <Routes>
        <Route path="/ide" element={<IdePage />} />
        <Route path="/ide/:id" element={<IdePage />} />
      </Routes>
      <Where />
    </>,
    { at: path },
  )
  await ready()
}

// A phone with a session open shows its chat, not the list: ready once the bar counts the sessions.
const phoneReady = () => waitFor(() => expect(screen.getByTestId('ide-phone-bar').textContent).toContain('3'))

async function deleteRow(id: string) {
  fireEvent.contextMenu(screen.getByTestId(`ide-row-${id}`))
  fireEvent.click(await screen.findByTestId('ide-menu-close'))
  await waitFor(() => expect(chat.closeSession).toHaveBeenCalledWith(id))
}

const where = () => screen.getByTestId('where').textContent

describe('/ide closing the open session', () => {
  let store: Map<string, string>
  beforeEach(() => {
    vi.clearAllMocks()
    store = new Map()
    vi.stubGlobal('localStorage', {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => void store.set(k, v),
      removeItem: (k: string) => void store.delete(k),
    })
    vi.stubGlobal('confirm', () => true)
    chat.listSessions.mockResolvedValue(partial([session('a', 1), session('b', 2), session('c', 3)]))
    chat.closeSession.mockResolvedValue({ ok: true, closing: true, reason: '' })
    harness.listRunners.mockResolvedValue([])
    agents.listMyAgents.mockResolvedValue(partial({ items: [] }))
  })
  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
  })

  it('opens the session below when a delete is relayed to a runner, without waiting for it', async () => {
    await open('/ide/b')
    await deleteRow('b')
    await waitFor(() => expect(where()).toBe('/ide/c'))
    expect(screen.getByTestId('ide-note').textContent).toContain('Deleting “b” on box…')
  })

  it('folds the session list away and brings it back, keeping the chat open', async () => {
    await open('/ide/a')
    fireEvent.click(screen.getByTestId('ide-rail-hide'))
    expect(screen.queryByTestId('ide-rail')).toBeNull()
    expect(screen.getByTestId('pane')).toBeTruthy()
    expect(JSON.parse(store.get('canopy.ide.v1') ?? '{}').railHidden).toBe(true)
    expect(screen.getByTestId('ide-rail-show').getAttribute('aria-label')).toBe('Show the session list')
    fireEvent.click(screen.getByTestId('ide-rail-show'))
    expect(screen.getByTestId('ide-row-a')).toBeTruthy()
  })

  it('?agent= lists everyone\'s sessions with that agent, past your saved filters, until "Show all"', async () => {
    const saved = JSON.stringify({ filters: { hiddenSources: ['agent:hal'] } })
    store.set('canopy.ide.v1', saved)
    chat.listSessions.mockResolvedValue([
      makeSession({ ...session('a', 1, 'hal'), agent_slug: 'hal', started_by_you: false }),
      makeSession({ ...session('b', 2), agent_slug: 'echo' }),
    ])
    await open('/ide?agent=hal')
    expect(screen.queryByTestId('ide-row-b')).toBeNull()
    fireEvent.click(screen.getByTestId('ide-show-all'))
    expect(await screen.findByTestId('ide-row-b')).toBeTruthy()
    expect(screen.queryByTestId('ide-row-a')).toBeNull()
    expect(JSON.parse(store.get('canopy.ide.v1') ?? '{}').filters.hiddenSources).toEqual(['agent:hal'])
  })

  describe('on a phone', () => {
    beforeEach(() => {
      vi.stubGlobal('matchMedia', (query: string) => ({
        matches: query.includes('max-width'),
        addEventListener: () => {},
        removeEventListener: () => {},
      }))
    })

    it('gives the list the whole screen until a session is picked, then the chat', async () => {
      await open('/ide')
      expect(screen.queryByTestId('ide-phone-bar')).toBeNull()
      // Nothing open: no way "back to the chat", and no chat pane in view.
      expect(screen.queryByTestId('ide-rail-hide')).toBeNull()
      fireEvent.click(screen.getByTestId('ide-row-b'))
      await waitFor(() => expect(where()).toBe('/ide/b'))
      expect(screen.queryByTestId('ide-rail')).toBeNull()
      expect(screen.getByTestId('ide-phone-bar').textContent).toContain('Sessions')
      expect(screen.getByTestId('pane')).toBeTruthy()
    })

    it('opens the list over the chat, keeps the chat mounted, and folds it on the next pick', async () => {
      await open('/ide/a', phoneReady)
      expect(screen.queryByTestId('ide-rail')).toBeNull()
      fireEvent.click(screen.getByTestId('ide-rail-show'))
      expect(screen.getByTestId('ide-rail')).toBeTruthy()
      expect(screen.getByTestId('pane')).toBeTruthy()
      // "Back to the chat" folds it without moving, and saves nothing for the desktop rail.
      fireEvent.click(screen.getByTestId('ide-rail-hide'))
      expect(screen.queryByTestId('ide-rail')).toBeNull()
      expect(JSON.parse(store.get('canopy.ide.v1') ?? '{}').railHidden).not.toBe(true)
      fireEvent.click(screen.getByTestId('ide-rail-show'))
      fireEvent.click(screen.getByTestId('ide-row-c'))
      await waitFor(() => expect(where()).toBe('/ide/c'))
      expect(screen.queryByTestId('ide-rail')).toBeNull()
    })

    it('folds the app bar from the bar over the chat', async () => {
      await open('/ide/a', phoneReady)
      fireEvent.click(screen.getByTestId('ide-rail-show'))
      fireEvent.click(screen.getByTestId('ide-rail-hide'))
      const toggle = screen.getByTestId('ide-phone-appbar')
      fireEvent.click(toggle)
      expect(store.get('canopy.appbar.hidden')).toBe('1')
      fireEvent.click(toggle)
      expect(store.get('canopy.appbar.hidden')).toBe('0')
    })
  })

  it('opens the session below when the delete finishes on the server', async () => {
    chat.closeSession.mockResolvedValue({ ok: true, closing: false, reason: '' })
    await open('/ide/a')
    await deleteRow('a')
    await waitFor(() => expect(where()).toBe('/ide/b'))
  })

  it('shows the empty pane when nothing is below', async () => {
    await open('/ide/c')
    await deleteRow('c')
    await waitFor(() => expect(where()).toBe('/ide'))
    expect(screen.getByText('Pick a session on the left.')).toBeTruthy()
  })

  it('stays put when the row deleted is not the one open', async () => {
    await open('/ide/a')
    await deleteRow('c')
    await screen.findByTestId('ide-note')
    expect(where()).toBe('/ide/a')
  })

  it('stays on the session, and says why, when the delete is refused', async () => {
    chat.closeSession.mockResolvedValue({ ok: false, closing: false, reason: 'unavailable' })
    await open('/ide/b')
    await deleteRow('b')
    await screen.findByTestId('ide-note')
    expect(where()).toBe('/ide/b')
  })

  it('does the same for a close from the chat pane: relayed, the row is marked and the next one opens', async () => {
    await open('/ide/a')
    fireEvent.click(screen.getByText('pane-relayed'))
    await waitFor(() => expect(where()).toBe('/ide/b'))
    expect(screen.getByTestId('ide-note').textContent).toContain('Deleting “a” on box…')
  })

  it('does the same for a close from the chat pane: finished, the list is re-read', async () => {
    await open('/ide/a')
    const reads = chat.listSessions.mock.calls.length
    fireEvent.click(screen.getByText('pane-closed'))
    await waitFor(() => expect(where()).toBe('/ide/b'))
    await waitFor(() => expect(chat.listSessions.mock.calls.length).toBeGreaterThan(reads))
  })
})

describe('/ide a session started from another', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.stubGlobal('localStorage', { getItem: () => null, setItem: () => {}, removeItem: () => {} })
    vi.stubGlobal('confirm', () => true)
    chat.listSessions.mockResolvedValue(partial([
      session('a', 1),
      { ...session('k', 2, 'other'), parent_session_id: 'a' },
    ]))
    chat.closeSession.mockResolvedValue({ ok: true, closing: false, reason: '' })
    harness.listRunners.mockResolvedValue([])
    agents.listMyAgents.mockResolvedValue(partial({ items: [] }))
  })
  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
  })

  it('opens its own menu when right-clicked under its parent, not the browser one', async () => {
    await open('/ide/a')
    const link = await screen.findByTestId('ide-link-a-k')
    const notCancelled = fireEvent.contextMenu(link)
    expect(notCancelled).toBe(false)
    fireEvent.click(await screen.findByTestId('ide-menu-close'))
    await waitFor(() => expect(chat.closeSession).toHaveBeenCalledWith('k'))
  })
})

describe('/ide opening a managed child', () => {
  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
  })

  it("opens its parent's folder and links, where its only entry is", async () => {
    const saved = JSON.stringify({ collapsed: ['repo'], collapsedLinks: ['a'] })
    vi.stubGlobal('localStorage', {
      getItem: (k: string) => (k === 'canopy.ide.v1' ? saved : null), setItem: () => {}, removeItem: () => {},
    })
    chat.listSessions.mockResolvedValue(partial([
      session('a', 1),
      { ...session('k', 2, 'other'), parent_session_id: 'a', ownership: 'managed' },
    ]))
    harness.listRunners.mockResolvedValue([])
    agents.listMyAgents.mockResolvedValue(partial({ items: [] }))
    await open('/ide/k', () => screen.findByTestId('ide-link-a-k'))
    expect(screen.getByTestId('ide-link-a-k').getAttribute('aria-current')).toBe('page')
    expect(screen.queryByTestId('ide-row-k')).toBeNull()
  })
})

describe('a team email on /ide', () => {
  const bundle = { key: 'k1', address: 'virtual-board@dimagi.ai', team: 'Virtual board' }
  const list = () => partial<ChatSession[]>([
    session('a', 1),
    { ...session('ben', 2, 'ben'), title: 'Fwd: Q3', agent_slug: 'ben', bundle },
    { ...session('eric', 3, 'eric'), title: 'Fwd: Q3', agent_slug: 'eric', bundle },
  ])
  beforeEach(() => {
    vi.clearAllMocks()
    vi.stubGlobal('localStorage', { getItem: () => null, setItem: () => {}, removeItem: () => {} })
    harness.listRunners.mockResolvedValue([])
    agents.listMyAgents.mockResolvedValue(partial({ items: [] }))
  })
  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
  })

  it('is one folded folder, whose rows are called by their agent', async () => {
    chat.listSessions.mockResolvedValue(list())
    await open('/ide')
    expect(screen.queryByTestId('ide-row-ben')).toBeNull()
    const folder = screen.getByTestId('ide-bundle:k1')
    expect(folder.textContent).toContain('Virtual board · Fwd: Q3')
    fireEvent.click(folder)
    expect(screen.getByTestId('ide-row-ben').textContent).toContain('ben')
    expect(screen.getByTestId('ide-row-eric')).toBeTruthy()
  })

  const openBundleMenu = async (item: string) => {
    fireEvent.contextMenu(screen.getByTestId('ide-bundle:k1'))
    fireEvent.click(await screen.findByTestId(item))
  }

  it('deletes every session of the email from its heading, and leaves the one that was open', async () => {
    const confirm = vi.fn(() => true)
    vi.stubGlobal('confirm', confirm)
    chat.closeSession.mockResolvedValue({ ok: true, closing: true, reason: '' })
    chat.listSessions.mockResolvedValue(list())
    await open('/ide/ben')
    await openBundleMenu('ide-bundle-close')
    await waitFor(() => expect(where()).toBe('/ide'))
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(chat.closeSession.mock.calls.map(([id]) => id).sort()).toEqual(['ben', 'eric'])
    expect(screen.getByTestId('ide-note').textContent).toContain('Deleting 2 sessions')
  })

  it('names a session that would not close, and deletes nothing unconfirmed', async () => {
    vi.stubGlobal('confirm', () => false)
    chat.listSessions.mockResolvedValue(list())
    await open('/ide')
    await openBundleMenu('ide-bundle-close')
    expect(chat.closeSession).not.toHaveBeenCalled()
    vi.stubGlobal('confirm', () => true)
    chat.closeSession.mockImplementation(async (id: string) =>
      id === 'eric' ? { ok: false, closing: false, reason: 'unavailable' } : { ok: true, closing: false, reason: '' })
    await openBundleMenu('ide-bundle-close')
    await waitFor(() => expect(screen.getByTestId('ide-note').textContent).toContain('Deleted 1 of 2. eric: Could not close'))
  })

  it('opens by itself around the session that is open', async () => {
    chat.listSessions.mockResolvedValue(list())
    await open('/ide/eric')
    expect(screen.getByTestId('ide-row-eric').getAttribute('aria-current')).toBe('page')
  })
})
