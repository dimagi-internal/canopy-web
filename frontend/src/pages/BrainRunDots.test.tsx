// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import { RunDots } from './BrainFindingViz'

const at = '2026-12-03T06:00:00Z'

describe('RunDots', () => {
  afterEach(cleanup)

  it('says in words how many of the latest runs did not read cleanly, and what a run reported', () => {
    render(<RunDots runs={[
      { run: 20, health: 'ok', served: 3, unreceived: 0, problems: [], created_at: at },
      { run: 19, health: 'blind', served: 4, unreceived: 4, problems: [{ kind: 'read', detail: 'answer too large', sources: [] }], created_at: at },
    ]} />)
    expect(screen.getByText('1 of 2 not clean')).toBeTruthy()
    expect(screen.getByRole('img', { name: '2 latest runs, 1 did not read cleanly' })).toBeTruthy()
    expect(document.querySelector('title')?.textContent).toContain('Run 19: None arrived, 4 of 4 not read\nread: answer too large')
  })

  it('says why sessions did not arrive', () => {
    render(<RunDots runs={[
      { run: 18, health: 'partial', served: 13, unreceived: 3, problems: [], created_at: at,
        unconfirmed: [{ reason: 'skipped', count: 3, text: 'the run confirmed a different page' }] },
    ]} />)
    expect(document.querySelector('title')?.textContent).toContain(
      '3 of 13 not read\n3 not read: the run confirmed a different page')
  })

  it('counts a run that failed, and not one still running', () => {
    render(<RunDots runs={[
      { run: 3, health: 'running', served: 0, unreceived: 0, problems: [], created_at: at },
      { run: 2, health: 'failed', served: 0, unreceived: 0, problems: [], created_at: at },
    ]} />)
    expect(screen.getByText('1 of 2 not clean')).toBeTruthy()
  })
})
