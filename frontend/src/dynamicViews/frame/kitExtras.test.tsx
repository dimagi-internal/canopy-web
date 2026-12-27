// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'
import { Button, Form, NavigateContext, Table } from './kit'
import { ConnectPrompt, Dialog, Money, MoneyInput } from './kitExtras'
import { money } from './money'

afterEach(cleanup)

function Page() {
  const [open, setOpen] = useState(false)
  return (
    <>
      <button onClick={() => setOpen(true)}>Open</button>
      {open && <Dialog title="Edit" onClose={() => setOpen(false)} actions={<Button>Save</Button>}><input aria-label="Name" /></Dialog>}
    </>
  )
}

describe('Dialog', () => {
  it('is a named modal that takes the focus, keeps it, and gives it back on Escape', () => {
    render(<Page />)
    const opener = screen.getByText('Open')
    opener.focus()
    fireEvent.click(opener)
    expect(screen.getByRole('dialog', { name: 'Edit' }).getAttribute('aria-modal')).toBe('true')
    expect(document.activeElement).toBe(screen.getByLabelText('Name'))
    screen.getByText('Save').focus()
    fireEvent.keyDown(document.activeElement!, { key: 'Tab' })
    expect(document.activeElement).toBe(screen.getByLabelText('Close'))
    fireEvent.keyDown(document.activeElement!, { key: 'Tab', shiftKey: true })
    expect(document.activeElement).toBe(screen.getByText('Save'))
    fireEvent.keyDown(document.activeElement!, { key: 'Escape' })
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(document.activeElement).toBe(opener)
  })

  it('closes only the newest on Escape', () => {
    const [outer, inner] = [vi.fn(), vi.fn()]
    render(<Dialog title="Outer" onClose={outer}><Dialog title="Inner" onClose={inner} /></Dialog>)
    fireEvent.keyDown(document.body, { key: 'Escape' })
    expect(outer.mock.calls.length + inner.mock.calls.length).toBe(1)
  })
})

describe('money on a page', () => {
  it('hands on a plain amount, and holds a form back while it is not one', () => {
    const [change, submit] = [vi.fn(), vi.fn()]
    render(<Form onSubmit={submit}><MoneyInput label="Amount" onChange={change} /><Button type="submit">Go</Button></Form>)
    const input = screen.getByLabelText('Amount')
    fireEvent.change(input, { target: { value: '12,3' } })
    expect(change).toHaveBeenLastCalledWith(null)
    fireEvent.click(screen.getByText('Go'))
    expect(submit).not.toHaveBeenCalled()
    fireEvent.change(input, { target: { value: '1,234.50' } })
    expect(change).toHaveBeenLastCalledWith('1234.50')
    fireEvent.click(screen.getByText('Go'))
    expect(submit).toHaveBeenCalledOnce()
  })

  it('keeps what is typed when the page echoes it, and takes a new value', () => {
    const { rerender } = render(<MoneyInput label="Amount" value={null} />)
    const input = screen.getByLabelText('Amount') as HTMLInputElement
    fireEvent.change(input, { target: { value: '1,000' } })
    rerender(<MoneyInput label="Amount" value="1000" />)
    expect(input.value).toBe('1,000')
    rerender(<MoneyInput label="Amount" value="7.25" />)
    expect(input.value).toBe('7.25')
  })

  it('shows what is not an amount as it is, and sorts a column by value', () => {
    render(<Money value="n/a" />)
    expect(screen.getByText('n/a')).toBeTruthy()
    render(<Table rows={[{ a: '100' }, { a: '20' }]} columns={[{ key: 'a', label: 'Amount', compare: (x, y) => money.compare(x.a as string, y.a as string) }]} />)
    fireEvent.click(screen.getByText('Amount'))
    expect(screen.getAllByRole('cell').map((c) => c.textContent)).toEqual(['20', '100'])
  })
})

describe('ConnectPrompt', () => {
  it('offers the button only when connecting would fix it', () => {
    const go = vi.fn()
    const draw = (error: unknown) => <NavigateContext.Provider value={go}><ConnectPrompt error={error} /></NavigateContext.Provider>
    const { rerender, container } = render(draw(null))
    expect(container.textContent).toBe('')
    rerender(draw(new Error('Not declared.')))
    expect(screen.queryByRole('button')).toBeNull()
    rerender(draw(Object.assign(new Error('Not connected.'), { connect_url: 'https://canopy.example/c' })))
    fireEvent.click(screen.getByRole('button', { name: 'Connect' }))
    expect(go).toHaveBeenCalledWith('https://canopy.example/c')
  })
})
