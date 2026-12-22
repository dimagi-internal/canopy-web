// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { SessionAudienceLine } from '@/components/SessionAudienceLine'
import { leavePage } from '@/lib/leavePage'
import { OpenInSlackButton } from './OpenInSlackButton'

vi.mock('@/lib/leavePage')

const app_url = 'slack://channel?team=T1&id=C1&message=1.2&thread_ts=1.2'
const thread = { channel: 'C1', channel_name: 'canopy-support', app_url, url: 'https://x.slack.com/a' }

const open = vi.fn()
const press = () => fireEvent.click(screen.getByRole('button', { name: 'Open in Slack' }))
const inDesktopApp = () => vi.spyOn(navigator, 'userAgent', 'get').mockReturnValue('Mozilla/5.0 CanopyRunner/0.2')

beforeEach(() => {
  vi.mocked(leavePage).mockClear()
  open.mockClear()
  vi.stubGlobal('open', open)
})
afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('OpenInSlackButton', () => {
  it('in a browser, hands the deep link to the Slack app without opening a tab', () => {
    render(<OpenInSlackButton thread={thread} />)
    press()
    expect(leavePage).toHaveBeenCalledWith(app_url)
    expect(open).not.toHaveBeenCalled()
  })

  it('in the desktop app, opens a window: its web view cannot navigate to slack://', () => {
    inDesktopApp()
    render(<OpenInSlackButton thread={thread} />)
    press()
    expect(open).toHaveBeenCalledWith(app_url, '_blank', expect.any(String))
    expect(leavePage).not.toHaveBeenCalled()
  })

  it('is absent when there is no link to the thread', () => {
    render(<OpenInSlackButton thread={{ channel: 'C1' }} />)
    expect(screen.queryByRole('button')).toBeNull()
  })
})

it('a plain slack:// link asks for a new window only in the desktop app', () => {
  const line = <SessionAudienceLine audience={{ label: '#canopy-support', count: 3 }} href={app_url} />
  const { unmount } = render(line)
  expect(screen.getByRole('link').getAttribute('target')).toBeNull()
  unmount()
  inDesktopApp()
  render(line)
  expect(screen.getByRole('link').getAttribute('target')).toBe('_blank')
})
