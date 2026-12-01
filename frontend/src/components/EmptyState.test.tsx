// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { EMPTY_VALUE, EmptyState, EmptyValue } from './EmptyState'

afterEach(cleanup)

describe('EmptyState', () => {
  it('says the sentence, a line more and the one action', () => {
    render(
      <EmptyState title="No projects yet." action={<button>New project</button>}>
        A project is a piece of work with an end.
      </EmptyState>,
    )
    expect(screen.getByText('No projects yet.')).toBeTruthy()
    expect(screen.getByText('A project is a piece of work with an end.')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'New project' })).toBeTruthy()
  })

  it('is just the sentence when there is nothing more to say or do', () => {
    render(<EmptyState title="No runs match these filters." />)
    const box = screen.getByTestId('empty-state')
    expect(box.textContent).toBe('No runs match these filters.')
    expect(box.querySelectorAll('p')).toHaveLength(1)
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('is not a heading, so it never adds to the page outline', () => {
    render(<EmptyState title="No sessions yet" />)
    expect(screen.queryByRole('heading')).toBeNull()
  })
})

describe('EmptyValue', () => {
  it('is always "—", with an optional reason on hover', () => {
    expect(EMPTY_VALUE).toBe('—')
    render(<EmptyValue title="No runs yet" />)
    expect(screen.getByTitle('No runs yet').textContent).toBe('—')
  })
})
