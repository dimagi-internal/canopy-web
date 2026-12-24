// @vitest-environment jsdom
//
// The downgrade guard's health for a system superuser: on/off, how many runners are current,
// and each box behind with its owner (whom to nudge). Boxes with no canopy CLI are listed
// apart and not counted.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'

import type { DowngradeReadinessOut } from '@/api/harness'
import type * as HarnessApi from '@/api/harness'

const getDowngradeReadiness = vi.fn<typeof HarnessApi.getDowngradeReadiness>()
vi.mock(import('@/api/harness'), () => ({ getDowngradeReadiness }))

const { DowngradeGuardCard } = await import('./DowngradeGuardCard')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

const row = (over: Partial<DowngradeReadinessOut['behind'][number]>) => ({
  runner: 'r1', name: 'box-1', status: 'online', canopy_version: '0.2.950', reported_at: '',
  note: 'runs canopy 0.2.950, needs 0.2.989: run `canopy update` on it', state: 'behind' as const,
  owner_name: 'Eva Example', owner_email: 'eva@example.com', ...over,
})

describe('DowngradeGuardCard', () => {
  it('renders nothing for someone who is not a system superuser', () => {
    const { container } = render(<DowngradeGuardCard show={false} />)
    expect(container.innerHTML).toBe('')
    expect(getDowngradeReadiness).not.toHaveBeenCalled()
  })

  it('names the guard, the count and each behind box with its owner', async () => {
    getDowngradeReadiness.mockResolvedValue({
      min_cli: '0.2.989', on: true, runners: 16, current: 14, ready: false,
      behind: [row({})],
      no_cli: [row({ runner: 'r2', name: 'win-box', state: 'no_cli', canopy_version: '',
                     note: 'no canopy CLI: it passes on no vault keys' })],
    })
    render(<DowngradeGuardCard show />)
    expect((await screen.findByTestId('downgrade-guard-summary')).textContent).toContain('Downgrade guard: ON · 14/15 runners current')
    const behind = screen.getByTestId('downgrade-guard-behind')
    expect(behind.textContent).toContain('box-1')
    expect(behind.textContent).toContain('owner: Eva Example · eva@example.com')
    expect(behind.textContent).toContain('canopy update')
    expect(screen.getByTestId('downgrade-guard-no_cli').textContent).toContain('win-box')
  })
})
