// @vitest-environment jsdom
import { cleanup, fireEvent, screen } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { SessionLoadFailed, SessionUnavailable } from './SessionUnavailable'

afterEach(cleanup)

describe('SessionUnavailable', () => {
  it('says the session is not available, links back to the workspace sessions, keeps the reason behind Details', () => {
    renderWithRouter(<SessionUnavailable reason="no session with this id" />, { at: '/w/dimagi/sessions/abc', path: '/w/:workspace/sessions/:id' })
    expect(screen.getByText('This session isn’t available')).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Back to sessions' }).getAttribute('href')).toBe('/w/dimagi/sessions')
    expect(screen.getByText('no session with this id')).toBeTruthy()
    expect(screen.queryByText(/Reconnecting/)).toBeNull()
  })
})

describe('SessionLoadFailed', () => {
  it('says the load failed (not that the session is gone) and retries on click', () => {
    const onRetry = vi.fn()
    renderWithRouter(<SessionLoadFailed reason="Failed to fetch" onRetry={onRetry} />, { at: '/w/dimagi/sessions/abc', path: '/w/:workspace/sessions/:id' })
    expect(screen.getByText('Couldn’t load this session')).toBeTruthy()
    expect(screen.queryByText('This session isn’t available')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    expect(onRetry).toHaveBeenCalledTimes(1)
  })
})
