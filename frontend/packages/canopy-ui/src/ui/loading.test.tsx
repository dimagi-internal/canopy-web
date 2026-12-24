// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import { Loading } from './loading'

afterEach(cleanup)

describe('Loading', () => {
  it('says what is loading once, and draws as many bars as asked, hidden from a screen reader', () => {
    render(<Loading label="Loading tasks…" rows={5} />)
    const status = screen.getByRole('status')
    expect(status.textContent).toBe('Loading tasks…')
    expect(status.querySelectorAll('[aria-hidden="true"]')).toHaveLength(5)
  })

  it('is only the words when inline', () => {
    render(<Loading inline />)
    expect(screen.getByRole('status').innerHTML).toBe('Loading…')
  })
})
