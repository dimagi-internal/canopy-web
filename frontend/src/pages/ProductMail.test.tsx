// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import * as mail from '@/api/mail'
import type * as MailApi from '@/api/mail'

const games: MailApi.ProductMailAdminOut = {
  slug: 'games', name: 'Marsh Games', enabled: false, local_part: '', address: '', daily_cap: 50, sends_elsewhere: '',
  sent_today: 0, last_7_days: {}, suppressed: [],
}
const on = { ...games, enabled: true, local_part: 'games', address: 'games@marsh.org' }

vi.mock(import('@/api/mail'), async (orig) => ({
  ...(await orig()),
  listProductMail: vi.fn<typeof MailApi.listProductMail>(async () => ({ most: 100, items: [games] })),
  setProductMail: vi.fn<typeof MailApi.setProductMail>(async () => on),
  allowProductMailAddress: vi.fn<typeof MailApi.allowProductMailAddress>(async () => on),
}))

const { ProductMail } = await import('./ProductMail')

afterEach(() => { cleanup(); vi.clearAllMocks() })
const show = () => render(<ProductMail workspace="marsh" domainId={1} domainName="marsh.org" />)
const have = (item: MailApi.ProductMailAdminOut) => vi.mocked(mail.listProductMail).mockResolvedValueOnce({ most: 100, items: [item] })

describe('ProductMail', () => {
  it('turns on only once an address is named, and sends exactly what was typed', async () => {
    show()
    const toggle = await screen.findByRole('switch', { name: 'Marsh Games may send mail' })
    expect(toggle.hasAttribute('disabled')).toBe(true)
    fireEvent.change(screen.getByLabelText('Address Marsh Games sends from'), { target: { value: ' Games ' } })
    fireEvent.click(toggle)
    await waitFor(() => expect(mail.setProductMail).toHaveBeenCalledWith('marsh', 1, 'games',
      { enabled: true, local_part: 'games', daily_cap: 50 }))
    await waitFor(() => expect(toggle.getAttribute('aria-checked')).toBe('true'))
  })

  it('cannot be saved over the limit products share', async () => {
    have(on)
    show()
    fireEvent.change(await screen.findByLabelText('Messages a day for Marsh Games'), { target: { value: '101' } })
    expect(screen.getByRole('button', { name: 'Save' }).hasAttribute('disabled')).toBe(true)
  })

  it('shows an address it stopped writing to, and allows it again', async () => {
    have({ ...on, suppressed: [{ id: 7, address: 'p***@home.example', reason: 'complained', at: '2026-12-26T00:00:00Z' }] })
    show()
    expect(await screen.findByText('marked as spam')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Allow p***@home.example again' }))
    await waitFor(() => expect(screen.queryByText('p***@home.example')).toBeNull())
    expect(mail.allowProductMailAddress).toHaveBeenCalledWith('marsh', 1, 'games', 7)
  })

  it('says why a change was refused and keeps what was typed', async () => {
    vi.mocked(mail.setProductMail).mockRejectedValueOnce(new Error('another product sends as games@marsh.org'))
    show()
    const address = await screen.findByLabelText<HTMLInputElement>('Address Marsh Games sends from')
    fireEvent.change(address, { target: { value: 'games' } })
    fireEvent.click(screen.getByRole('switch'))
    expect((await screen.findByRole('alert')).textContent).toContain('another product sends as')
    expect(address.value).toBe('games')
  })

  it('shows nothing when the workspace has no product', async () => {
    vi.mocked(mail.listProductMail).mockResolvedValueOnce({ most: 100, items: [] })
    const { container } = show()
    await waitFor(() => expect(mail.listProductMail).toHaveBeenCalled())
    expect(container.textContent).toBe('')
  })
})
