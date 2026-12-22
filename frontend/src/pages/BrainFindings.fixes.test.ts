import { describe, expect, it } from 'vitest'

import { fixRefText, outcomeText } from './BrainFindings'

describe('what fixed a finding, in words', () => {
  it('names a regression test by its repo, path and test', () => {
    expect(fixRefText({ kind: 'test', url: 'https://github.com/a/b/blob/HEAD/t/test_x.py#test_y%5B1%5D' }))
      .toBe('Test a/b t/test_x.py::test_y[1]')
    expect(fixRefText({ kind: 'test', url: 'https://github.com/a/b/blob/HEAD/src/x.test.ts' }))
      .toBe('Test a/b src/x.test.ts')
    expect(fixRefText({ kind: 'pr', url: 'https://github.com/a/b/pull/3' })).toBe('Pull request a/b#3')
  })

  it('says whether the numbers moved after the fix', () => {
    const w = { start: '2026-12-01', end: '2026-12-15' }
    expect(outcomeText({
      signal: 'agent_failed_runs:hal', derived: true, verdict: 'improved',
      before: { ...w, bad: 10, total: 40, rate: 0.25 }, after: { ...w, bad: 1, total: 40, rate: 0.025 },
    })).toBe("Hal's failed runs: 25% of 40 before, 2.5% of 40 after — improved (read from the agent it belongs to).")
    expect(outcomeText({
      signal: 'mcp_tool_errors:brain_*', derived: false, verdict: 'too_few',
      before: { ...w, bad: 0, total: 0, rate: null }, after: { ...w, bad: 0, total: 3, rate: 0 },
    })).toBe('Errors from brain_*: none of 0 before, 0% of 3 after — too few to tell.')
    expect(outcomeText({
      signal: 'area_metric:shop/cart:actions', derived: false, verdict: 'improved',
      before: { ...w, bad: 20, total: 2, rate: 10 }, after: { ...w, bad: 60, total: 1, rate: 60 },
    })).toBe('shop/cart actions a week: 10 before, 60 after — improved.')
    expect(outcomeText({
      signal: 'area_metric:shop/cart:errors', derived: false, verdict: 'no_change',
      before: { ...w, bad: 5, total: 100, rate: 0.05 }, after: { ...w, bad: 5, total: 100, rate: 0.05 },
    })).toBe('shop/cart errors: 5% before, 5% after — did not move.')
  })
})
