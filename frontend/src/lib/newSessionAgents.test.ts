import { describe, expect, it } from 'vitest'
import { offeredForNewSessions } from './newSessionAgents'

describe('offeredForNewSessions', () => {
  it('leaves out an agent that is not general purpose', () => {
    const agents = [
      { slug: 'ada', general_purpose: true },
      { slug: 'paul-graham-ai', general_purpose: false },
      { slug: 'hal' },
    ]
    expect(offeredForNewSessions(agents).map((a) => a.slug)).toEqual(['ada', 'hal'])
  })

  it('keeps an agent whose flag is missing (an older server)', () => {
    expect(offeredForNewSessions([{ slug: 'echo', general_purpose: null }])).toHaveLength(1)
  })
})
