// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { BrowserError } from '@/ext/extensionBridge'
import { ExtensionClient, type Transport } from '@/ext/extensionClient'
import { ExtensionSignins, installUrl } from './ExtensionSignins'

const SIGNINS = [{ provider: 'salesforce', title: 'Salesforce' }, { provider: 'google', title: 'Google' }]
const APP = { workspace: 'w', workspace_name: 'W', app_key: 'sales', app_name: 'Sales', pages: [], tab_hosts: [],
  providers: ['salesforce', 'google'] }

function client(answer: (op: string, fields: Record<string, unknown>) => unknown) {
  const ask = vi.fn(async (op: string, fields: Record<string, unknown>) => {
    const a = answer(op, fields)
    if (a instanceof Error) throw a
    return a
  })
  return { c: new ExtensionClient(() => ({ ask } as Transport)), ask }
}

describe('ExtensionSignins', () => {
  afterEach(cleanup)

  it("shows each provider's sign-in and signs in on a click", async () => {
    const { c, ask } = client((op) => op === 'signin_status'
      ? { providers: { google: { signedIn: true, account: 'jj@dimagi.com' }, salesforce: { signedIn: false }, github: { signedIn: false } } }
      : { signedIn: true, account: 'jj@x.org' })
    render(<ExtensionSignins client={c} signins={SIGNINS} apps={[APP]} />)
    await waitFor(() => expect(screen.getByTestId('extension-signins').textContent).toContain('Google: signed in as jj@dimagi.com'))
    fireEvent.click(screen.getByRole('button', { name: 'Sign in' }))
    await waitFor(() => expect(screen.getByTestId('extension-signins').textContent).toContain('Salesforce: signed in as jj@x.org'))
    expect(ask).toHaveBeenCalledWith('sign_in', { provider: 'salesforce', click: true }, expect.any(Number))
    // one row per provider both canopy-web takes and the extension announces: not github
    expect(screen.queryByText(/github/i)).toBeNull()
    expect(screen.getByTestId('app-uses').textContent).toBe(
      'Sales uses Salesforce and Google: Salesforce signed in as jj@x.org, Google signed in as jj@dimagi.com.')
  })

  it("not set up in the extension reads as not signed in, and says why", async () => {
    const { c } = client((op) => op === 'signin_status'
      ? { providers: { google: { signedIn: false }, salesforce: { signedIn: false } } }
      : new BrowserError('not_configured', 'no client'))
    render(<ExtensionSignins client={c} signins={[{ provider: 'google', title: 'Google' }]} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Sign in' }))
    expect(await screen.findByText(/Google sign-in isn't set up in the extension yet/)).toBeTruthy()
  })

  it('without the extension, says so and links to the install', async () => {
    const { c } = client(() => new BrowserError('not_installed', 'none'))
    render(<ExtensionSignins client={c} extensionIds={['lkbpnpoflndilnhefmhjpmdibdcopcfo']} />)
    await waitFor(() => expect(screen.getByTestId('extension-absent')).toBeTruthy())
    expect(screen.getByRole('link', { name: 'Install the extension' }).getAttribute('href')).toBe(installUrl(['lkbpnpoflndilnhefmhjpmdibdcopcfo']))
  })
})
