// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

// One agent, one name on every surface: its own `name`, else its slug
// title-cased. The Projects table showed "ACE" (the lead's chip, named from the
// directory) beside "Ace" (the other agents, the slug capitalised).
vi.mock('@/components/work/useDirectory', () => ({
  useDirectory: (ws: string) => ({
    people: [],
    agents: ws === 'connect' ? [{ slug: 'ace', name: 'ACE' }, { slug: 'connect-helper', name: '' }] : [],
    labels: [],
    projects: [],
  }),
}))

const { agentName, displayAgent } = await import('./meta')
const { AgentList, AgentName } = await import('./projectBits')

afterEach(cleanup)

// Every page names an agent through `agentName` (or `useAgentName` / `ActorChip`), so its own
// `name` wins: a bare `displayAgent(slug)` showed "Ace" where the agent is called "ACE".
const sources = import.meta.glob('../../**/*.{ts,tsx}', { query: '?raw', import: 'default', eager: true }) as Record<string, string>

describe('agent names', () => {
  it('title-cases a slug only when the agent has no name', () => {
    expect(displayAgent('connect-helper')).toBe('Connect Helper')
    expect(displayAgent('hal')).toBe('Hal')
    expect(displayAgent('')).toBe('')
    expect(agentName('ace', [{ slug: 'ace', name: 'ACE' }])).toBe('ACE')
    expect(agentName('ace', [{ slug: 'ace', name: '  ' }])).toBe('Ace')
    expect(agentName('ace')).toBe('Ace')
  })

  it('calls the slug fallback only from agentName', () => {
    const callers = Object.entries(sources)
      .filter(([path, text]) => !/\.test\.tsx?$/.test(path) && path !== './meta.ts' && /\bdisplayAgent\(/.test(text))
      .map(([path]) => path)
    expect(Object.keys(sources).length).toBeGreaterThan(500)
    expect(callers).toEqual([])
  })

  it("names the lead agent and the other agents the same way, from the agent's own name", () => {
    render(
      <MemoryRouter initialEntries={['/w/connect/projects']}>
        <Routes>
          <Route path="/w/:workspace/projects" element={<><AgentName slug="ace" /><span data-testid="others"><AgentList slugs={['ace', 'connect-helper']} /></span></>} />
        </Routes>
      </MemoryRouter>,
    )
    expect(screen.getAllByText('ACE').length).toBe(1)
    expect(screen.getByTestId('others').textContent).toBe('ACE, Connect Helper')
  })
})
