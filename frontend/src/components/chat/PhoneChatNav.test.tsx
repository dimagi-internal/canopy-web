// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'
import { setAppBarHidden } from '@/components/AppLayout/appBarStore'
import { PhoneChatNav } from './PhoneChatNav'

describe('PhoneChatNav', () => {
  afterEach(() => {
    cleanup()
    setAppBarHidden(false)
    vi.unstubAllGlobals()
  })

  it('goes back to the workspace session list and folds the app bar', () => {
    renderWithRouter(<PhoneChatNav />, { at: '/w/acme/sessions/s1', path: '/w/:workspace/sessions/:id' })
    expect(screen.getByTestId('chat-phone-back').getAttribute('href')).toBe('/w/acme/sessions')
    const toggle = screen.getByTestId('chat-phone-appbar')
    expect(toggle.getAttribute('aria-label')).toBe('Hide the app bar')
    fireEvent.click(toggle)
    expect(toggle.getAttribute('aria-label')).toBe('Show the app bar')
    expect(toggle.getAttribute('aria-pressed')).toBe('true')
  })
})
