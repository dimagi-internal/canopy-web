// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'

import type { InvestigationView } from '@/api/investigations'
import { ApiError } from '@/api/problem'
import { makeWorkspace } from '@/testing/factories'

const getInvestigationView = vi.fn<(id: number) => Promise<InvestigationView>>()
vi.mock('@/api/investigations', () => ({ getInvestigationView }))

const { InvestigationPage, NOT_YOURS } = await import('./InvestigationPage')
const { DelayedMark } = await import('@/components/sessions/DelayedMark')
const { renderApp } = await import('@/testing/render')

const ws = { workspaces: [makeWorkspace({ slug: 'acme', display_name: 'Acme' })], active: 'acme' }

function view(over: Partial<InvestigationView> = {}): InvestigationView {
  return {
    id: 7, status: 'open', status_words: 'Ada is investigating it.', handled_by: 'Ada', kind: 'failed',
    what_went_wrong: 'A message failed: it ended with an error before the agent answered.',
    first_seen: '2026-12-20T10:00:00Z', last_seen: '2026-12-20T10:05:00Z', occurrences: 3, investigator_runs: 1,
    with_person: '', asked_for: '', resolution_note: '', resolved_at: null, resolved_by: '', fix_pr: '',
    waiting_for_fix_on: [], can_handle: false, other_sessions: 2,
    sessions: [{
      id: 's-1', workspace: 'acme', title: 'Ship the release', agent: 'Hal', agent_slug: 'hal',
      sent_at: '2026-12-20T09:59:00Z', ended_at: '2026-12-20T10:00:00Z', outcome: 'failed',
      recorded: 'claude exited 1', retried: 'retried', attempts: 2,
    }],
    ...over,
  } as InvestigationView
}

const renderPage = () =>
  renderApp(<InvestigationPage />, { at: '/w/acme/investigations/7', path: '/w/:workspace/investigations/:id', ...ws })

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('InvestigationPage', () => {
  it('says what went wrong, who has it, and links your session with its retry', async () => {
    getInvestigationView.mockResolvedValue(view())
    renderPage()
    expect(await screen.findByText('Ada is investigating it.')).toBeTruthy()
    expect(getInvestigationView).toHaveBeenCalledWith(7)
    expect(screen.getByTestId('investigation-holder').textContent).toContain('Ada')
    expect(screen.getByText(/ended with an error/)).toBeTruthy()
    const link = screen.getByRole('link', { name: 'Ship the release' })
    expect(link.getAttribute('href')).toBe('/w/acme/sessions/s-1')
    expect(screen.getByTestId('investigation-session-s-1').textContent).toContain('tried it again once')
    expect(screen.getByTestId('investigation-others').textContent).toContain("2 sessions you can't open")
  })

  it("shows the investigator's notes once it is fixed, and nobody holding it", async () => {
    getInvestigationView.mockResolvedValue(view({
      status: 'resolved', status_words: 'Fixed.', handled_by: '', resolution_note: 'Pruned old worktrees.',
      resolved_at: '2026-12-20T11:00:00Z', resolved_by: 'Ada',
    }))
    renderPage()
    expect(await screen.findByTestId('investigation-notes')).toBeTruthy()
    expect(screen.getByText('Pruned old worktrees.')).toBeTruthy()
    expect(screen.getByTestId('investigation-holder').textContent).toBe('Who has itNobody: it is fixed.')
  })

  it('tells someone without access who can see it — the same words as for no investigation', async () => {
    getInvestigationView.mockRejectedValue(ApiError.from(404, { detail: 'investigation not found' }, 'x'))
    renderPage()
    expect((await screen.findByTestId('investigation-error')).textContent).toBe(NOT_YOURS)
  })
})

describe('DelayedMark', () => {
  const delayed = { kind: 'failed', why: 'last turn failed', handled_by: 'Ada', investigation_id: 7 }

  function mark(d = delayed) {
    return renderApp(
      <Routes>
        <Route path="/w/acme/ide" element={<DelayedMark id="s-1" workspace="acme" delayed={d} />} />
        <Route path="/w/acme/investigations/:id" element={<p>investigation page</p>} />
      </Routes>,
      { at: '/w/acme/ide', ...ws },
    )
  }

  it('opens its investigation page', async () => {
    mark()
    const el = screen.getByTestId('ide-delayed-s-1')
    expect(el.getAttribute('role')).toBe('link')
    expect(el.getAttribute('data-href')).toBe('/w/acme/investigations/7')
    fireEvent.click(el)
    expect(await screen.findByText('investigation page')).toBeTruthy()
  })

  it('is plain words when no investigation holds it', () => {
    mark({ ...delayed, handled_by: 'canopy', investigation_id: null as unknown as number })
    const el = screen.getByTestId('ide-delayed-s-1')
    expect(el.getAttribute('role')).toBeNull()
    expect(el.textContent).toBe('delayed: last turn failed — nobody is on it yet')
  })
})
