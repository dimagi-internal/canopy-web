// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { SharedWithList } from './SharedWithList'
import { SHOW_ALL_UP_TO, ShareWithPicker, type ShareRecipient } from './ShareWithPicker'

afterEach(cleanup)

const CHOICES: ShareRecipient[] = [
  { kind: 'team', id: 't1', name: 'Board', group: 'Teams', detail: 'Advisor One' },
  { kind: 'agent', id: '1', name: 'Hal', group: 'Agents' },
  { kind: 'agent', id: '2', name: 'Echo', group: 'Agents' },
]

describe('ShareWithPicker', () => {
  it('lists choices by group and adds the one picked', () => {
    const onAdd = vi.fn()
    render(<ShareWithPicker choices={CHOICES} onAdd={onAdd} empty="none" />)
    expect(screen.getByText('Teams')).toBeTruthy()
    expect(screen.getByText('Agents')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Add team Board' }))
    expect(onAdd).toHaveBeenCalledWith(CHOICES[0])
  })

  it('filters as the person types', () => {
    render(<ShareWithPicker choices={CHOICES} onAdd={vi.fn()} empty="none" label="Add" />)
    fireEvent.change(screen.getByRole('searchbox', { name: 'Add' }), { target: { value: 'ech' } })
    expect(screen.queryByRole('button', { name: 'Add agent Hal' })).toBeNull()
    expect(screen.getByRole('button', { name: 'Add agent Echo' })).toBeTruthy()
    fireEvent.change(screen.getByRole('searchbox', { name: 'Add' }), { target: { value: 'zzz' } })
    expect(screen.getByText('Nothing matches.')).toBeTruthy()
  })

  it('waits for letters when there are many choices', () => {
    const many = Array.from({ length: SHOW_ALL_UP_TO + 1 }, (_, i) => ({ kind: 'agent' as const, id: String(i), name: `A${i}` }))
    render(<ShareWithPicker choices={many} onAdd={vi.fn()} empty="none" />)
    expect(screen.queryByRole('button', { name: 'Add agent A0' })).toBeNull()
    expect(screen.getByText(`Type a name to see the ${many.length} choices.`)).toBeTruthy()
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
    fireEvent.click(screen.getByRole('button', { name: 'Remove Board' }))
    expect(onRemove).toHaveBeenCalledWith(rows[1])
  })

  it('says when it is shared with nobody', () => {
    render(<SharedWithList rows={[]} onRemove={vi.fn()} empty="Nobody yet." />)
    expect(screen.getByTestId('shared-with-empty').textContent).toBe('Nobody yet.')
  })
})
