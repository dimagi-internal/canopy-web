// @vitest-environment jsdom
//
// A specialty on its page: it says when its agents use it, and turning a project into one
// asks for that line before anything is saved.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen } from '@testing-library/react'
import type { ProjectDetail } from '@/api/work'
import { renderWithRouter } from '@/testing/render'

vi.mock('@/components/work/useDirectory', () => ({
  useDirectory: () => ({ people: [], agents: [], labels: [], projects: [] }),
  invalidateDirectory: () => {},
}))
const { PropertyHeader } = await import('./ProjectProperties')

const project = (over: Record<string, unknown>) =>
  ({
    id: 1, name: 'Programmer', workspace: 'dimagi', handle: 'programmer', address: 'dimagi/programmer', url: '/w/dimagi/projects/programmer',
    outcome: '', status: 'active', visibility: 'workspace', kind: 'project', use_when: '', may_edit: true, links: [], member_agents: [],
    ext_id: '', drive_folder_url: '', repo_slug: '', ...over,
  }) as unknown as ProjectDetail

afterEach(cleanup)

describe('PropertyHeader: a specialty', () => {
  it('shows when to use it, and saves a change to the line', () => {
    const save = vi.fn(async () => {})
    renderWithRouter(<PropertyHeader detail={project({ kind: 'specialty', use_when: 'writing code' })} workspace="dimagi" onSave={save} />)
    expect(screen.getByTestId('specialty-badge')).toBeTruthy()
    expect(screen.getByText('Used by')).toBeTruthy()
    const line = screen.getByLabelText('Use when', { selector: 'textarea' })
    fireEvent.change(line, { target: { value: 'reviewing code' } })
    fireEvent.blur(line)
    expect(save).toHaveBeenCalledWith({ use_when: 'reviewing code' })
  })

  it('leads with what good looks like and who uses it, without the fields of a piece of work', () => {
    renderWithRouter(
      <PropertyHeader detail={project({ kind: 'specialty', use_when: 'writing code', outcome: 'Every change is tested.', member_agents: ['eva'] })} workspace="dimagi" onSave={vi.fn(async () => {})} />,
    )
    expect(screen.getByRole('heading', { name: 'What good looks like' })).toBeTruthy()
    expect(screen.getByTestId('project-properties').querySelector('dt')?.textContent).toBe('Used by')
    for (const label of ['Health', 'Priority', 'Start', 'Target', 'Main screen']) expect(screen.queryByText(label)).toBeNull()
  })

  it('keeps those fields on a project', () => {
    renderWithRouter(<PropertyHeader detail={project({ outcome: 'Shipped.' })} workspace="dimagi" onSave={vi.fn(async () => {})} />)
    expect(screen.queryByRole('heading', { name: 'What good looks like' })).toBeNull()
    for (const label of ['Status', 'Health', 'Priority', 'Start', 'Target', 'Main screen', 'Agents']) expect(screen.getByText(label)).toBeTruthy()
  })

  it('asks for the line before it makes a project a specialty', () => {
    const save = vi.fn(async () => {})
    renderWithRouter(<PropertyHeader detail={project({})} workspace="dimagi" onSave={save} />)
    expect(screen.queryByTestId('specialty-when')).toBeNull()
    fireEvent.change(screen.getByLabelText('Kind'), { target: { value: 'specialty' } })
    expect(save).not.toHaveBeenCalled()
    fireEvent.change(screen.getByLabelText('When its agents should use it'), { target: { value: 'writing code' } })
    fireEvent.click(screen.getByText('Save'))
    expect(save).toHaveBeenCalledWith({ kind: 'specialty', use_when: 'writing code' })
  })
})
