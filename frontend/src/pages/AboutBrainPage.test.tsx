// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { AboutBrainPage, LIMITS, MEASURES, STEPS } from './AboutBrainPage'

afterEach(cleanup)

describe('AboutBrainPage', () => {
  it('explains how it learns and how it is measured, one card each', () => {
    render(<AboutBrainPage />)
    for (const [name, items] of [
      ['How it works', STEPS],
      ['How we know it is working', MEASURES],
    ] as const) {
      const section = screen.getByRole('heading', { level: 2, name }).closest('section')!
      expect(section.querySelectorAll('h3')).toHaveLength(items.length)
    }
    expect(screen.getAllByRole('listitem')).toHaveLength(LIMITS.length)
  })
})
