// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { SessionLoadFailed, SessionUnavailable } from './SessionUnavailable'

afterEach(cleanup)

describe('SessionUnavailable', () => {
  it('says the session is not available, links back to the workspace sessions, keeps the reason behind Details', () => {
    render(
      <MemoryRouter initialEntries={['/w/dimagi/sessions/abc']}>
        <Routes>
          <Route path="/w/:workspace/sessions/:id" element={<SessionUnavailable reason="no session with this id" />} />
        </Routes>
      </MemoryRouter>,
    )
    expect(screen.getByText('This session isn’t available')).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Back to sessions' }).getAttribute('href')).toBe('/w/dimagi/sessions')
    expect(screen.getByText('no session with this id')).toBeTruthy()
    expect(screen.queryByText(/Reconnecting/)).toBeNull()
  })
})

describe('SessionLoadFailed', () => {
  it('says the load failed (not that the session is gone) and retries on click', () => {
    const onRetry = vi.fn()
    render(
      <MemoryRouter initialEntries={['/w/dimagi/sessions/abc']}>
        <Routes>
          <Route path="/w/:workspace/sessions/:id" element={<SessionLoadFailed reason="Failed to fetch" onRetry={onRetry} />} />
        </Routes>
      </MemoryRouter>,
    )
    expect(screen.getByText('Couldn’t load this session')).toBeTruthy()
    expect(screen.queryByText('This session isn’t available')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(onRetry).toHaveBeenCalledTimes(1)
  })
})
