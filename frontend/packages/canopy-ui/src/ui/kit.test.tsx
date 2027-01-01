// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

import { Chip } from './chip'
import { Clamp } from './clamp'
import { askText, confirmAction, ConfirmHost, showNotice } from './confirm'
import { ContextMenu, ContextMenuItem } from './context-menu'
import { Field } from './field'
import { Input } from './input'
import { Segmented } from './segmented'
import { Switch } from './switch'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
})

describe('Switch', () => {
  it('is a named switch that reports the value it would become', () => {
    const change = vi.fn()
    const { rerender } = render(<Switch checked={false} onCheckedChange={change} label="Pause it" />)
    const el = screen.getByRole('switch', { name: 'Pause it' })
    expect(el.getAttribute('aria-checked')).toBe('false')
    fireEvent.click(el)
    expect(change).toHaveBeenLastCalledWith(true)
    rerender(<Switch checked onCheckedChange={change} label="Pause it" disabled />)
    fireEvent.click(el)
    expect(change).toHaveBeenCalledTimes(1)
  })
})

describe('confirmAction', () => {
  it('asks in the app and answers with the button pressed', async () => {
    render(<ConfirmHost />)
    const yes = confirmAction({ title: 'Delete “Weekly”?', body: 'Its past runs stay.', action: 'Delete', destructive: true })
    const dialog = await screen.findByRole('alertdialog')
    expect(dialog.textContent).toContain('Its past runs stay.')
    fireEvent.click(screen.getByRole('button', { name: 'Delete' }))
    await expect(yes).resolves.toBe(true)

    const no = confirmAction('Leave?')
    fireEvent.click(await screen.findByRole('button', { name: 'Cancel' }))
    await expect(no).resolves.toBe(false)
  })

  it('counts Escape, and a second question over the first, as no', async () => {
    render(<ConfirmHost />)
    const first = confirmAction('One?')
    const second = confirmAction('Two?')
    await expect(first).resolves.toBe(false)
    fireEvent.keyDown(await screen.findByRole('alertdialog'), { key: 'Escape' })
    await expect(second).resolves.toBe(false)
  })

  it('uses the browser’s own box where nothing draws the question', async () => {
    const box = vi.spyOn(window, 'confirm').mockReturnValue(true)
    await expect(confirmAction({ title: 'Delete it?', body: 'For good.' })).resolves.toBe(true)
    expect(box).toHaveBeenCalledWith('Delete it?\n\nFor good.')
  })
})

describe('askText and showNotice', () => {
  it('gives back the words, or null when nothing was entered', async () => {
    render(<ConfirmHost />)
    const reply = askText({ title: 'Name this list', label: 'Name' })
    fireEvent.change(await screen.findByLabelText('Name'), { target: { value: 'Mine' } })
    fireEvent.submit(screen.getByLabelText('Name').closest('form')!)
    await expect(reply).resolves.toBe('Mine')

    const left = askText({ title: 'Name this list', label: 'Name' })
    fireEvent.click(await screen.findByRole('button', { name: 'Cancel' }))
    await expect(left).resolves.toBeNull()
  })

  it('tells with one button and no question', async () => {
    render(<ConfirmHost />)
    showNotice('Could not delete it', 'It is in use.')
    expect((await screen.findByRole('alertdialog')).textContent).toContain('It is in use.')
    expect(screen.queryByRole('button', { name: 'Cancel' })).toBeNull()
  })
})

describe('Segmented', () => {
  it('moves the choice with the arrow keys and is one stop for Tab', () => {
    const change = vi.fn()
    const options = [{ value: 'a', label: 'A' }, { value: 'b', label: 'B' }, { value: 'c', label: 'C' }] as const
    render(<Segmented label="Which" value="a" options={options} onChange={change} />)
    expect(screen.getAllByRole('radio').map((r) => r.tabIndex)).toEqual([0, -1, -1])
    fireEvent.keyDown(screen.getByRole('radio', { name: 'A' }), { key: 'ArrowLeft' })
    expect(change).toHaveBeenLastCalledWith('c')
    expect(document.activeElement).toBe(screen.getByRole('radio', { name: 'C' }))
  })

  it('leaves every option unpicked, and still reachable, when the value is none of them', () => {
    render(<Segmented label="Which" value={null} options={[{ value: 'a', label: 'A' }]} onChange={() => {}} />)
    const only = screen.getByRole('radio', { name: 'A' })
    expect(only.getAttribute('aria-checked')).toBe('false')
    expect(only.tabIndex).toBe(0)
  })
})

describe('Chip', () => {
  it('says whether it is on and reports what it would become', () => {
    const change = vi.fn()
    render(<Chip pressed count={3} onPressedChange={change}>Late</Chip>)
    const chip = screen.getByRole('button', { name: /Late\s*3/ })
    expect(chip.getAttribute('aria-pressed')).toBe('true')
    fireEvent.click(chip)
    expect(change).toHaveBeenCalledWith(false)
  })
})

describe('ContextMenu', () => {
  it('takes focus, moves between items it can press, and closes on Escape', async () => {
    const dismiss = vi.fn()
    render(
      <ContextMenu x={0} y={0} title="Row" onDismiss={dismiss}>
        <ContextMenuItem>One</ContextMenuItem>
        <ContextMenuItem disabled>Two</ContextMenuItem>
        <ContextMenuItem>Three</ContextMenuItem>
      </ContextMenu>,
    )
    const menu = screen.getByRole('menu', { name: 'Row' })
    expect(document.activeElement).toBe(menu)
    fireEvent.keyDown(menu, { key: 'ArrowDown' })
    fireEvent.keyDown(menu, { key: 'ArrowDown' })
    expect(document.activeElement).toBe(screen.getByRole('menuitem', { name: 'Three' }))
    await waitFor(() => {
      fireEvent.keyDown(document, { key: 'Escape' })
      expect(dismiss).toHaveBeenCalled()
      // An element nothing changes: a waitFor that acts on the page it watches can ask itself forever.
    }, { container: document.createElement('div') })
  })
})

describe('Field', () => {
  it('ties the label, the hint and the error to its control', async () => {
    const { rerender } = render(<Field label="Name" hint="Shown to everyone"><Input /></Field>)
    const input = screen.getByLabelText('Name')
    expect(document.getElementById(input.getAttribute('aria-describedby')!)?.textContent).toBe('Shown to everyone')
    rerender(<Field label="Name" hint="Shown to everyone" error="Give it a name"><Input /></Field>)
    await waitFor(() => expect(screen.getByRole('alert').textContent).toBe('Give it a name'))
    expect(input.getAttribute('aria-invalid')).toBe('true')
    expect(screen.queryByText('Shown to everyone')).toBeNull()
  })
})

describe('Clamp', () => {
  it('offers the rest only when something is hidden', () => {
    render(<Clamp>short</Clamp>)
    expect(screen.queryByRole('button')).toBeNull()
    cleanup()
    vi.spyOn(Element.prototype, 'scrollHeight', 'get').mockReturnValue(400)
    vi.spyOn(Element.prototype, 'clientHeight', 'get').mockReturnValue(100)
    render(<Clamp>long</Clamp>)
    const more = screen.getByRole('button', { name: 'Show all' })
    fireEvent.click(more)
    expect(screen.getByRole('button', { name: 'Show less' }).getAttribute('aria-expanded')).toBe('true')
  })
})
