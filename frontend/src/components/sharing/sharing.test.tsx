// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { SharedWithList } from './SharedWithList'
import { ShareWithPicker, type ShareRecipient } from './ShareWithPicker'

afterEach(cleanup)

const CHOICES: ShareRecipient[] = [
  { kind: 'team', id: 't1', name: 'Board', group: 'Teams', detail: 'Advisor One' },
  { kind: 'agent', id: '1', name: 'Hal', group: 'Agents' },
  { kind: 'agent', id: '2', name: 'Echo', group: 'Agents' },
]

describe('ShareWithPicker', () => {
  const box = (name = 'Add') => screen.getByRole('combobox', { name })

  it('lists every choice by group once clicked, with no typing, and adds the one picked', () => {
    const onAdd = vi.fn()
    render(<ShareWithPicker choices={CHOICES} onAdd={onAdd} empty="none" />)
    expect(screen.queryByRole('listbox')).toBeNull()
    fireEvent.click(box())
    expect(box().getAttribute('aria-expanded')).toBe('true')
    expect(screen.getByRole('group', { name: 'Teams' })).toBeTruthy()
    expect(screen.getByRole('group', { name: 'Agents' })).toBeTruthy()
    expect(screen.getAllByRole('option')).toHaveLength(3)
    fireEvent.click(screen.getByRole('option', { name: 'Add team Board' }))
    expect(onAdd).toHaveBeenCalledWith(CHOICES[0])
    expect(screen.queryByRole('listbox')).toBeNull()
  })

  it('shows a long list in full too: typing only narrows it', () => {
    const many = Array.from({ length: 27 }, (_, i) => ({ kind: 'agent' as const, id: String(i), name: `Agent ${i}` }))
    render(<ShareWithPicker choices={many} onAdd={vi.fn()} empty="none" />)
    fireEvent.focus(box())
    expect(screen.getAllByRole('option')).toHaveLength(27)
    fireEvent.change(box(), { target: { value: 'agent 2' } })
    expect(screen.getAllByRole('option').map((o) => o.textContent)).toEqual(
      ['Agent 2', 'Agent 20', 'Agent 21', 'Agent 22', 'Agent 23', 'Agent 24', 'Agent 25', 'Agent 26'])
  })

  it('filters as the person types', () => {
    render(<ShareWithPicker choices={CHOICES} onAdd={vi.fn()} empty="none" label="Add" />)
    fireEvent.change(box(), { target: { value: 'ech' } })
    expect(screen.queryByRole('option', { name: 'Add agent Hal' })).toBeNull()
    expect(screen.getByRole('option', { name: 'Add agent Echo' })).toBeTruthy()
    fireEvent.change(box(), { target: { value: 'zzz' } })
    expect(screen.getByText('Nothing matches.')).toBeTruthy()
  })

  it('picks with the keyboard: Down to open and move, Enter to add, Escape to close', () => {
    const onAdd = vi.fn()
    render(<ShareWithPicker choices={CHOICES} onAdd={onAdd} empty="none" />)
    fireEvent.keyDown(box(), { key: 'ArrowDown' })
    expect(box().getAttribute('aria-expanded')).toBe('true')
    fireEvent.keyDown(box(), { key: 'ArrowDown' })
    fireEvent.keyDown(box(), { key: 'Enter' })
    expect(onAdd).toHaveBeenCalledWith(CHOICES[1])
    fireEvent.keyDown(box(), { key: 'ArrowDown' })
    fireEvent.keyDown(box(), { key: 'Escape' })
    expect(box().getAttribute('aria-expanded')).toBe('false')
  })

  it('stays shut while disabled', () => {
    render(<ShareWithPicker choices={CHOICES} onAdd={vi.fn()} empty="none" disabled />)
    fireEvent.focus(box())
    expect(screen.queryByRole('listbox')).toBeNull()
  })

  it('says why there is nothing to choose', () => {
    render(<ShareWithPicker choices={[]} onAdd={vi.fn()} empty="Nobody to share with." />)
    expect(screen.getByTestId('share-with-picker-empty').textContent).toBe('Nobody to share with.')
  })
})

describe('SharedWithList', () => {
  it('shows each row with its members, and Remove on all but a fixed one', () => {
    const onRemove = vi.fn()
    const rows = [
      { key: 'o', kind: 'agent' as const, name: 'Eva', note: 'its owner', fixed: true },
      { key: 't1', kind: 'team' as const, name: 'Board', members: [{ key: '5', kind: 'agent' as const, name: 'Advisor One', note: 'joins when you save', warn: true }] },
    ]
    render(<SharedWithList rows={rows} onRemove={onRemove} />)
    expect(screen.queryByRole('button', { name: 'Remove Eva' })).toBeNull()
    expect(screen.getByTestId('shared-with-team-t1').textContent).toContain('Advisor One')
    // Each row is marked with its kind's icon, named for a screen reader.
    expect(within(screen.getByTestId('shared-with-team-t1')).getByRole('img', { name: 'Team' })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Remove Board' }))
    expect(onRemove).toHaveBeenCalledWith(rows[1])
  })

  it('says when it is shared with nobody', () => {
    render(<SharedWithList rows={[]} onRemove={vi.fn()} empty="Nobody yet." />)
    expect(screen.getByTestId('shared-with-empty').textContent).toBe('Nobody yet.')
  })
})
