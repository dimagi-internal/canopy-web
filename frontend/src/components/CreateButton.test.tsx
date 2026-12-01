// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { MemoryRouter } from 'react-router-dom'
import { CreateButton } from './CreateButton'

afterEach(cleanup)

describe('CreateButton', () => {
  it('is a link to a create page when given `to`, with the same look as the button', () => {
    render(
      <MemoryRouter>
        <CreateButton to="/w/dimagi/agents/new">New agent</CreateButton>
        <CreateButton onClick={() => {}}>New project</CreateButton>
      </MemoryRouter>,
    )
    const link = screen.getByRole('link', { name: 'New agent' })
    const button = screen.getByRole('button', { name: 'New project' })
    expect(link.getAttribute('href')).toBe('/w/dimagi/agents/new')
    expect(link.className).toBe(button.className)
    expect(link.querySelector('svg')).toBeTruthy()
  })

  it('is a button that calls onClick', () => {
    const onClick = vi.fn()
    render(<CreateButton onClick={onClick}>New task</CreateButton>)
    fireEvent.click(screen.getByRole('button', { name: 'New task' }))
    expect(onClick).toHaveBeenCalledOnce()
  })
})
