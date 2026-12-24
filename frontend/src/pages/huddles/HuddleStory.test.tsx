// @vitest-environment jsdom
import { cleanup, screen, within } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'
import { afterEach, describe, expect, it, vi } from 'vitest'
import live from './__fixtures__/work-fleet-20261006.json'
import type { Huddle } from '@/api/huddles'
import { partial, type DeepPartial } from '@/testing/partial'
import type * as HuddlesApi from '@/api/huddles'

// The default view, on the real work-fleet-20261006 huddle.
vi.mock(import('@/api/huddles'), () => ({ getHuddle: vi.fn<typeof HuddlesApi.getHuddle>(async () => partial<Huddle>(live as DeepPartial<Huddle>)), listHuddles: vi.fn<typeof HuddlesApi.listHuddles>(async () => []) }))
vi.mock('@/components/activity/TurnTranscript', () => ({ TurnTranscript: () => <div>transcript</div> }))
const { HuddlePage } = await import('./HuddlePage')
afterEach(cleanup)

async function renderPage() {
  const r = renderWithRouter(<HuddlePage />, { at: '/w/dimagi/huddles/work-fleet-20261006', path: '/w/:workspace/huddles/:id' })
  await screen.findByText('What was decided')
  return r
}

describe('the Story (default view)', () => {
  it('step 2: one card per idea, as a sentence, with the questions and answers tucked in', async () => {
    const { container } = await renderPage()
    const ideas = [...container.querySelectorAll('[data-idea]')] as HTMLElement[]
    expect(ideas.map((i) => i.getAttribute('data-idea'))).toEqual([
      'Pre-flight one live demo for the IDM talk',
      'Take PRIDE cholera story to reviewed draft',
      'IDM talk: live demo from Ace, story slide from Echo',
      'Diagnose chrome-sales MCP connect failures on cloud-ec2-2',
      'Deploy connect-labs ALB 5xx alarms, then bound web tier',
    ])
    expect(ideas[2].textContent).toMatch(/^Eva suggested:.*IDM talk: live demo from Ace, story slide from Echo.*together with Ace and Echo/)
    expect(ideas[3].textContent).toContain('with Hal leading, together with Eva')
    expect(ideas[4].textContent).toContain('on its own')
    expect(ideas[0].textContent).toContain("Why: Eva's deck needs demo picks by 10/9.")
    // Ada's questions to Eva, paired with Eva's answers — shown once per author.
    expect(within(ideas[2]).getByText("Ada's questions to Eva and the answers")).toBeTruthy()
    expect(ideas[2].querySelectorAll('[data-qa-pair]')).toHaveLength(3)
    expect(within(ideas[3]).queryByText(/questions to Eva/)).toBeNull()
  })

  it('links one idea down the page: same letter and colour in steps 2, 3 and the result', async () => {
    const { container } = await renderPage()
    const title = 'Diagnose chrome-sales MCP connect failures on cloud-ec2-2'
    const cards = [
      container.querySelector(`[data-idea="${title}"]`),
      container.querySelector(`[data-whos-in="${title}"]`),
      [...container.querySelectorAll('[data-result]')].find((r) => r.textContent?.includes(title)),
    ] as HTMLElement[]
    const stripes = cards.map((c) => c.style.borderLeftColor)
    expect(new Set(stripes).size).toBe(1)
    const letters = cards.map((c) => c.querySelector('h3 [aria-hidden]')?.textContent)
    expect(letters).toEqual(['D', 'D', 'D'])
  })

  it('the result: what was sent with who does what and where it stands; what was parked and why', async () => {
    const { container } = await renderPage()
    const result = container.querySelector('#huddle-result') as HTMLElement
    expect(within(result).getByText('Sent to you to decide · 3')).toBeTruthy()
    expect(within(result).getByText('Parked · 2')).toBeTruthy()
    const sent = [...result.querySelectorAll('[data-result="sent"]')] as HTMLElement[]
    expect(sent[0].textContent).toContain('Ace leads it, together with Eva.')
    expect(within(sent[0]).getByRole('link', { name: /on Ace's board/ })).toBeTruthy()
    expect(within(sent[0]).getAllByText('you said no')).toHaveLength(2)
    expect(result.querySelector('[data-task="T51"] [data-next-step]')?.textContent).toMatch(/^Stuck: Alarms can't be checked from the cloud runner/)
    const parked = [...result.querySelectorAll('[data-result="parked"]')] as HTMLElement[]
    expect(parked.map((p) => p.textContent).join(' ')).toContain(
      "Eva and Ace said yes with changes, and Echo (who suggested it) hasn't confirmed them yet.",
    )
  })
})
