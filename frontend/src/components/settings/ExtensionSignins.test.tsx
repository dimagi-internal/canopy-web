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

  it("shows each provider's sign-in, who uses it, and signs in on a click", async () => {
    const { c, ask } = client((op) => op === 'signin_status'
      ? { providers: { google: { signedIn: true, account: 'person@example.org' }, salesforce: { signedIn: false }, github: { signedIn: false } } }
      : { signedIn: true, account: 'other@example.org' })
    render(<ExtensionSignins client={c} signins={SIGNINS} apps={[APP]} />)
    await waitFor(() => expect(screen.getByTestId('signin-google').textContent).toContain('Google · signed in'))
    expect(screen.getByTestId('signin-google').textContent).toContain('person@example.org')
    expect(screen.getByTestId('signin-salesforce').textContent).toContain('Used by Sales')
    fireEvent.click(screen.getByRole('button', { name: 'Sign in to Salesforce' }))
    await waitFor(() => expect(screen.getByTestId('signin-salesforce').textContent).toContain('Salesforce · signed in'))
    expect(screen.getByTestId('signin-salesforce').textContent).toContain('other@example.org')
    expect(ask).toHaveBeenCalledWith('sign_in', { provider: 'salesforce', click: true }, expect.any(Number))
    expect(screen.getByRole('button', { name: 'Sign out of Google' })).toBeTruthy()
    // one row per provider both canopy-web takes and the extension announces: not github
    expect(screen.queryByText(/github/i)).toBeNull()
  })

  it("a Google sign-in that is not the person's own says so, and how to change it", async () => {
    const { c } = client(() => ({ providers: { google: { signedIn: true, account: 'Me.Personal@gmail.com' },
      salesforce: { signedIn: true, account: 'someone-else@example.org' } } }))
    const signins = [
      { provider: 'salesforce', title: 'Salesforce', must_be: null, switch_account: '' },
      { provider: 'google', title: 'Google', must_be: 'person@example.org', switch_account: 'Use a Chrome profile signed in as you.' },
    ]
    render(<ExtensionSignins client={c} signins={signins} />)
    const other = await screen.findByTestId('signin-google-other-account')
    expect(other.textContent).toContain('me.personal@gmail.com, not your account (person@example.org)')
    expect(other.textContent).toContain('Use a Chrome profile signed in as you.')
    // Salesforce names a username, not an address it must be: never flagged
    expect(screen.queryByTestId('signin-salesforce-other-account')).toBeNull()
  })

  it('a Google sign-in that is the person\'s own, in any case, is not flagged', async () => {
    const { c } = client(() => ({ providers: { google: { signedIn: true, account: 'Person@Example.org' } } }))
    render(<ExtensionSignins client={c} signins={[{ provider: 'google', title: 'Google', must_be: 'person@example.org', switch_account: 'x' }]} />)
    await waitFor(() => expect(screen.getByTestId('signin-google').textContent).toContain('signed in'))
    expect(screen.queryByTestId('signin-google-other-account')).toBeNull()
  })

  it('a sign-in left open keeps only its own row waiting, and can be let go', async () => {
    const { c } = client((op) => op === 'signin_status'
      ? { providers: { google: { signedIn: false }, salesforce: { signedIn: false } } }
      : new Promise(() => undefined)) // the window stays open
    render(<ExtensionSignins client={c} signins={SIGNINS} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Sign in to Google' }))
    expect(await screen.findByText(/Finish signing in to Google in the window that opened/)).toBeTruthy()
    expect((screen.getByRole('button', { name: 'Sign in to Google' }) as HTMLButtonElement).disabled).toBe(true)
    expect((screen.getByRole('button', { name: 'Sign in to Salesforce' }) as HTMLButtonElement).disabled).toBe(false)
    fireEvent.click(screen.getByRole('button', { name: 'Stop waiting' }))
    await waitFor(() => expect((screen.getByRole('button', { name: 'Sign in to Google' }) as HTMLButtonElement).disabled).toBe(false))
  })

  it("not set up in the extension says so, and what to do meanwhile", async () => {
    const { c } = client((op) => op === 'signin_status'
      ? { providers: { google: { signedIn: false }, salesforce: { signedIn: false } } }
      : new BrowserError('not_configured', 'no client'))
    render(<ExtensionSignins client={c} signins={[{ provider: 'google', title: 'Google' }]} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Sign in to Google' }))
    expect(await screen.findByText(/not set up in the extension yet/)).toBeTruthy()
    expect(screen.getByText(/choose Through canopy-web meanwhile/)).toBeTruthy()
  })

  it('without the extension, says so and links to the install', async () => {
    const { c } = client(() => new BrowserError('not_installed', 'none'))
    render(<ExtensionSignins client={c} extensionIds={['lkbpnpoflndilnhefmhjpmdibdcopcfo']} />)
    await waitFor(() => expect(screen.getByTestId('extension-absent')).toBeTruthy())
    expect(screen.getByRole('link', { name: 'Install the extension' }).getAttribute('href')).toBe(installUrl(['lkbpnpoflndilnhefmhjpmdibdcopcfo']))
  })
})
