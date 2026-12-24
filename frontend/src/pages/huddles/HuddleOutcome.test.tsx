// @vitest-environment jsdom
import { cleanup, screen, within } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'
import { afterEach, expect, it, vi } from 'vitest'
import live from './__fixtures__/work-fleet-20261006.json'
import type { Huddle } from '@/api/huddles'
import { partial, type DeepPartial } from '@/testing/partial'
import type * as HuddlesApi from '@/api/huddles'

// The page as Jonathan lands on it from the huddle email: the real, finished
// work-fleet-20261006 huddle (3 ideas → 5 board tasks, 2 parked), with the
// tasks as the fixture captured them — two he declined, three "in progress"
// of which all three are actually stuck (one on him).
vi.mock(import('@/api/huddles'), () => ({ getHuddle: vi.fn<typeof HuddlesApi.getHuddle>(async () => partial<Huddle>(live as DeepPartial<Huddle>)), listHuddles: vi.fn<typeof HuddlesApi.listHuddles>(async () => []) }))
vi.mock('@/components/activity/TurnTranscript', () => ({ TurnTranscript: () => <div>transcript</div> }))
const { HuddlePage } = await import('./HuddlePage')
afterEach(cleanup)

function renderAt(search = '') {
  return renderWithRouter(<HuddlePage />, { at: `/w/dimagi/huddles/work-fleet-20261006${search}`, path: '/w/:workspace/huddles/:id' })
}

it('says why each parked idea is parked and what would un-park it', async () => {
  const { container } = renderAt('?view=agent')
  await screen.findByText('What was decided')
  const held = [...container.querySelectorAll('[data-outcome="held"]')] as HTMLElement[]
  expect(held).toHaveLength(2)
  const idm = held.find((h) => h.textContent?.includes('IDM talk: live demo'))!
  expect(idm.textContent).toContain("Echo said yes with changes, and Eva (who suggested it) hasn't confirmed them yet.")
  expect(idm.textContent).toContain("Eva agreeing to Echo's changes would send it to you.")
})

it("keeps the leader's email, word for word, in the Full conversation — not the Story", async () => {
  const { container } = renderAt('?view=agent')
  await screen.findByText('What was decided')
  const close = container.querySelector('details[data-close]') as HTMLDetailsElement
  expect(close.open).toBe(false)
  expect(close.textContent).toContain('The email Ada sent you, word for word')
  const link = within(close).getByRole('link', { name: 'https://canopy.dimagi.com/w/dimagi/huddles/work-fleet-20261006' })
  expect(link.getAttribute('href')).toBe('https://canopy.dimagi.com/w/dimagi/huddles/work-fleet-20261006')
  cleanup()
  const story = renderAt()
  await screen.findByText('What was decided')
  expect(story.container.querySelector('details[data-close]')).toBeNull()
})
