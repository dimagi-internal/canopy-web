// @vitest-environment jsdom
import { cleanup, render, screen, fireEvent } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { leavePage } from '@/lib/leavePage'
import { SlackThreadChip } from './SlackThreadChip'

vi.mock('@/lib/leavePage')

afterEach(() => cleanup())

it('names the channel, not its id, and opens the thread in the Slack app', () => {
  const assign = vi.mocked(leavePage)
  assign.mockClear()
  const app_url = 'slack://channel?team=T1&id=C0123'
  render(<SlackThreadChip thread={{ channel: 'C0123', channel_name: 'canopy-support', app_url, url: 'https://x.slack.com/a' }} />)
  const chip = screen.getByTestId('slack-thread-chip')
  expect(chip.textContent).toBe('Slack · #canopy-support')
  fireEvent.click(chip)
  expect(assign).toHaveBeenCalledWith(app_url)
})

it('never shows the id when the name is not known yet', () => {
  render(<SlackThreadChip thread={{ channel: 'C0123' }} />)
  expect(screen.getByTestId('slack-thread-chip').textContent).toBe('Slack · thread')
})
