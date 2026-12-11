// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import { AgentPicker } from './AgentPicker'

afterEach(cleanup)

describe('AgentPicker', () => {
  it('says why there is nothing to choose instead of an empty dropdown', () => {
    render(<AgentPicker agents={[]} value="" onChange={() => {}} empty="No agent may coach here." />)
    expect(screen.getByTestId('agent-picker-empty').textContent).toBe('No agent may coach here.')
    expect(screen.queryByRole('combobox')).toBeNull()
  })

  it('offers the agents and reports the choice', () => {
    const onChange = vi.fn()
    render(<AgentPicker agents={[{ slug: 'ada', name: 'Ada' }]} value="" onChange={onChange} empty="none" />)
    fireEvent.change(screen.getByLabelText('Agent'), { target: { value: 'ada' } })
    expect(onChange).toHaveBeenCalledWith('ada')
  })

  it('groups choices by workspace when they span more than one', () => {
    const { container } = render(
      <AgentPicker value="" onChange={() => {}} empty="none" agents={[
        { slug: 'bailey', name: 'Bailey', workspace: 'marshellis' }, { slug: 'ada', name: 'Ada', workspace: 'dimagi' },
      ]} />,
    )
    expect([...container.querySelectorAll('optgroup')].map((g) => g.label)).toEqual(['marshellis', 'dimagi'])
  })

  it('keeps a saved choice that is no longer offered visible, marked', () => {
    render(<AgentPicker agents={[]} value="gone" onChange={() => {}} empty="none" />)
    expect(screen.getByRole('option', { name: "gone (you can't use this one now)" })).toBeTruthy()
  })
})
