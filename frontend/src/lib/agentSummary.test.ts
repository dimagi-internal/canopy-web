import { describe, expect, it } from 'vitest'
import { agentSummary } from './agentSummary'

// Verbatim from canopy packages/canopy_agent_factory/canopy_agent_factory/_factory.py
// (`_PLUGIN_JSON` "description"). Keep in step with that template.
const FACTORY_TEMPLATE =
  '{{AGENT_NAME}} — {{MANDATE}} Built on the canopy agent operating model: a turn-driven persona with reads-free / writes-gated guarding, with outbound actions that follow the turn mode.'

const fromFactory = (name: string, mandate: string) =>
  FACTORY_TEMPLATE.replace('{{AGENT_NAME}}', name).replace('{{MANDATE}}', mandate)

describe('agentSummary', () => {
  it('reduces the exact factory template to the mandate', () => {
    expect(agentSummary('Neo', fromFactory('Neo', 'Creates work orders, drafts plans, and prepares high-gloss reports'))).toBe(
      'Creates work orders, drafts plans, and prepares high-gloss reports',
    )
  })

  it('handles the older factory wording (human-approved outbound actions)', () => {
    expect(
      agentSummary(
        'Sift',
        'Sift — Manage the Connect roadmap and backlogs Built on the canopy agent operating model: a turn-driven persona with reads-free / writes-gated guarding and human-approved outbound actions.',
      ),
    ).toBe('Manage the Connect roadmap and backlogs')
  })

  it.each([
    ['matches the name case-insensitively', 'Otto', 'otto — develops connect-hub', 'develops connect-hub'],
    ['accepts an en dash as the lead separator', 'Lex', 'Lex – personal agent', 'personal agent'],
    ['accepts a hyphen as the lead separator', 'Lex', 'Lex - personal agent', 'personal agent'],
    ['keeps a name that is not a lead (no separator after it)', 'Hal', 'Hal helps with canopy', 'Hal helps with canopy'],
    ['strips the operating-model sentence even without a name lead', 'Ace',
      'Runs opportunities. Built on the canopy agent operating model: x.', 'Runs opportunities.'],
    ['returns an empty string for no description', 'Echo', '', ''],
  ])('%s', (_, name, description, summary) => {
    expect(agentSummary(name, description)).toBe(summary)
  })

  it('is empty when the description is only boilerplate', () => {
    expect(agentSummary('Neo', fromFactory('Neo', '').replace('—  ', '— '))).toBe('')
  })

  it('leaves a hand-written description alone', () => {
    const d = 'Connect division assistant. Can update the website and supports operational tasks.'
    expect(agentSummary('Jarvis', d)).toBe(d)
  })
})
