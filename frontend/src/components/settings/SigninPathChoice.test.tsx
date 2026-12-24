// @vitest-environment jsdom
/**
 * "How your apps reach Google and Salesforce", the one component both places draw: chosen (and signed in to) in
 * the extension's side panel, shown read-only in Settings with where to change it.
 */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { BrowserError } from '@/ext/extensionBridge'
import { ExtensionClient, type Transport } from '@/ext/extensionClient'

const api = vi.hoisted(() => ({ getConnectionChoices: vi.fn<typeof ConnectionsApi.getConnectionChoices>(), setConnectionChoices: vi.fn<typeof ConnectionsApi.setConnectionChoices>() }))
vi.mock(import('@/api/connections'), () => api)

import { myChoices } from '@/connections/choices'
import { CHANGE_IN_EXTENSION, SigninPathChoice } from './SigninPathChoice'
import type * as ConnectionsApi from '@/api/connections'
import { partial } from '@/testing/partial'

const ID = 'lkbpnpoflndilnhefmhjpmdibdcopcfo'
const SIGNINS = [{ provider: 'google', title: 'Google' }, { provider: 'salesforce', title: 'Salesforce' }]

function client(answer: (op: string) => unknown) {
  const ask = vi.fn(async (op: string) => {
    const a = answer(op)
    if (a instanceof Error) throw a
    return a
  })
  return new ExtensionClient(() => ({ ask } as Transport))
}
const present = client(() => ({ providers: { google: { signedIn: true, account: 'jj@dimagi.com' }, salesforce: { signedIn: false } } }))
const absent = client(() => new BrowserError('not_installed', 'none'))

async function chosen(signin_path: 'canopy_web' | 'extension') {
  api.getConnectionChoices.mockResolvedValue(partial({ signin_path, gmail_mode: {}, extension_ids: [ID], browser_signins: SIGNINS }))
  await act(async () => { await myChoices.refresh() })
}

beforeEach(() => {
  api.setConnectionChoices.mockImplementation(async (patch) => partial({
    signin_path: patch.signin_path ?? 'canopy_web', gmail_mode: {}, extension_ids: [ID], browser_signins: SIGNINS,
  }))
})
afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('SigninPathChoice, editable (the side panel)', () => {
  it('saves the way the person picks, then offers Sign in for each provider', async () => {
    await chosen('canopy_web')
    render(<SigninPathChoice editable client={present} />)
    fireEvent.click(screen.getByRole('radio', { name: /Through the Dimagi Canopy extension/ }))
    await waitFor(() => expect(api.setConnectionChoices).toHaveBeenCalledWith({ signin_path: 'extension' }))
    expect(await screen.findByRole('button', { name: /^Sign in to / })).toBeTruthy()
    expect(screen.getByRole('button', { name: /^Sign out of / })).toBeTruthy()
    expect(screen.queryByTestId('change-in-extension')).toBeNull()
  })
})

describe('SigninPathChoice, read-only (Settings)', () => {
  it('says which way is chosen and where to change it, with the sign-ins but no buttons and no radio', async () => {
    await chosen('extension')
    render(<SigninPathChoice editable={false} client={present} />)
    expect(screen.getByTestId('signin-path-chosen').textContent).toContain('Through the Dimagi Canopy extension')
    expect(screen.getByTestId('change-in-extension').textContent).toContain(CHANGE_IN_EXTENSION)
    await waitFor(() => expect(screen.getByTestId('extension-signins').textContent).toContain('Google · signed injj@dimagi.com'))
    expect(screen.queryByRole('radio')).toBeNull()
    expect(screen.queryByRole('button', { name: /Sign (in|out)/ })).toBeNull()
  })

  it('links to the install when canopy-web is chosen and the extension is not on this computer', async () => {
    await chosen('canopy_web')
    render(<SigninPathChoice editable={false} client={absent} />)
    const link = await screen.findByTestId('install-extension')
    expect(link.getAttribute('href')).toBe(`https://chromewebstore.google.com/detail/${ID}`)
  })

  it('no install link when the extension is there', async () => {
    await chosen('canopy_web')
    render(<SigninPathChoice editable={false} client={present} />)
    await act(async () => { await Promise.resolve() })
    expect(screen.queryByTestId('install-extension')).toBeNull()
  })
})
