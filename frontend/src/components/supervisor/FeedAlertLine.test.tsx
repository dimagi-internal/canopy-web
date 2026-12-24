// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import type { Alert } from '@/api/alerts'
import { FeedAlertLine, alertsNeedingYou } from './FeedAlertLine'

afterEach(cleanup)

const show = (held: boolean, count: number) => {
  const onRunners = vi.fn()
  const onHome = vi.fn()
  render(<FeedAlertLine held={held} count={count} onRunners={onRunners} onHome={onHome} />)
  return { onRunners, onHome }
}

describe('the Feed’s one alert line', () => {
  it('counts only what is the viewer’s to act on now', () => {
    const rows = ['now', 'later', 'no', 'no'].map((needs_you) => ({ needs_you }) as Alert)
    expect(alertsNeedingYou(rows)).toBe(1)
    expect(alertsNeedingYou(undefined)).toBe(0)
  })

  it('shows nothing when nothing needs them', () => {
    show(false, 0)
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('opens Home, where they are listed', () => {
    const { onHome, onRunners } = show(false, 1)
    expect(screen.getByRole('alert').textContent).toContain('1 alert needs you')
    fireEvent.click(screen.getByRole('alert'))
    expect(onHome).toHaveBeenCalled()
    expect(onRunners).not.toHaveBeenCalled()
  })

  it('says a fleet hold even with no alerts, and opens Runners', () => {
    const { onRunners } = show(true, 0)
    expect(screen.getByRole('alert').textContent).toContain('Fleet on hold')
    fireEvent.click(screen.getByRole('alert'))
    expect(onRunners).toHaveBeenCalled()
  })
})
