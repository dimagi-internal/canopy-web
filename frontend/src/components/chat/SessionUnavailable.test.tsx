// @vitest-environment jsdom
import { render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { describe, expect, it } from 'vitest'
import { SessionUnavailable } from './SessionUnavailable'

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
