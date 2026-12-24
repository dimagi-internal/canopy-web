// @vitest-environment jsdom
import { cleanup, screen, within } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { agreed, outOfBudget } from '../huddles/__fixtures__/agreementThreads'
import type * as ThreadsApi from '@/api/threads'

const getThread = vi.fn<typeof ThreadsApi.getThread>(async (id: string) => (id === agreed.id ? agreed : outOfBudget))
vi.mock(import('@/api/threads'), () => ({ getThread: (...a) => getThread(...a) }))
const { ThreadPage } = await import('./ThreadPage')
afterEach(cleanup)

async function renderAt(id: string) {
  const r = renderWithRouter(<ThreadPage />, { at: `/w/dimagi/threads/${id}`, path: '/w/:workspace/threads/:id' })
  await screen.findByRole('heading', { level: 1 })
  return r
}

describe('the thread page', () => {
  it('shows how it ended, with the idea as agreed', async () => {
    const { container } = await renderAt(agreed.id)
    const ended = container.querySelector('[data-outcome]') as HTMLElement
    expect(within(ended).getByText('Agreed')).toBeTruthy()
    expect(within(ended).getByText('Both agree on a 60-second clip.')).toBeTruthy()
    expect(within(ended).getByText('The idea as agreed')).toBeTruthy()
  })

  it('shows the agreed idea the way the huddle does — no raw JSON, no stray "No answer yet"', async () => {
    const { container } = await renderAt(agreed.id)
    const ended = container.querySelector('[data-outcome]') as HTMLElement
    expect(ended.querySelector('[data-proposal="revised"]')).toBeTruthy()
    expect(ended.textContent).not.toMatch(/[{}]"|"\s*:/)
    expect(ended.textContent).not.toContain('No answer yet')
  })

  it('lays the messages out as a conversation, each with where its speaker stands', async () => {
    const { container } = await renderAt(agreed.id)
    const rows = [...container.querySelectorAll('[data-thread-message]')] as HTMLElement[]
    expect(rows).toHaveLength(2)
    expect(within(rows[0]).getByText('Eva')).toBeTruthy()
    expect(within(rows[0]).getByText('to Echo')).toBeTruthy()
    expect(within(rows[0]).getByText('Suggests a change')).toBeTruthy()
    expect(within(rows[0]).getByText('Offers this revised idea')).toBeTruthy()
    expect(within(rows[1]).getByText('Agrees')).toBeTruthy()
    expect(within(rows[1]).getByText('Agreed — under a minute it is.')).toBeTruthy()
    expect(within(rows[1]).getByText('What Echo was asked')).toBeTruthy()
  })
})
