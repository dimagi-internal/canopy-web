// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'

import type { InvestigationView } from '@/api/investigations'
import { ApiError } from '@/api/problem'
import { makeWorkspace } from '@/testing/factories'
import type * as InvestigationsApi from '@/api/investigations'
import type * as AlertsApi from '@/api/alerts'
import { partial } from '@/testing/partial'

const getInvestigationView = vi.fn<typeof InvestigationsApi.getInvestigationView>()
const handOffInvestigation = vi.fn<typeof InvestigationsApi.handOffInvestigation>()
vi.mock(import('@/api/investigations'), () => ({ getInvestigationView, handOffInvestigation }))
const actOnAlert = vi.fn<typeof AlertsApi.actOnAlert>()
vi.mock(import('@/api/alerts'), () => ({ actOnAlert }))

const { InvestigationPage, NOT_YOURS } = await import('./InvestigationPage')
const { DelayedMark } = await import('@/components/sessions/DelayedMark')
const { renderApp } = await import('@/testing/render')

const ws = { workspaces: [makeWorkspace({ slug: 'acme', display_name: 'Acme' })], active: 'acme' }

function view(over: Partial<InvestigationView> = {}): InvestigationView {
  return {
    id: 7, status: 'open', status_words: 'Ada is investigating it.', handled_by: 'Ada', kind: 'failed',
    what_went_wrong: 'A message failed: it ended with an error before the agent answered.',
    first_seen: '2026-12-20T10:00:00Z', last_seen: '2026-12-20T10:05:00Z', occurrences: 3, investigator_runs: 1,
    with_person: '', asked_for: '', yours: false, found: '', product: '', resolution_note: '', resolved_at: null, resolved_by: '', fix_pr: '',
    waiting_for_fix_on: [], can_handle: false, other_sessions: 2, alert: null,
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
    expect(screen.getByTestId('investigation-holder').textContent).toBe('Nobody: it is fixed')
  })

  it('tells someone without access who can see it — the same words as for no investigation', async () => {
    getInvestigationView.mockRejectedValue(ApiError.from(404, { detail: 'investigation not found' }, 'x'))
    renderPage()
    expect((await screen.findByTestId('investigation-error')).textContent).toBe(NOT_YOURS)
  })

  const alert = {
    id: 41, status: 'open', handler: 'Ada', resolved_reason: '', closed_at: null,
    actions: [
      { id: 'turns', label: 'See the failed turns', closes: false, href: '/w/acme/supervisor/turns?inv=7' },
      { id: 'mark_resolved', label: 'Mark resolved', closes: true, href: '' },
      { id: 'dismiss', label: 'Dismiss', closes: true, href: '' },
    ],
    events: [
      { at: '2026-12-20T10:00:00Z', kind: 'raised', who: '', action_id: '', words: 'Raised' },
      { at: '2026-12-20T10:01:00Z', kind: 'assigned', who: '', action_id: '', words: 'Taken by ada' },
    ],
  }

  it("shows its alert: status, who has it, the trail, and runs an action through the alert framework", async () => {
    getInvestigationView.mockResolvedValue(view({ alert } as Partial<InvestigationView>))
    actOnAlert.mockResolvedValue(partial({}))
    renderPage()
    expect(await screen.findByText('Being investigated')).toBeTruthy()
    expect(screen.queryByTestId('investigation-alert-events')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'History' }))
    expect(screen.getByTestId('investigation-alert-events').textContent).toContain('Taken by ada')
    expect(screen.getByRole('link', { name: 'See the failed turns' }).getAttribute('href'))
      .toBe('/w/acme/supervisor/turns?inv=7')
    fireEvent.click(screen.getByRole('button', { name: 'Mark resolved' }))
    await vi.waitFor(() => expect(actOnAlert).toHaveBeenCalledWith(41, 'mark_resolved'))
    await vi.waitFor(() => expect(getInvestigationView).toHaveBeenCalledTimes(2))
  })

  const handed = {
    status: 'escalated', status_words: 'With Bo.', with_person: 'Bo', handled_by: 'Bo', kind: 'product',
    product: 'Acme Maps', asked_for: 'Ask Cy to sign in again.', found: 'The nightly report was refused.',
    what_went_wrong: 'Acme Maps: maps.api.AuthError in maps/api.py, load()', sessions: [], alert,
  }

  it('leads with what you need to do, once, then what happened; the code error is only a detail', async () => {
    getInvestigationView.mockResolvedValue(view({ ...handed, yours: true } as Partial<InvestigationView>))
    renderPage()
    expect(await screen.findByRole('heading', { level: 1, name: 'Acme Maps has a problem' })).toBeTruthy()
    expect(screen.getByText('Waiting on you')).toBeTruthy()
    expect(screen.getAllByRole('heading', { level: 2 }).map((h) => h.textContent))
      .toEqual(['What you need to do', 'What happened', 'Details'])
    expect(screen.getAllByText('Ask Cy to sign in again.')).toHaveLength(1)
    expect(screen.getByTestId('investigation-now').textContent).not.toContain('AuthError')
  })

  it('names who has to do it when that is someone else', async () => {
    getInvestigationView.mockResolvedValue(view(handed as Partial<InvestigationView>))
    renderPage()
    expect(await screen.findByRole('heading', { name: 'What Bo needs to do' })).toBeTruthy()
    expect(screen.getByText('Waiting on a person')).toBeTruthy()
  })

  it('offers a hand-off only to someone who handles failures', async () => {
    getInvestigationView.mockResolvedValue(view({ alert } as Partial<InvestigationView>))
    renderPage()
    await screen.findByTestId('investigation-now')
    expect(screen.queryByRole('button', { name: 'Hand to someone else' })).toBeNull()
    cleanup()

    getInvestigationView.mockResolvedValue(view({ alert, can_handle: true } as Partial<InvestigationView>))
    handOffInvestigation.mockResolvedValue()
    renderPage()
    fireEvent.click(await screen.findByRole('button', { name: 'Hand to someone else' }))
    fireEvent.change(screen.getByLabelText('What they need to do'), { target: { value: 'restart your laptop' } })
    fireEvent.change(screen.getByLabelText(/Their email/), { target: { value: 'jj@example.com' } })
    fireEvent.click(screen.getByRole('button', { name: 'Hand it over' }))
    await vi.waitFor(() => expect(handOffInvestigation).toHaveBeenCalledWith(7, 'restart your laptop', 'jj@example.com'))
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
