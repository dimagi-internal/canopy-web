// @vitest-environment jsdom
import { cleanup, screen, within } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'
import { afterEach, describe, expect, it, vi } from 'vitest'
import live from './__fixtures__/work-fleet-20261006.json'
import { threads } from './__fixtures__/agreementThreads'
import type * as HuddlesApi from '@/api/huddles'
import type { Huddle } from '@/api/huddles'
import { partial, type DeepPartial } from '@/testing/partial'
import type * as ThreadsApi from '@/api/threads'

// The real work-fleet-20261006 huddle, with two agreement threads hanging off it:
// Eva and Echo agreed Echo's changes directly; Echo and Ace ran out of messages.
vi.mock(import('@/api/huddles'), () => ({ getHuddle: vi.fn<typeof HuddlesApi.getHuddle>(async () => partial<Huddle>(live as DeepPartial<Huddle>)), listHuddles: vi.fn<typeof HuddlesApi.listHuddles>(async () => []) }))
vi.mock(import('@/api/threads'), () => ({ getHuddleThreads: vi.fn<typeof ThreadsApi.getHuddleThreads>(async () => threads) }))
vi.mock('@/components/activity/TurnTranscript', () => ({ TurnTranscript: () => <div>transcript</div> }))
const { HuddlePage } = await import('./HuddlePage')
afterEach(cleanup)

async function renderAt(search = '') {
  const r = renderWithRouter(<HuddlePage />, { at: `/w/dimagi/huddles/work-fleet-20261006${search}`, path: '/w/:workspace/huddles/:id' })
  await screen.findByText('What was decided')
  return r
}

describe('agreement threads on the huddle page', () => {
  it('the Story tells each direct conversation and links to it', async () => {
    const { container } = await renderAt()
    const idm = container.querySelector('[data-whos-in^="IDM talk"]') as HTMLElement
    expect(within(idm).getByText('Changes agreed')).toBeTruthy()
    expect(idm.querySelector('[data-thread="thr-aaaaaaaaaaaa"]')?.textContent)
      .toMatch(/^Then Eva and Echo talked the changes through directly: Agreed — Both agree on a 60-second clip\./)
    expect(within(idm).getByRole('link', { name: 'Read the conversation →' }).getAttribute('href'))
      .toBe('/w/dimagi/threads/thr-aaaaaaaaaaaa')
    const pride = container.querySelector('[data-whos-in^="Take PRIDE"]') as HTMLElement
    expect(pride.querySelector('[data-thread="thr-bbbbbbbbbbbb"]')?.textContent).toMatch(/Ran out of messages without agreeing/)
    expect(screen.getByText(/the idea's lead and that teammate then talked it through directly/)).toBeTruthy()
  })
})

describe('what was decided', () => {
  it('links each idea to the direct conversation that settled its changes', async () => {
    const { container } = await renderAt('?view=agent')
    const line = container.querySelector('[data-conversation="thr-aaaaaaaaaaaa"]') as HTMLElement
    expect(line.textContent).toBe("Eva and Echo agreed Echo's changes directly — the conversation")
    expect(within(line).getByRole('link').getAttribute('href')).toBe('/w/dimagi/threads/thr-aaaaaaaaaaaa')
    expect(container.querySelector('[data-conversation="thr-bbbbbbbbbbbb"]')?.textContent)
      .toBe("Echo and Ace talked Ace's changes through directly but didn't agree — the conversation")
  })
})
