// Every dropdown that has a person choose an agent is `components/agents/AgentPicker`, so they all say why
// there is nothing to choose, group by workspace and keep a saved choice visible. A hand-built `<select>` whose
// empty option invites choosing an agent ("Choose an agent…", "Pick an agent") fails here: use the picker.
import { describe, expect, it } from 'vitest'

const SOURCES = import.meta.glob('./**/*.tsx', { query: '?raw', import: 'default', eager: true }) as Record<string, string>
const HAND_BUILT = /<option\s+value=["']{2}\s*>\s*(?:Choose|Pick|Select) an agent/i

describe('the agent dropdown is shared', () => {
  it('no screen builds its own agent <select>', () => {
    const offenders = Object.entries(SOURCES)
      .filter(([path]) => !path.endsWith('.test.tsx') && path !== './components/agents/AgentPicker.tsx')
      .filter(([, text]) => HAND_BUILT.test(text))
      .map(([path]) => path)
    expect(offenders).toEqual([])
  })
})
