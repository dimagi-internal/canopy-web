// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

import { MemoryRouter } from 'react-router-dom'

import type { MyAddress, PersonAddress } from '@/api/people'

const listMyAddresses = vi.fn<() => Promise<PersonAddress[]>>()
const addMyAddress = vi.fn<(body: object) => Promise<MyAddress>>()
const removeMyAddress = vi.fn<(addressId: number) => Promise<void>>()
const sendMyAddressLink = vi.fn<(addressId: number) => Promise<MyAddress>>()
const confirmMyAddress = vi.fn<(token: string) => Promise<PersonAddress>>()
vi.mock('@/api/people', () => ({
  listMyAddresses,
  addMyAddress,
  removeMyAddress,
  sendMyAddressLink,
  confirmMyAddress,
}))
vi.mock('@/auth/AuthProvider', () => ({
  useAuth: () => ({ status: 'authenticated', user: { email: 'gina@example.com' } }),
}))

const { ContactDetailsPanel } = await import('./ContactDetailsPanel')

const WORK: PersonAddress = { id: 1, kind: 'email', label: 'work', value: 'gina@employer.org', created_at: null, confirmed: false }

function show(at = '/settings/account') {
  render(
    <MemoryRouter initialEntries={[at]}>
      <ContactDetailsPanel />
    </MemoryRouter>,
  )
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('ContactDetailsPanel', () => {
  it('lists your addresses and adds a phone', async () => {
    listMyAddresses.mockResolvedValue([{ id: 1, kind: 'email', label: 'work', value: 'gina@employer.org', created_at: null, confirmed: false }])
    addMyAddress.mockResolvedValue({ id: 2, kind: 'phone', label: 'mobile', value: '+1 617 555 0100', created_at: null, confirmed: false, link: '' })
    show()
    expect(await screen.findByText('gina@employer.org')).toBeTruthy()
    fireEvent.change(screen.getByLabelText('Label for gina@example.com'), { target: { value: 'mobile' } })
    fireEvent.change(screen.getByLabelText('Kind for gina@example.com'), { target: { value: 'phone' } })
    fireEvent.change(screen.getByLabelText('Address for gina@example.com'), { target: { value: '+1 617 555 0100' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add' }))
    await waitFor(() => expect(screen.getByText('+1 617 555 0100')).toBeTruthy())
    expect(addMyAddress).toHaveBeenCalledWith({ kind: 'phone', label: 'mobile', value: '+1 617 555 0100' })
    expect(screen.getByText('gina@employer.org')).toBeTruthy()
  })

  it('removes one', async () => {
    listMyAddresses.mockResolvedValue([{ id: 1, kind: 'email', label: 'work', value: 'gina@employer.org', created_at: null, confirmed: false }])
    removeMyAddress.mockResolvedValue()
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Remove work email for gina@example.com' }))
    await waitFor(() => expect(screen.queryByText('gina@employer.org')).toBeNull())
    expect(removeMyAddress).toHaveBeenCalledWith(1)
  })

  it('says an email is not confirmed, and sends its link', async () => {
    listMyAddresses.mockResolvedValue([WORK])
    sendMyAddressLink.mockResolvedValue({ ...WORK, link: 'sent' })
    show()
    expect(await screen.findByText(/not confirmed/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Send link to gina@employer.org' }))
    expect(await screen.findByText(/We sent a link to gina@employer.org/)).toBeTruthy()
    expect(sendMyAddressLink).toHaveBeenCalledWith(1)
  })

  it('confirms the address whose link was opened, once', async () => {
    listMyAddresses.mockResolvedValue([{ ...WORK, confirmed: true }])
    confirmMyAddress.mockResolvedValue({ ...WORK, confirmed: true })
    show('/settings/account?confirm_address=tok#contact-details')
    expect(await screen.findByText(/gina@employer.org is confirmed/)).toBeTruthy()
    await waitFor(() => expect(screen.queryByRole('button', { name: /Send link/ })).toBeNull())
    expect(confirmMyAddress.mock.calls).toEqual([['tok']])
  })

  it("shows the server's reason when a link is refused", async () => {
    listMyAddresses.mockResolvedValue([WORK])
    confirmMyAddress.mockRejectedValue(new Error('That link has expired.'))
    show('/settings/account?confirm_address=old')
    expect(await screen.findByText('That link has expired.')).toBeTruthy()
    expect(await screen.findByRole('button', { name: /Send link/ })).toBeTruthy()
  })
})
