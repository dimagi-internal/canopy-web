// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { useLocation } from 'react-router-dom'
import { readStoredDraft } from 'canopy-ui/chat'
import { renderWithRouter } from '@/testing/render'

import { AskAboutSessionPanel } from './AskAboutSession'
import { ParentSessionLink } from './ParentSessionLink'
import type * as ChatApi from '@/api/chat'
import type * as AgentsApi from '@/api/agents'
import { makeSession } from '@/testing/factories'
import { partial } from '@/testing/partial'

const chat = vi.hoisted(() => ({ createSession: vi.fn<typeof ChatApi.createSession>(), getSession: vi.fn<typeof ChatApi.getSession>() }))
const agents = vi.hoisted(() => ({ listMyAgents: vi.fn<typeof AgentsApi.listMyAgents>() }))
vi.mock(import('@/api/chat'), async (orig) => ({ ...(await orig()), ...chat }))
vi.mock(import('@/api/agents'), async (orig) => ({ ...(await orig()), ...agents }))

function Where() {
  return <div data-testid="where">{useLocation().pathname}</div>
}

let store: Map<string, string>
beforeEach(() => {
  vi.clearAllMocks()
  store = new Map()
  vi.stubGlobal('localStorage', {
    getItem: (k: string) => store.get(k) ?? null,
    setItem: (k: string, v: string) => void store.set(k, v),
    removeItem: (k: string) => void store.delete(k),
  })
  agents.listMyAgents.mockResolvedValue(partial({
    items: [{ slug: 'ada', name: 'Ada', workspace: 'dimagi', general_purpose: true }],
  }))
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe('AskAboutSessionPanel', () => {
  const show = (onDone = vi.fn()) => {
    renderWithRouter(
      <>
        <AskAboutSessionPanel session={{ id: 's1', workspace: 'connect' }} label="Sprouts" onDone={onDone} />
        <Where />
      </>,
      { at: '/ide/s1' },
    )
    return onDone
  }

  it('opens a new session with the agent, a link to this one waiting in its box', async () => {
    chat.createSession.mockResolvedValue(makeSession({ id: 'new' }))
    const onDone = show()
    fireEvent.click(await screen.findByTestId('ask-about-ada'))
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/ide/new'))
    expect(chat.createSession).toHaveBeenCalledWith({ agentSlug: 'ada', workspace: 'dimagi' })
    expect(readStoredDraft(window.localStorage, 'new')).toBe(
      `About [Sprouts](${window.location.origin}/w/connect/sessions/s1): `,
    )
    expect(onDone).toHaveBeenCalled()
  })

  it('says why when the session could not start, and stays open', async () => {
    chat.createSession.mockRejectedValue(new Error('no access'))
    const onDone = show()
    fireEvent.click(await screen.findByTestId('ask-about-ada'))
    expect((await screen.findByRole('alert')).textContent).toBe('no access')
    expect(onDone).not.toHaveBeenCalled()
    expect(screen.getByTestId('where').textContent).toBe('/ide/s1')
  })
})

describe('ParentSessionLink', () => {
  it('names and links the parent', async () => {
    chat.getSession.mockResolvedValue(partial({ id: 'p', title: 'CommCare server', sensitive: false }))
    renderWithRouter(<ParentSessionLink parentId="p" />, { at: '/ide/s1' })
    const link = await screen.findByTestId('session-parent')
    expect(link.getAttribute('href')).toBe('/ide/p')
    expect(link.textContent).toContain('Started from CommCare server')
  })

  it('links nothing when the parent cannot be opened', async () => {
    chat.getSession.mockRejectedValue(new Error('404'))
    renderWithRouter(<ParentSessionLink parentId="p" />, { at: '/ide/s1' })
    const note = await screen.findByTestId('session-parent')
    expect(note.tagName).toBe('SPAN')
    expect(note.textContent).toContain("a session you can't open")
  })
})
