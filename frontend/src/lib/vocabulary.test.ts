import { describe, expect, it } from 'vitest'

import { approvalModeHelp, approvalModeLabel, ruleSourceLabel, runsInLabel, triggerLabel } from './vocabulary'

describe('triggerLabel', () => {
  it.each([
    ['canopy_web_chat', 'Web'],
    ['canopy_scheduler', 'Schedule'],
    ['email', 'Email'],
    ['slack', 'Slack'],
    ['api', 'API'],
    ['task', 'Task'],
    ['local', 'Local'],
    ['site_message', 'Site'],
  ])('says %s as %s', (origin, word) => {
    expect(triggerLabel(origin)).toBe(word)
  })

  it('shows an origin it does not know as itself, and nothing as a dash', () => {
    expect(triggerLabel('new_source')).toBe('new_source')
    expect(triggerLabel('')).toBe('—')
    expect(triggerLabel(null)).toBe('—')
  })
})

describe('ruleSourceLabel', () => {
  it('says a rule source as its trigger word', () => {
    expect(ruleSourceLabel('canopy_web_chat')).toBe('Web')
    expect(ruleSourceLabel('canopy_scheduler')).toBe('Schedule')
    expect(ruleSourceLabel('api')).toBe('API')
  })

  it('tells ace-web apart from other API callers, so no two sources share a word', () => {
    expect(ruleSourceLabel('ace_web')).toBe('API (ace-web)')
    expect(triggerLabel('ace_web')).toBe('API (ace-web)')
  })
})

describe('approvalModeLabel', () => {
  it('says manual as Asks first and auto as Acts on its own', () => {
    expect(approvalModeLabel('manual')).toBe('Asks first (manual)')
    expect(approvalModeLabel('auto')).toBe('Acts on its own (auto)')
  })

  it('is empty before a mode is set, and has help for each mode', () => {
    expect(approvalModeLabel('')).toBe('')
    expect(approvalModeHelp('manual')).toMatch(/approve/)
    expect(approvalModeHelp('auto')).toMatch(/without waiting/)
  })
})

describe('runsInLabel', () => {
  it('names the cloud, or whose computer', () => {
    expect(runsInLabel('cloud', 'Jonathan Jackson')).toBe('Canopy cloud')
    expect(runsInLabel('local', 'Jonathan Jackson')).toBe("Jonathan Jackson's computer")
    expect(runsInLabel('local', '')).toBe('A person’s computer')
  })

  it('is empty when nothing runs it yet', () => {
    expect(runsInLabel(null, 'x')).toBe('')
  })
})
