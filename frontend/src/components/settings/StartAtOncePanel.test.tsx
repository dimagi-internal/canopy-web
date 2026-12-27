// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

const list = vi.fn<typeof Api.listStartAtOnce>()
const set = vi.fn<typeof Api.setStartAtOnce>()
vi.mock(import('@/api/startAtOnce'), () => ({
  listStartAtOnce: (...a) => list(...a),
  setStartAtOnce: (...a) => set(...a),
}))

import type * as Api from '@/api/startAtOnce'
import { StartAtOncePanel } from './StartAtOncePanel'

const PAIR: Api.StartAtOncePair = {
  from_agent: 'bailey', from_name: 'Bailey', to_agent: 'ada', to_name: 'Ada', on: false, since: null,
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('StartAtOncePanel', () => {
  it('shows a pair off, and turns it on', async () => {
    list.mockResolvedValue([PAIR])
    set.mockResolvedValue({ ...PAIR, on: true })
    render(<StartAtOncePanel />)
    const toggle = await screen.findByRole('switch', { name: 'Bailey may start work for Ada' })
    expect(toggle.getAttribute('aria-checked')).toBe('false')
    fireEvent.click(toggle)
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'))
    expect(set).toHaveBeenCalledWith(PAIR, true)
  })

  it('stays off and says why when the passkey is refused', async () => {
    list.mockResolvedValue([PAIR])
    set.mockRejectedValue(new Error('Confirm it with your passkey'))
    render(<StartAtOncePanel />)
    const toggle = await screen.findByRole('switch')
    fireEvent.click(toggle)
    await screen.findByText('Confirm it with your passkey')
    expect(toggle.getAttribute('aria-checked')).toBe('false')
  })

  it('says how a pair gets here when there is none', async () => {
    list.mockResolvedValue([])
    render(<StartAtOncePanel />)
    await screen.findByText(/A pair shows here after/)
  })
})
